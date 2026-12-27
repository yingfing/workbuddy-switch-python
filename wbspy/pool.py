"""网关账号池：多账号轮换 + 按错误类型冷却 + 自动容错。

对应原版 api-gateway.mjs 的核心机制：

* 每次请求挑一个「当前可用」的账号（未冷却、token 未过期）；
* 冷却按 ``(uid, model)`` 记账：限流按 Retry-After，模型不可用 60s，
  渠道拒绝 60s，凭据失效直接标记 dead（等待 token 刷新复活）；
* 一次请求内按序 failover，最多试完全部可用账号。
"""

from __future__ import annotations

import random
import threading
import time
from typing import Callable

from .document import Document, _token_expiry
from .upstream import UpstreamError, WorkBuddyClient

DEFAULT_MODEL_COOLDOWN = 60

# -- 调度策略常量（对齐 dsh-xdpool 的池策略）-----------------------------------
SESSION_TTL = 2 * 3600          # 会话粘性映射保质期：2 小时无活动即解绑
MAX_COOLING_WAIT = 90           # 全账号冷却时排队等待上限（秒），超过仍 503
DISTRIBUTIONS = ("round-robin", "priority", "balanced")
# 免费行 → 同名付费行退路：上游按「行」分别限流，免费行被 429 冷却时
# 付费行通常还通（对齐 xdpool 的行映射）
FALLBACK_ROWS = {"hy3": "hy3-x", "deepseek-v4.1-flash": "deepseek-v4.1-flash-sg"}

# 泳道：渠道分组。同一泳道的账号共享模型路由（请求按前缀选泳道，
# 泳道内多账号轮换容错）；不同泳道的凭据绝不互相调用。
LANE_CHANNELS = {"workbuddy": ("buddy", "workbuddy"), "cline": ("cline",)}


def _lane_of(doc: Document) -> str:
    """账号所属泳道（workbuddy / cline / 其他渠道原样）。"""
    for lane, ids in LANE_CHANNELS.items():
        if doc.channel_id in ids:
            return lane
    return doc.channel_id or "other"


def _client_for(doc: Document):
    """按渠道构造客户端：Cline 走 OpenAI 兼容 api.cline.bot，Qoder 走
    静态目录客户端（推理协议未接入），ZCode 走 Anthropic 线转码客户端，
    其余走 WorkBuddy。"""
    from .upstream import ClineClient, WorkBuddyClient
    if doc.channel_id == "cline":
        return ClineClient(doc)
    if doc.channel_id in ("qoder", "qodercn"):
        from .qoder import QoderClient
        return QoderClient(doc)
    if doc.channel_id == "zcode":
        from .zcode import ZCodeClient
        return ZCodeClient(doc)
    if doc.channel_id == "codearts":
        from .codearts_snap import CodeArtsClient
        return CodeArtsClient(doc)
    return WorkBuddyClient(doc)


def _can_refresh(doc) -> bool:
    """续期闸门：常规渠道要 refresh 能力 + refresh_token；codearts 走
    ticket 重取（无 refresh_token，凭 codeartsCredential 里的 ticket 材料）。"""
    if "refresh" not in doc.capabilities or doc.protected_token:
        return False
    if doc.refresh_token:
        return True
    if doc.channel_id == "codearts":
        # VSCode 通道：refresh_token + DPoP 续期（无浏览器）
        if ((doc.raw or {}).get("codeartsVSCode") or {}).get("refresh_token"):
            return True
        cred = (doc.raw or {}).get("codeartsCredential") or {}
        return bool(cred.get("ticket_id") and cred.get("ticket_secret"))
    return False


def _key(doc: Document) -> tuple[str, str]:
    """账号池内部键：(storage_scope, uid)。

    跨渠道 uid 命名空间独立（TRAE 的 "1" ≠ Qoder 的 "1"），
    裸 uid 会在池字典/冷却表里互相覆盖。
    """
    return (doc.storage_scope, doc.uid)


class CooldownTable:
    """(scope, uid, model) → 冷却截止时间。线程安全。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until: dict[tuple[str, str, str], float] = {}

    def set(self, account: tuple[str, str], model: str, seconds: int) -> None:
        with self._lock:
            self._until[(account[0], account[1], model)] = time.time() + max(0, seconds)

    def get(self, account: tuple[str, str], model: str) -> float:
        with self._lock:
            return self._until.get((account[0], account[1], model), 0.0)

    def sweep(self) -> None:
        now = time.time()
        with self._lock:
            for key, until in list(self._until.items()):
                if until < now:
                    del self._until[key]

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [{"uid": f"{scope}::{uid}", "model": model, "cooldown_until": until}
                    for (scope, uid, model), until in self._until.items()]


class AccountPool:
    def __init__(self, documents: list[Document]):
        self.documents = {_key(d): d for d in documents}
        self.clients = {k: _client_for(doc) for k, doc in self.documents.items()}
        self.dead_until: dict[tuple[str, str], float] = {}   # 凭据失效账号的复活时间
        self.auth_expired: set[tuple[str, str]] = set()      # 上游已判死（401）的账号：
                                                             # token 被吊销，refresh 也救不回，
                                                             # 只剩人工重新扫码一条路
        self.cooldowns = CooldownTable()
        self.last_used: dict[tuple[str, str], float] = {}    # balanced 策略权重依据
        self.session_map: dict[str, tuple[tuple[str, str], float]] = {}  # 会话粘性
        self.event_log: Callable[[str], None] | None = None  # 网页日志钩子（webui 接线）
        self._cursor = 0
        self._lock = threading.Lock()
        self._revive_at: dict[tuple[str, str], float] = {}   # 救命续期节流（60s/账号）
        self._last_refresh: dict[tuple[str, str], float] = {}  # 最近一次续期成功时刻

    def _do_refresh(self, doc: Document) -> Document:
        """用 refresh_token 换新凭据：请求上游 → 更新文档 → 落盘 → 换入池。

        后台续期 worker 与救命续期（_revive）共用；到期时间经 _token_expiry
        归一化（上游给字符串到期时间的脏数据会炸全池比较，此处一并防住）。
        """
        from .store import save_account
        auth = self.clients[_key(doc)].refresh()
        self._last_refresh[_key(doc)] = time.time()   # 续期节流的记录点
        root = doc.raw
        root["auth"] = {**root.get("auth", {}), **auth}
        fresh = Document(
            raw=root, uid=doc.uid,
            token=auth["accessToken"],
            refresh_token=auth.get("refreshToken", doc.refresh_token),
            nickname=doc.nickname, region=doc.region, domain=doc.domain,
            token_expires_at=_token_expiry(auth))
        save_account(fresh)
        self.refresh_documents([fresh])
        return fresh

    def _revive(self, doc: Document) -> bool:
        """救命续期：凭据被上游拒 / 候选全灭时同步续期一次（60 秒节流）。

        与后台 worker 的差别只在触发时机——worker 最长 5 分钟一轮，
        「凭据刚失效」到下一轮扫描之间是服务黑窗；这里当场续、当场复活，
        单账号池或全池失效时不再白白躺过黑窗。成功返回 True（死亡标记
        已清、文档已换新落盘）；无 refresh 能力 / 节流中 / 续期失败 → False。
        """
        k = _key(doc)
        if not _can_refresh(doc):
            return False
        now = time.time()
        if now - self._revive_at.get(k, 0) < 60:
            return False
        self._revive_at[k] = now
        try:
            self._do_refresh(doc)
        except Exception as exc:
            self._emit(f"「{doc.label()}」救命续期失败：{str(exc)[:80]}"
                       f"——请到账号页重新网页授权")
            return False
        self.dead_until.pop(k, None)     # 续期成功 → 原地复活（清死亡标记）
        self.auth_expired.discard(k)     # refresh 能救回 = 上游没真吊销，撤授权失效标记
        self._mba_cache = None           # 模型目录缓存作废（凭据变了）
        self._emit(f"「{doc.label()}」凭据被上游拒绝，refresh_token 当场续期成功，账号复活")
        return True

    def _emit(self, msg: str) -> None:
        """关键调度事件（换号/凭据失效/续期）推给网页日志；未接线时静默。"""
        try:
            if self.event_log:
                self.event_log(msg)
        except Exception:
            pass

    # -- 状态 -----------------------------------------------------------------

    def invalidate_model_cache(self) -> None:
        """模型目录缓存作废（登录成功/账号变更后调用，下次请求即时重建）。"""
        self._mba_cache = None

    def refresh_documents(self, documents: list[Document]) -> None:
        with self._lock:
            for doc in documents:
                k = _key(doc)
                self.documents[k] = doc
                self.clients[k] = _client_for(doc)
                if doc.api_ready:
                    self.dead_until.pop(k, None)
                    self.auth_expired.discard(k)   # 重新登录/换新凭据 → 撤销失效标记

    def client(self, doc: Document):
        """某账号的渠道客户端（网关/自动化按此取，不手拼 key）。"""
        return self.clients[_key(doc)]

    def healthy(self, model: str = "*", lane: str | None = None) -> list[Document]:
        now = time.time()
        self.cooldowns.sweep()
        return [d for k, d in self.documents.items()
                if self._is_usable(d, model, now, lane=lane)]

    def disabled_channels(self) -> set[str]:
        """被屏蔽的对话渠道（config gateway.disabled_channels，热读）。

        屏蔽 = 对话下架：模型从客户端目录消失、路由不再选中该渠道；
        签到托管、余额监控、token 续期照常——入口少一个，功能不受伤。
        默认空集 = 什么都不屏蔽（这是共识，绝不预屏蔽）。"""
        try:
            from .store import load_config
            v = (load_config().get("gateway") or {}).get("disabled_channels")
            return {str(x) for x in v} if isinstance(v, list) else set()
        except Exception:                              # noqa: BLE001
            return set()

    def _is_usable(self, doc: Document, model: str, now: float | None = None,
                   lane: str | None = None) -> bool:
        """账号此刻能否接「model」的活：chat 能力 + 凭据就绪 + 未死亡 + 该模型未冷却。

        lane 给定时还要求账号属于该泳道——cline 的请求绝不能落到
        workbuddy 账号上（凭据协议完全不同），反之亦然。
        """
        now = now if now is not None else time.time()
        k = _key(doc)
        if k in self.auth_expired:
            return False                 # 上游已判死（401 吊销）：只等人工重新授权
        if "chat" not in doc.capabilities or not doc.api_ready or self.dead_until.get(k, 0) > now:
            return False                 # 渠道未声明 chat 能力 / 死亡 → 不进上游路由
        if doc.channel_id in self.disabled_channels():
            return False                 # 渠道被屏蔽 → 对话下架（签到/余额照常）
        if lane is not None and _lane_of(doc) != lane:
            return False
        if model != "*" and self.cooldowns.get(k, model) > now:
            return False
        return True

    def _distribution(self) -> str:
        """账号分配策略（config gateway.distribution，热读支持网页/CLI 改后生效）。"""
        try:
            from .store import load_config
            v = str((load_config().get("gateway") or {}).get("distribution") or "round-robin")
        except Exception:
            v = "round-robin"
        return v if v in DISTRIBUTIONS else "round-robin"

    # -- 账号优先级（同渠道同地区分组内拖拽排序） --------------------------------

    @staticmethod
    def _group_key(doc: Document) -> str:
        """账号分组键：同渠道 + 同地区才算「同种账号」——优先级只在组内生效
        （不同地区/渠道的账号模型目录不同，本就没有先后可言）。"""
        return f"{doc.channel_id or '?'}:{doc.region or ''}"

    def _order_map(self) -> dict:
        """用户拖拽的组内账号顺序（config gateway.account_order，热读）。"""
        try:
            from .store import load_config
            v = (load_config().get("gateway") or {}).get("account_order")
        except Exception:
            return {}
        return v if isinstance(v, dict) else {}

    def set_priority_order(self, group: str, uids: list) -> None:
        """保存某分组的账号顺序（网页拖拽排序落盘，priority 策略下即时生效）。"""
        from .store import load_config, save_config
        if not isinstance(group, str) or not group:
            raise ValueError("分组键不能为空")
        if not isinstance(uids, list) or not all(isinstance(u, str) for u in uids):
            raise ValueError("顺序须为 uid 字符串列表")
        cfg = load_config()
        gw = cfg.setdefault("gateway", {})
        orders = gw.get("account_order")
        orders = orders if isinstance(orders, dict) else {}
        orders[group] = [str(u) for u in uids]
        gw["account_order"] = orders
        save_config(cfg)

    def _priority_sorted(self, candidates: list) -> list:
        """priority 策略的候选排序：组间保持入库顺序，组内按用户拖拽顺序。

        未列入顺序表的账号排在本组末尾（组内相对稳定）；顺序表热读，
        网页拖完下一发请求即生效。
        """
        if len(candidates) < 2:
            return candidates
        order_map = self._order_map()
        group_seq: dict[str, int] = {}
        for d in candidates:
            group_seq.setdefault(self._group_key(d), len(group_seq))

        def _key(t):
            i, d = t
            lst = order_map.get(self._group_key(d))
            if isinstance(lst, list) and d.uid in lst:
                inner = lst.index(d.uid)
            else:
                inner = (len(lst) if isinstance(lst, list) else 0) + i
            return (group_seq[self._group_key(d)], inner, i)

        return [d for _, d in sorted(enumerate(candidates), key=_key)]

    # -- priority 策略的积分感知降级 ------------------------------------------
    # 用户语义：固定用优先级最高的账号，积分烧到阈值以下就换「还活着里积分
    # 最高的」继续用，直到全部账号都低于阈值。实现为 pick 时的过滤规则，
    # 不需要后台任务——每次取号现查缓存即可。

    def _priority_threshold(self) -> float:
        """积分降级阈值（config gateway.priority_threshold，默认 100；<=0 关闭感知）。"""
        try:
            from .store import load_config
            v = (load_config().get("gateway") or {}).get("priority_threshold")
        except Exception:
            return 100.0
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 100.0

    @staticmethod
    def set_priority_threshold(value) -> float:
        from .store import load_config, save_config
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise ValueError("阈值须为数字")
        if v < 0:
            raise ValueError("阈值不能为负（0 = 关闭积分感知）")
        cfg = load_config()
        cfg.setdefault("gateway", {})["priority_threshold"] = v
        save_config(cfg)
        return v

    def _credits_cache(self) -> dict:
        """「查询余额」落盘的积分缓存（config gateway.credits_cache，热读）。"""
        try:
            from .store import load_config
            v = (load_config().get("gateway") or {}).get("credits_cache")
        except Exception:
            return {}
        return v if isinstance(v, dict) else {}

    def remember_credits(self, uid: str, total) -> None:
        """缓存某账号的剩余积分（网页「查询余额」/自动采样时调用，重启不丢）。

        同时追加采样历史（gateway.credits_history，每账号留 72 条）：
        烧穿速率 = 相邻两次余额差 ÷ 时间差——扣的是真实账单口径，
        模型倍率/agent 多轮全部自动包含，不用逆向计费流水。
        """
        if not isinstance(total, (int, float)) or isinstance(total, bool):
            return
        from .store import load_config, save_config
        cfg = load_config()
        gw = cfg.setdefault("gateway", {})
        cache = gw.get("credits_cache")
        cache = cache if isinstance(cache, dict) else {}
        cache[str(uid)] = {"total": total, "at": time.time()}
        gw["credits_cache"] = cache
        hist = gw.get("credits_history")
        hist = hist if isinstance(hist, dict) else {}
        samples = hist.get(str(uid))
        samples = samples if isinstance(samples, list) else []
        samples.append([time.time(), total])
        gw["credits_history"] = {**hist, str(uid): samples[-72:]}
        save_config(cfg)

    def credits_rate(self, window_s: float = 6 * 3600) -> dict:
        """近 window_s 秒的真实积分扣减速率（按余额差值，credits/小时）。

        只把「余额下降」的采样对计入扣减（上升=签到/充值，剔除）；
        无可用样本返回 {"rate": None}。多账号取各账号速率之和——
        这是池口径：总余额 ÷ 池总速率 = 还能用几小时。
        """
        hist = {}
        try:
            from .store import load_config
            hist = (load_config().get("gateway") or {}).get("credits_history") or {}
        except Exception:
            return {"rate": None, "window_s": window_s}
        now = time.time()
        spent = 0.0
        span_lo = span_hi = None            # 实际观测到扣减的时间跨度
        for samples in hist.values():
            if not isinstance(samples, list):
                continue
            for (t0, v0), (t1, v1) in zip(samples, samples[1:]):
                if not all(isinstance(x, (int, float))
                           for x in (t0, v0, t1, v1)):
                    continue
                if t1 <= t0 or t1 < now - window_s:
                    continue                      # 时间倒流或窗口外（按窗口终点判）
                drop = v0 - v1
                if drop > 0:
                    spent += drop
                    span_lo = t0 if span_lo is None else min(span_lo, t0)
                    span_hi = t1 if span_hi is None else max(span_hi, t1)
        # 速率分母用实际观测跨度（而非整个窗口）：采样只覆盖 1 小时但
        # 窗口 6 小时时，除以 6 会把速率低估 6 倍——老板要的是真实节奏
        span = max(60.0, span_hi - span_lo) if span_lo is not None else None
        rate = spent / span * 3600 if span else None
        return {"rate": rate if rate and rate > 0 else None,
                "spent": round(spent, 1), "window_s": window_s}

    def _pick_by_credits(self, ordered: list) -> Document:
        """priority 策略取号（ordered 已按拖拽顺序排好，同组内）。

        用户语义：固定用优先级最高的账号；其积分烧穿阈值 → 换剩余账号里
        「当前积分最高」的继续固定用；直到全部低于阈值。规则：
        - 已知积分且 >= 阈值 → 达标，取其中积分最高者（积分单调递减，
          「最高」天然稳定，第一名烧穿前不会抖动切换）；
        - 没查过余额（或脏数据）→ 未知，排在已知达标之后、按拖拽顺序——
          不查余额就纯按拖拽优先级用，查过余额才启用智能降级；
        - 已知且低于阈值 → 跳过；
        - 全部低于阈值 → 取已知积分最高者继续用（最耐用），服务不断供；
          下次「查询余额」刷新缓存后自动恢复正常的降级节奏。
        """
        thr = self._priority_threshold()
        if thr <= 0:
            return ordered[0]
        cache = self._credits_cache()
        known: list[tuple[float, int, Document]] = []      # (积分, 拖拽序, 账号)
        unknown: list[Document] = []
        for i, d in enumerate(ordered):
            rec = cache.get(d.uid)
            total = rec.get("total") if isinstance(rec, dict) else None
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                known.append((float(total), i, d))
            else:
                unknown.append(d)
        ok = [t for t in known if t[0] >= thr]
        if ok:
            return max(ok, key=lambda t: (t[0], -t[1]))[2]  # 达标里积分最高
        if unknown:
            return unknown[0]                               # 无达标已知号 → 拖拽序第一个未知
        if known:
            return max(known, key=lambda t: (t[0], -t[1]))[2]  # 全烧穿 → 积分最高者顶住
        return ordered[0]

    def _sweep_sessions(self, now: float) -> None:
        for s in [s for s, (_, at) in self.session_map.items() if now - at > SESSION_TTL]:
            del self.session_map[s]

    def _unbind(self, session: str | None, k: tuple[str, str]) -> None:
        """会话绑定的账号失败时解除粘性，让该对话下次重新分配。"""
        if session and self.session_map.get(session, (None,))[0] == k:
            self.session_map.pop(session, None)

    def _credits_floor(self) -> float:
        """积分停用阈值（config gateway.credits_floor，默认 0）。

        硬闸门语义：缓存积分 ≤ floor 的账号任何策略都不再选（和降级阈值
        priority_threshold 不同——那个只在 priority 策略下换号，不断供）。
        """
        try:
            from .store import load_config
            v = (load_config().get("gateway") or {}).get("credits_floor")
        except Exception:
            return 0.0
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    @staticmethod
    def set_credits_floor(value) -> float:
        from .store import load_config, save_config
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise ValueError("停用阈值须为数字")
        if v < 0:
            raise ValueError("停用阈值不能为负")
        cfg = load_config()
        cfg.setdefault("gateway", {})["credits_floor"] = v
        save_config(cfg)
        return v

    def _credits_exhausted(self, doc) -> bool:
        """硬闸门：缓存积分 ≤ 停用阈值（默认 0）视为耗尽，任何策略都不选。

        数据源两个：网页「查询余额」的缓存；上游报 upstream_quota 错误时
        由 apply_error 直接写 0（不等用户手动查余额）。
        """
        if "chat" not in doc.capabilities:
            return False                     # 非推理渠道（纯签到号）不适用
        rec = self._credits_cache().get(doc.uid)
        total = rec.get("total") if isinstance(rec, dict) else None
        return isinstance(total, (int, float)) and not isinstance(total, bool) \
            and total <= max(self._credits_floor(), 0.0)

    def pick(self, model: str, exclude: set | None = None,
             session: str | None = None, lane: str | None = "workbuddy") -> Document | None:
        """按分配策略选择健康账号；session 给定时优先粘住上次用的号。

        lane 限定泳道（workbuddy/cline）；None 表示不限（仅目录枚举用）。
        """
        exclude = exclude or set()
        now = time.time()
        self.cooldowns.sweep()

        # -- sticky：会话粘住上次成功服务的账号（保护上游 prompt 缓存） --------
        if session:
            self._sweep_sessions(now)
            bound = self.session_map.get(session)
            if bound:
                k = bound[0]
                doc = self.documents.get(k)
                if doc is not None and k not in exclude \
                        and not self._credits_exhausted(doc) \
                        and self._is_usable(doc, model, now, lane=lane):
                    self.session_map[session] = (k, now)
                    self.last_used[k] = now
                    return doc
                self.session_map.pop(session, None)   # 号废了/被排除 → 重新分配

        candidates = [d for d in self.documents.values()
                      if _key(d) not in exclude and self._is_usable(d, model, now, lane=lane)]
        exhausted = [d for d in candidates if self._credits_exhausted(d)]
        if exhausted and len(exhausted) < len(candidates):
            candidates = [d for d in candidates if not self._credits_exhausted(d)]
        elif exhausted:
            # 全池积分耗尽：回退原候选（服务不断供，上游会拒绝并按错误处理）
            candidates = exhausted
        if not candidates:
            return None

        strategy = self._distribution()
        if strategy == "priority":
            candidates = self._priority_sorted(candidates)
            # 拖拽顺序 + 积分感知：固定优先账号，低于阈值自动降到下一个；
            # 全部低于阈值回退队首（服务不断供），下次「查询余额」后自动恢复
            doc = self._pick_by_credits(candidates)
        elif strategy == "balanced":
            # 随机加权、偏向闲置久的：距上次使用越久权重越高
            weights = [1.0 + now - self.last_used.get(_key(d), 0) for d in candidates]
            doc = random.choices(candidates, weights=weights)[0]
        else:                                         # round-robin（默认）
            with self._lock:
                self._cursor = (self._cursor + 1) % len(candidates)
                doc = candidates[self._cursor]

        k = _key(doc)
        self.last_used[k] = now
        if session:
            self.session_map[session] = (k, now)      # 绑定会话
        return doc

    def _shortest_cooling(self, model: str, lane: str | None = "workbuddy") -> float | None:
        """该模型全池冷却时，距离最早解冻还剩多少秒（只算泳道内活着的号）。"""
        now = time.time()
        waits = [self.cooldowns.get(_key(d), model) - now
                 for d in self.documents.values()
                 if "chat" in d.capabilities and d.api_ready
                 and (lane is None or _lane_of(d) == lane)
                 and self.dead_until.get(_key(d), 0) <= now]
        waits = [w for w in waits if w > 0]
        return min(waits) if waits else None

    def mark_auth_expired(self, doc: Document, source: str = "") -> None:
        """上游 401 判死（token 吊销）：标记后账号退出一切调度与设备连接，
        仅在重新登录（refresh_documents）或救命续期成功后撤销。幂等。"""
        k = _key(doc)
        if k in self.auth_expired:
            return
        self.auth_expired.add(k)
        for s in [s for s, (bk, _) in self.session_map.items() if bk == k]:
            del self.session_map[s]
        self._mba_cache = None               # 模型目录即时作废：失效账号的模型下架
        self._emit(f"「{doc.label()}」登录授权已失效（{source or '上游 401'}），"
                   f"已从可用列表与手机连接中摘除——请在面板重新扫码授权")

    def auth_expired_of(self, doc: Document) -> bool:
        return _key(doc) in self.auth_expired

    def apply_error(self, doc: Document, error: UpstreamError, model: str) -> None:
        """按错误类型记账冷却 / 死亡。死亡时解绑其全部会话粘性。"""
        k = _key(doc)
        if error.kind == "auth":
            if error.code == "upstream_auth_expired" and not _can_refresh(doc):
                # token 被上游吊销且没有 refresh_token 可自救：硬标记，等人工
                self.mark_auth_expired(doc, source="对话请求 401")
                return
            self.dead_until[k] = time.time() + 300   # 5 分钟后允许刷新重试
            for s in [s for s, (bk, _) in self.session_map.items() if bk == k]:
                del self.session_map[s]
        elif error.code == "upstream_quota":
            self.cooldowns.set(k, model, 1800)       # 额度尽是持久状态：冷却 30 分钟
            try:
                self.remember_credits(doc.uid, 0)    # 硬闸门：即刻标记积分耗尽
            except Exception:
                pass
        elif error.kind in ("rate", "model", "channel"):
            self.cooldowns.set(k, model, error.retry_after or DEFAULT_MODEL_COOLDOWN)
        elif error.upstream_status >= 500 or error.code == "upstream_transport_error":
            self.cooldowns.set(k, model, 60)         # 上游侧故障非账号之过：短冷却轻罚

    def status(self) -> list[dict]:
        now = time.time()
        return [{
            "uid": d.uid[:12], "label": d.label(), "region": d.region,
            "channel": d.channel_name,
            "api_ready": d.api_ready,
            "token_expires_at": d.token_expires_at,
            "dead": self.dead_until.get(_key(d), 0) > now,
            "auth_expired": _key(d) in self.auth_expired,
            "cooldowns": [c for c in self.cooldowns.snapshot()
                          if c["uid"].endswith("::" + d.uid)],
        } for d in self.documents.values()]

    # -- 调度 -----------------------------------------------------------------

    # （pick / apply_error 已合并到上方健康判定的统一实现）

    # -- 请求 -----------------------------------------------------------------

    @staticmethod
    def _should_failover(exc: "UpstreamError") -> bool:
        """该错误是否值得换号再试。

        * 账号侧问题（凭据失效/限流/额度尽）→ 换号；
        * 上游 5xx 与连接中断 → 也换号：可能只是单账号会话态引发的故障，
          换号循环有 tried 上限（每号只试一次），不会雪崩；
        * 404 模型不存在 → 不换号：同池账号模型集相同，一个号说没有其他号
          大概率也没有，直接原样抛给客户端；
        * 请求本身的问题（400 参数错、渠道审查拒绝且对策二已试过）→ 换号无意义。
        """
        if exc.kind in ("auth", "rate"):
            return True
        if exc.code == "upstream_quota":
            return True
        return exc.code == "upstream_transport_error" or exc.upstream_status >= 500

    def _chat_safe(self, doc: Document, body: dict):
        """client.chat 包装：任何非 UpstreamError 异常都转成 502 上游异常。

        /v1 请求绝不能因未预期异常（JSON 解码、重定向、编码等传输层意外）
        变成 500 网关内部错误——转成 UpstreamError 后走统一的记账、换号
        容错与客户端错误结构。"""
        try:
            return self.clients[_key(doc)].chat(body)
        except UpstreamError:
            raise
        except Exception as exc:
            raise UpstreamError(502, "upstream_transport_error",
                                f"上游调用异常（{type(exc).__name__}: {exc}）") from exc

    def chat_failover(self, payload: dict, session: str | None = None,
                      lane: str = "workbuddy",
                      inject: Callable[[Document, dict], dict] | None = None):
        """带自动换号的对话。返回 (document, response)。

        生成器场景下 response 由调用方负责 close()。
        换号之外的两层兜底（对齐 dsh-xdpool，仅 WorkBuddy 泳道适用）：
        * 免费行全冷却 → 试同名付费行（FALLBACK_ROWS）
        * 全池冷却 → 等最早的冷却结束再试一次（≤ MAX_COOLING_WAIT 秒）
        """
        model = str(payload.get("model", ""))
        orig_payload = payload        # 原始请求：每轮 failover 都从原始注入，
                                      # 防止 inject 的改写（如记忆 system）跨轮累积
        tried: set = set()
        last_error: UpstreamError | None = None
        waited = False
        revived = False
        while True:
            doc = self.pick(model, exclude=tried, session=session, lane=lane)
            if doc is None:
                # 容灾第一层：候选全灭 ≠ 立即投降——先对当前泳道带 refresh
                # 能力的账号救命续期一轮（本地判定过期 ≠ refresh_token 失效）
                if not revived:
                    for d in list(self.documents.values()):
                        if (_key(d) not in tried and _lane_of(d) == lane
                                and "chat" in d.capabilities and self._revive(d)):
                            revived = True
                            break
                    if revived:
                        continue      # 救活至少一个 → 重新取号
                # 兜底一：免费行冷却时降级试付费行（换行名重试，客户端无感）
                fb = FALLBACK_ROWS.get(model) if lane == "workbuddy" else None
                if fb:
                    alt = self.pick(fb, exclude=tried, session=None, lane=lane)
                    if alt is not None:
                        try:
                            body = inject(alt, orig_payload) if inject is not None \
                                else orig_payload
                            return alt, self._chat_safe(alt, {**body, "model": fb})
                        except UpstreamError as exc:
                            last_error = exc
                            self.apply_error(alt, exc, fb)
                            self._unbind(session, _key(alt))
                            if not self._should_failover(exc):
                                raise
                            continue
                # 兜底二：全池冷却 → 等最早的解冻（一次，≤90 秒）
                if not waited:
                    wait = self._shortest_cooling(model, lane=lane)
                    if wait and wait <= MAX_COOLING_WAIT:
                        waited = True
                        time.sleep(wait + 0.5)
                        tried.clear()             # 解冻的号重新参与竞争
                        continue
                if last_error:
                    raise last_error
                raise UpstreamError(503, "no_available_accounts",
                                    "账号池中没有可用账号（全部冷却、失效或未登录，"
                                    "救命续期也未救回）。请到 wbspy 账号页检查账号状态。")
            tried.add(_key(doc))
            try:
                # 记忆注入（选号后按该账号从原始 payload 注入；换号容错时
                # 对新号重新注入且不带上一轮的注入结果，防 system 消息累积）
                if inject is not None:
                    body = inject(doc, orig_payload)
                else:
                    body = orig_payload
                return doc, self._chat_safe(doc, body)
            except UpstreamError as exc:
                last_error = exc
                self.apply_error(doc, exc, model)
                self._unbind(session, _key(doc))  # 粘住的号出问题 → 解绑让对话重分配
                if not self._should_failover(exc):
                    raise             # 请求本身的问题（参数错/渠道审查），换号无意义
                if exc.kind == "auth":
                    # 容灾核心：上游拒凭据 ≠ 账号死刑——先当场用 refresh_token
                    # 续期复活（60s 节流），成功则本轮即可重选它；失败才标死换号
                    if self._revive(doc):
                        tried.discard(_key(doc))
                        continue
                    self._emit(f"「{doc.label()}」凭据被上游拒绝（401）且续期未成，"
                               f"已标记失效并换号重试")
                elif exc.code == "upstream_quota":
                    self._emit(f"「{doc.label()}」额度已用尽，已自动换号")
                else:
                    self._emit(f"「{doc.label()}」{model} 触发限流或上游故障"
                               f"（HTTP {exc.upstream_status or exc.status}），已自动换号")
                continue              # 换号重试

    @staticmethod
    def _route_id(doc: Document, row_id: str) -> str:
        """模型的对外调用 ID：WorkBuddy 系带 ``workbuddy:``，Cline 带 ``cline:``。"""
        lane = _lane_of(doc)
        return f"workbuddy:{row_id}" if lane == "workbuddy" else f"{lane}:{row_id}"

    def models(self) -> list[dict]:
        """聚合全部账号的模型目录（去重，跨渠道）。统一 ``前缀:`` 命名——
        客户端里一眼可辨路由来源；区域信息在 region 字段（WorkBuddy 泳道
        路由时本就不分区域，cn/global 同名模型自然合并）。"""
        seen: dict[str, dict] = {}
        for _doc, rows in self._models_by_account_raw():
            for row in rows:                      # rows 已带 workbuddy:/cline: 前缀
                seen.setdefault(row["id"], row)
        return list(seen.values())

    def _models_by_account_raw(self, ttl: int = 300) -> list[tuple]:
        """（账号, 该账号模型目录）明细；带 TTL 缓存，单账号失败不拦整体。"""
        now = time.time()
        cache = getattr(self, "_mba_cache", None)
        if cache is not None and now - getattr(self, "_mba_at", 0) < ttl:
            return cache
        out: list[tuple] = []
        for doc in self.healthy(lane=None):
            try:
                rows = self.clients[_key(doc)].models()
            except Exception:
                rows = []
            out.append((doc, [{**r, "id": self._route_id(doc, r["id"])} for r in rows]))
        self._mba_cache, self._mba_at = out, now
        return out

    def models_by_account(self, ttl: int = 300) -> list[dict]:
        """逐账号的可用模型索引（网页「我的模型」页）。

        单账号目录拉取失败记 0 个模型，不挡其他账号；整表缓存 5 分钟，
        避免每次打开页面都打一轮上游目录接口。
        """
        return [{
            "uid": doc.uid, "label": doc.label(), "region": doc.region,
            "channel": doc.channel_name, "channel_id": doc.channel_id,
            "count": len(rows), "models": rows,
        } for doc, rows in self._models_by_account_raw(ttl)]

    # -- 后台 token 自动刷新 -----------------------------------------------------

    def start_credits_sampler(self, interval_sec: int = 600) -> threading.Thread:
        """余额自动采样线程：每 interval 秒静默查一次各账号余额（只读不耗积分）。

        采样越密，烧穿速率（余额差值法）越准。只对声明 credits 能力、
        非 protected_token 的账号查；单账号失败静默跳过。
        """
        def worker(stop: threading.Event) -> None:
            from .store import load_accounts
            from .upstream import UpstreamError
            while not stop.wait(5):               # 先等启动热身，再进周期
                for d in load_accounts():
                    if stop.is_set():
                        break
                    if ("credits" not in d.capabilities or d.protected_token
                            or not d.token):
                        continue
                    try:
                        cli = self.clients.get(_key(d)) or _client_for(d)
                        self.remember_credits(d.uid, cli.credits().get("total"))
                    except UpstreamError:
                        pass                      # 凭据失效等，静默下轮再试
                    except Exception:
                        pass
                stop.wait(max(1, interval_sec - 5))
        stop_ev = threading.Event()
        thread = threading.Thread(target=worker, args=(stop_ev,), daemon=True)
        thread.start()
        return thread

    def start_auto_refresh(self, interval_sec: int = 300) -> threading.Thread:
        """后台循环：凭据临期（<10 分钟）或已过期即用 refresh_token 续期。

        线程可经 stop_auto_refresh() 优雅停止（等待用 Event 替代 sleep，
        测试与热重启都能确定性收线，不用再靠杀线程）。
        """
        stop = threading.Event()
        self._refresh_stop = stop

        def worker():  # pragma: no cover
            while not stop.is_set():
                for k, doc in list(self.documents.items()):
                    if not _can_refresh(doc):
                        continue             # 渠道未声明 refresh 能力 → 不代为续期
                    exp = doc.token_expires_at
                    if exp is not None and not isinstance(exp, (int, float)):
                        continue             # 脏数据（如上游给了字符串到期时间）不代续期
                    if exp is None and time.time() - self._last_refresh.get(k, 0) < 900:
                        continue             # 到期时间未知：15 分钟内刚续过就不重复打上游
                    # 临期阈值 8 分钟（对齐 15 分钟 TTL 的边界）：上游若发 15 分钟
                    # 短命 token，600s 阈值会在「5 分钟轮询后恰好剩 10 分钟」时
                    # 每轮必续；480s 留出余量 → 10 分钟续一次，减半打上游频率
                    if exp and exp > (time.time() + 480) * 1000:
                        continue                       # 还没临期
                    try:
                        self._do_refresh(doc)          # 共享续期（救命续期同款）
                        self._last_refresh[k] = time.time()
                        left = ""                      # 带上剩余时长：短命 token 一眼可见
                        if exp:
                            left = f"（原有效期剩 {max(0, int((exp / 1000 - time.time()) / 60))} 分钟）"
                        self._emit(f"「{doc.label()}」token 已自动续期{left}")
                    except Exception as exc:
                        self._emit(f"「{doc.label()}」token 自动续期失败：{exc}（下轮重试，多次失败请重新登录）")
                stop.wait(interval_sec)               # 可中断的 sleep

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    def stop_auto_refresh(self) -> None:
        """停止后台续期线程（下轮等待立即返回，循环收尾退出）。"""
        stop = getattr(self, "_refresh_stop", None)
        if stop is not None:
            stop.set()
