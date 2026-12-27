"""ACP 智能体驱动（DSH subagent 插件核心）。

协议（docs/acp-agent-drive.md，实测打通）：
  ① GET /console/as/conversations/{id}/session  (Bearer consoleToken) → session JWT + link
  ② GET {link} 建 SSE 长连接（acp-connection-id 客户端自生成，必须先于 POST）
  ③ POST {link}: initialize → session/new → session/prompt，结果经 SSE 推回
     （JSON-RPC 2.0；POST 返回 202 属正常，结果只从 SSE 收）

对外能力：`AcpAgent.run(prompt)` —— 派一个任务给官方智能体并等最终回复。
定位是「把完整远程 agent 当 subagent 用」（带工具/工作区/多轮工具调用），
不是一次模型调用；额度按账号扣。

约束（实测）：
  * 会话严格绑定账号（跨账号 403 conversation access denied）→ 一个实例绑一个账号
  * session JWT 3 天过期，不缓存——每次任务现取
  * 国际版账号（cline 域名）不在此体系内
"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from typing import Any, Callable

import requests

BASE = "https://www.workbuddy.cn"
BASE = __import__("os").environ.get("WBSPY_ACP_BASE", BASE).rstrip("/")  # 测试可覆盖
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
CONVERSATION_ORIGINS = "agents,workbuddy-mp,workbuddy-app,openapi,workbuddy-deploy"
SSE_READY_WAIT = 3.0
# 视为「生命周期已结束」的会话状态（清理候选）。running/active 不动。
ENDED_STATUSES = ("closed", "ended", "archived", "finished")
# 复用会话时用 loadSession 恢复历史（否则上下文不连续）。
# 上游若不支持该方法会自动回退 session/new，可安全开启。
RESUME_CONVERSATION = (__import__("os").environ.get(
    "WBSPY_ACP_RESUME", "1") != "0")

# 模型清单（session/new 回包里的 result.models）缓存 600 秒：
# 清单变动极少，而每次探测要建 SSE 连接 + initialize + session/new，
# 冷调用约 3~5 秒，客户端每次进界面都拉一遍不划算。
MODEL_TTL_SEC = 600
# 模块级缓存：{网关账号 uid: {"at": ts, "data": {...}}}。
# 模型清单跟账号身份无关（实测各账号一致），但按账号隔离更稳，
# 免得换号后拿着旧号的清单去路由。
_MODELS_CACHE: dict[str, dict] = {}
_MODELS_LOCK = threading.Lock()


def _agent_log(msg: str) -> None:
    """ACP 驱动侧的诊断日志（始终不影响主流程）。"""
    try:
        import logging
        logging.getLogger("wbspy.acp").info(msg)
    except Exception:                                # noqa: BLE001
        pass


class AcpError(Exception):
    """ACP 驱动失败（含阶段标记，网关侧转成 HTTP 语义）。"""

    def __init__(self, stage: str, message: str, status: int = 502):
        super().__init__(f"[{stage}] {message}")
        self.stage = stage
        self.status = status


class AcpAgent:
    """绑定单个账号（须有 consoleToken）的官方智能体驱动器。"""

    def __init__(self, doc: Any, http: requests.Session | None = None):
        auth = (getattr(doc, "raw", {}) or {}).get("auth") or {}
        self.doc = doc
        self.ctok = auth.get("consoleToken") or ""
        self.http = http or requests.Session()
        if not self.ctok:
            raise AcpError("auth", "账号没有 consoleToken（先做短信云端授权）", 428)

    # -- REST 面 -------------------------------------------------------------

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.ctok}",
                "User-Agent": UA, "Accept": "application/json"}

    def list_conversations(self, size: int = 20) -> list[dict]:
        r = self.http.get(
            f"{BASE}/console/as/conversations/?type=cloud&page=1&size={size}"
            f"&conversationOrigin={CONVERSATION_ORIGINS}",
            headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("list", f"会话列表 {r.status_code}", 502)
        return (r.json().get("data") or {}).get("conversations") or []

    def delete_conversation(self, cid: str) -> None:
        """删除一个云端会话（非 200/204 视为失败抛错）。"""
        r = self.http.delete(f"{BASE}/console/as/conversations/{cid}",
                             headers=self._h(), timeout=30)
        if r.status_code not in (200, 204):
            raise AcpError("delete", f"删会话 {cid} 得到 {r.status_code}", 502)

    def cleanup_ended_conversations(
            self, size: int = 100,
            statuses: tuple[str, ...] = ENDED_STATUSES,
            dry_run: bool = True) -> dict:
        """扫描会话列表，把生命周期已结束的会话删掉（dry_run 只报告不删）。

        返回 {scanned, by_status, candidates, deleted, errors, dry_run}。
        单个删除失败不中断整体（错误进 errors 列表）。
        """
        convs = self.list_conversations(size)
        by_status: dict[str, int] = {}
        candidates: list[str] = []
        for c in convs:
            st = str(c.get("status") or "").lower()
            by_status[st or "unknown"] = by_status.get(st or "unknown", 0) + 1
            cid = str(c.get("id") or c.get("conversationId") or "")
            if st in statuses and cid:
                candidates.append(cid)
        report: dict[str, Any] = {
            "scanned": len(convs), "by_status": by_status,
            "candidates": candidates, "deleted": [], "errors": [],
            "dry_run": bool(dry_run)}
        if dry_run:
            return report
        for cid in candidates:
            try:
                self.delete_conversation(cid)
                report["deleted"].append(cid)
            except Exception as exc:                      # noqa: BLE001
                report["errors"].append({"id": cid, "error": str(exc)})
        return report

    def create_conversation(self, name: str = "dsh-subagent") -> str:
        r = self.http.post(f"{BASE}/console/as/conversations/v2",
                           json={"name": name}, headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("create", f"建会话 {r.status_code}", 502)
        data = r.json().get("data") or {}
        cid = data.get("id") or data.get("conversationId") or ""
        if not cid:
            raise AcpError("create", "响应缺会话 id")
        return cid

    def session_info(self, cid: str) -> dict:
        r = self.http.get(f"{BASE}/console/as/conversations/{cid}/session",
                          headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("session", f"取 session {r.status_code}：{r.text[:120]}",
                           502 if r.status_code < 500 else 504)
        info = r.json().get("data") or {}
        if not (info.get("token") and info.get("link")):
            raise AcpError("session", "session 详情缺 token/link")
        return info

    # -- ACP 面（SSE + JSON-RPC）---------------------------------------------

    def run(self, prompt: str, conv_id: str | None = None,
            max_wait: float = 240.0, model: str | None = None,
            on_event: Callable[[dict], None] | None = None) -> dict:
        """派任务并等最终回复。conv_id 缺省自动建新会话。

        model：可选模型名（session/new params 带上，云端未实测确认字段，
        取自 /console/enterprises/personal/models 列表，如 hy4flash）。
        返回 {"reply","thought","tools","conversation_id","session_id"}；
        reply = 聚合的 agent_message_chunk（最终答案），thought/tools 仅留痕。
        """
        cid = conv_id or self.create_conversation()
        info = self.session_info(cid)
        link, stok = info["link"], info["token"]
        conn_id = str(uuid.uuid4())
        evq: queue.Queue = queue.Queue()

        # 服务端在 SSE 响应头回传权威 Connection-Id（白盒逆向，见
        # docs/protocols/acp-client.md §2.3）。客户端自生成的 UUID 只是
        # 提案值，拿到响应头后必须切换；缺失时回退到提案值以保持兼容。
        conn = {"id": conn_id, "token": stok, "ready": threading.Event()}

        def reader():
            try:
                resp = self.http.get(link, headers=self._acp_headers(stok, conn_id),
                                     stream=True, timeout=(10, max_wait + 60))
                srv_id = (resp.headers.get("Acp-Connection-Id") or "").strip()
                if srv_id:
                    conn["id"] = srv_id
                # 服务端可下发新 session JWT，静默替换（§2.4）。
                new_tok = (resp.headers.get("acp-session-token") or "").strip()
                if new_tok:
                    conn["token"] = new_tok
                conn["ready"].set()
                evq.put(("http", resp.status_code))
                if resp.status_code != 200:
                    return
                for line in _iter_sse_lines(resp):
                    if line and line.startswith("data:"):
                        evq.put(("data", line[5:].strip()))
            except Exception as exc:                     # noqa: BLE001
                conn["ready"].set()
                evq.put(("err", repr(exc)))

        threading.Thread(target=reader, daemon=True).start()
        # 建连完成（拿到响应头）再发 RPC，避免 POST 早于连接注册。
        # 超时则继续——服务端可能慢，后续 _rpc_wait 会给出真正的失败原因。
        conn["ready"].wait(SSE_READY_WAIT * 3)
        time.sleep(SSE_READY_WAIT)

        def post(obj: dict) -> requests.Response:
            h = self._acp_headers(conn["token"], conn["id"])
            h["x-request-id"] = uuid.uuid4().hex
            return self.http.post(link, headers=h, json=obj, timeout=90)

        # initialize（能力声明，不校验内容——失败在后续步骤暴露）
        post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": True,
                                          "writeTextFile": True}},
            "clientInfo": {"name": "wbspy-agent", "version": "0.2.83"}}})
        time.sleep(2.0)

        prompt_id = 3
        pick_sess = (lambda j: (j.get("result") or {}).get("sessionId")
                     or (j.get("params") or {}).get("sessionId"))
        sess_id = None
        if conv_id and RESUME_CONVERSATION:
            sess_id = self._rpc_wait(post, evq, 2, {
                "jsonrpc": "2.0", "id": 2, "method": "loadSession",
                "params": {"sessionId": cid,
                           "cwd": info.get("cwd") or "/workspace",
                           "mcpServers": []}}, pick_sess, wait=max_wait / 2)
            if sess_id:
                _agent_log(f"[acp] 会话 {cid[:12]}… 已恢复历史（loadSession）")
        if not sess_id:
            new_params: dict = {"cwd": info.get("cwd") or "/workspace",
                                "mcpServers": []}
            if model:  # 未实测字段，先按 configOptions 语义透传；抓包确认后校正
                new_params["configOptions"] = {"model": model}
            sess_id = self._rpc_wait(post, evq, 2, {
                "jsonrpc": "2.0", "id": 2, "method": "session/new",
                "params": new_params}, pick_sess, wait=max_wait / 2)

        if not sess_id:
            raise AcpError("session/new", "未从 SSE 收到 sessionId", 504)

        # session/prompt → 等结果行（id 匹配）并聚合 message chunk
        try:
            reply, thought, tools = self._prompt_wait(
                post, evq, prompt_id, sess_id, prompt, on_event,
                wait=max_wait)
        finally:
            # 主动关闭服务端连接（§4）。不关的话服务端要等超时回收，
            # 高频派任务会攒下僵尸连接，可能触发上游限流。
            self._close_connection(link, conn["token"], conn["id"])
        return {"reply": reply, "thought": thought, "tools": tools,
                "conversation_id": cid, "session_id": sess_id}

    def invalidate_history(self, conv_id: str | None = None) -> bool:
        """清掉某会话的历史缓存（发消息成功后调用）。

        网关侧在 :func:`create_app` 里把 ``hist_cache`` 回调挂到
        ``app.state.hist_invalidator``；驱动侧不直接依赖 FastAPI，
        只通过这个接口通知，进程内缓存单例即可（无需跨进程）。
        """
        hook = getattr(AcpAgent, "history_invalidator", None)
        if hook is None:
            return False
        try:
            return bool(hook(conv_id)) if conv_id else bool(hook())
        except Exception as exc:                         # noqa: BLE001
            _agent_log(f"[acp] 清历史缓存失败（忽略）：{exc}")
            return False

    # -- 模型清单 -------------------------------------------------------------

    def list_models(self, force: bool = False) -> dict:
        """拉当前 agent 可用模型清单（session/new 回包里的 result.models）。

        实测：session/new 的 result 带 models 数组 + currentModelId。
        走同一套 SSE + JSON-RPC 信道，拿到回包后不等 prompt 直接关连接。
        结果按账号缓存 ``MODEL_TTL_SEC``（600 秒）；force=True 绕过缓存。

        返回 ``{"models": [...], "currentModelId": str|None, "cached": bool,
        "cachedAt": float, "count": int}``
        """
        uid = str(getattr(self.doc, "uid", "") or "")
        now = time.time()
        if not force:
            with _MODELS_LOCK:
                hit = _MODELS_CACHE.get(uid)
            if hit and now - hit["at"] < MODEL_TTL_SEC:
                body = dict(hit["data"])
                body["cached"] = True
                body["cachedAt"] = hit["at"]
                body["age"] = round(now - hit["at"], 1)
                return body

        # session/new 的 sessionId 必须是云端会话 id：优先用传入/最近会话，
        # 否则现建一个（不污染既有会话，且建会话很便宜）。
        cid = self._model_probe_cid()
        info = self.session_info(cid)
        data = self._probe_models(info, cid)

        body = {"models": data["models"],
                "currentModelId": data.get("currentModelId"),
                "count": len(data["models"]),
                "cached": False,
                "cachedAt": now}
        with _MODELS_LOCK:
            _MODELS_CACHE[uid] = {"at": now, "data": dict(body, cached=False)}
        return body

    def _model_probe_cid(self) -> str:
        """探测用会话 id。

        坑：``session/new`` 的 ``sessionId`` 必须是**已存在的云端会话 id**，
        传空串上游不报错、直接把 session 建在空 id 上，之后
        ``GET /session`` 才 404（conversation not found），白等一轮。
        所以这里必须拿一个真会话：实例记忆 > 最近一个会话 > 现建一个。
        """
        cid = getattr(self, "_probe_cid", None)
        if cid:
            return cid
        convs = []
        try:
            convs = self.list_conversations(1)
        except Exception as exc:                         # noqa: BLE001
            _agent_log(f"[acp] 模型探测取会话列表失败：{exc}")
        cid = ""
        if convs and isinstance(convs[0], dict):
            cid = (convs[0].get("id") or convs[0].get("conversationId")
                   or convs[0].get("conversation_id") or "")
        if not cid:
            cid = self.create_conversation("wbspy-model-probe")
            _agent_log(f"[acp] 模型探测新建会话 {cid}")
        self._probe_cid = cid
        return cid

    def _probe_models(self, info: dict, cid: str, max_wait: float = 45.0) -> dict:
        """建 SSE → initialize → session/new，从回包里取 models。"""
        link, stok = info["link"], info["token"]
        conn_id = str(uuid.uuid4())
        evq: queue.Queue = queue.Queue()
        conn = {"id": conn_id, "token": stok, "ready": threading.Event()}

        def reader():
            try:
                resp = self.http.get(link, headers=self._acp_headers(stok, conn_id),
                                     stream=True, timeout=(10, max_wait + 30))
                srv = (resp.headers.get("Acp-Connection-Id") or "").strip()
                if srv:
                    conn["id"] = srv
                ntok = (resp.headers.get("acp-session-token") or "").strip()
                if ntok:
                    conn["token"] = ntok
                conn["ready"].set()
                if resp.status_code != 200:
                    evq.put(("http", resp.status_code))
                    return
                for line in _iter_sse_lines(resp):
                    if line and line.startswith("data:"):
                        evq.put(("data", line[5:].strip()))
            except Exception as exc:                     # noqa: BLE001
                conn["ready"].set()
                evq.put(("err", repr(exc)))

        threading.Thread(target=reader, daemon=True,
                         name="acp-models").start()
        conn["ready"].wait(SSE_READY_WAIT * 3)
        time.sleep(SSE_READY_WAIT)

        def post(obj: dict) -> requests.Response:
            h = self._acp_headers(conn["token"], conn["id"])
            h["x-request-id"] = uuid.uuid4().hex
            return self.http.post(link, headers=h, json=obj, timeout=30)

        try:
            post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": True,
                                              "writeTextFile": True}}}})
            time.sleep(1.0)
            post({"jsonrpc": "2.0", "id": 2, "method": "session/new",
                  "params": {"sessionId": cid,
                             "cwd": info.get("cwd") or "/workspace",
                             "mcpServers": []}})
            return self._collect_models(evq, max_wait)
        finally:
            self._close_connection(link, conn["token"], conn["id"])

    def _collect_models(self, evq: queue.Queue, wait: float) -> dict:
        """从 SSE 里等 id==2 的 session/new 回包，抽 models。"""
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                kind, val = evq.get(timeout=1)
            except queue.Empty:
                continue
            if kind == "err":
                raise AcpError("sse", f"SSE 连接异常：{val}", 502)
            if kind == "http":
                raise AcpError("sse", f"SSE 建连失败 HTTP {val}", 502)
            if kind != "data":
                continue
            try:
                j = json.loads(val)
            except Exception:                            # noqa: BLE001
                continue
            if j.get("id") != 2:
                continue
            err = j.get("error")
            if err:
                raise AcpError("session/new", str(err.get("message") or err)[:200])
            res = j.get("result") or {}
            clean, cur = _extract_models(res)
            if not clean:
                raise AcpError("session/new",
                               "回包 result 里没有 models 清单", 502)
            return {"models": clean, "currentModelId": cur,
                    "sessionId": res.get("sessionId")}
        raise AcpError("session/new", "等 session/new 回包超时", 504)

    @staticmethod
    def cached_models(uid: str) -> dict | None:
        """读模块级模型缓存（网关侧清缓存/看状态用）。"""
        with _MODELS_LOCK:
            hit = _MODELS_CACHE.get(str(uid or ""))
        return dict(hit) if hit else None

    @staticmethod
    def invalidate_models(uid: str = "") -> int:
        """清模型缓存（uid 为空则全清），返回清掉的条数。"""
        with _MODELS_LOCK:
            if uid:
                return 1 if _MODELS_CACHE.pop(str(uid), None) else 0
            n = len(_MODELS_CACHE)
            _MODELS_CACHE.clear()
            return n

    # -- 历史记录 / 产物 ------------------------------------------------------

    def history(self, conv_id: str, max_wait: float = 45.0) -> dict:
        """用 session/load 拉回历史，聚合成可渲染的消息序列。

        协议见 docs/protocols/collab-files-history.md §1。
        - user / agent 消息按 messageId 聚合多个 chunk
        - artifact 事件收集成文件清单
        - 剥掉 <user_message uid="..."/> 标记
        """
        info = self.session_info(conv_id)
        link, stok = info["link"], info["token"]
        conn_id = str(uuid.uuid4())
        evq: queue.Queue = queue.Queue()
        conn = {"id": conn_id, "token": stok, "ready": threading.Event()}

        def reader():
            try:
                resp = self.http.get(link, headers=self._acp_headers(stok, conn_id),
                                     stream=True, timeout=(10, max_wait + 30))
                srv = (resp.headers.get("Acp-Connection-Id") or "").strip()
                if srv:
                    conn["id"] = srv
                ntok = (resp.headers.get("acp-session-token") or "").strip()
                if ntok:
                    conn["token"] = ntok
                conn["ready"].set()
                if resp.status_code != 200:
                    evq.put(("http", resp.status_code))
                    return
                for line in _iter_sse_lines(resp):
                    if line and line.startswith("data:"):
                        evq.put(("data", line[5:].strip()))
            except Exception as exc:                     # noqa: BLE001
                conn["ready"].set()
                evq.put(("err", repr(exc)))

        threading.Thread(target=reader, daemon=True).start()
        conn["ready"].wait(SSE_READY_WAIT * 3)
        time.sleep(SSE_READY_WAIT)

        def post(obj: dict) -> requests.Response:
            h = self._acp_headers(conn["token"], conn["id"])
            h["x-request-id"] = uuid.uuid4().hex
            return self.http.post(link, headers=h, json=obj, timeout=60)

        try:
            post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": True,
                                              "writeTextFile": True}}}})
            time.sleep(1.0)
            post({"jsonrpc": "2.0", "id": 2, "method": "session/load",
                  "params": {"sessionId": conv_id,
                             "cwd": info.get("cwd") or "/workspace",
                             "mcpServers": []}})
            return self._collect_history(evq, max_wait)
        finally:
            self._close_connection(link, conn["token"], conn["id"])

    def _collect_history(self, evq: queue.Queue, wait: float) -> dict:
        users: dict[str, dict] = {}
        agents: dict[str, dict] = {}
        tool_calls: list[dict] = []
        order: list[tuple[str, str]] = []           # (kind, key) 保序
        artifacts: dict[str, dict] = {}
        title = ""
        deadline = time.time() + wait
        quiet_since = time.time()
        last_msg_at = time.time()
        msgs_ready = False
        pending_msg = False

        while time.time() < deadline:
            try:
                kind, val = evq.get(timeout=1)
            except queue.Empty:
                # 静默判据只看「消息」而不是所有事件：artifact 会有近千条
                # 持续推进，用全局静默窗口永远等不到，会一路拖到 deadline。
                idle = time.time() - last_msg_at
                if msgs_ready and idle > 6.0:
                    break
                if (order or artifacts) and time.time() - quiet_since > 15.0:
                    break
                continue
            if kind == "err":
                break
            if kind != "data":
                continue
            try:
                j = json.loads(val)
            except Exception:                            # noqa: BLE001
                continue
            quiet_since = time.time()
            if j.get("id") == 2:                         # load 完成的回执
                continue
            meth = j.get("method")
            params = j.get("params") or {}

            # artifact 是顶层 method，不在 session/update 里（实测）
            if meth == "_codebuddy.ai/artifact":
                art = params.get("artifact") or {}
                uri = str(art.get("uri") or "")
                if uri:
                    path = uri[len("agent://"):] if uri.startswith("agent://") else uri
                    artifacts[path] = {
                        "path": path,
                        "name": art.get("name") or path.rsplit("/", 1)[-1],
                        "title": art.get("title") or "",
                        "type": art.get("type") or "",
                        "event": params.get("event") or "",
                    }
                continue

            if meth != "session/update":
                continue
            u = params.get("update") or {}
            su = u.get("sessionUpdate", "")
            meta = u.get("_meta") or {}
            cbm = meta.get("codebuddy.ai") or {}
            mid = cbm.get("messageId") or cbm.get("uuid") or ""
            req = cbm.get("conversationRequestId") or ""
            c = u.get("content") or {}
            txt = c.get("text", "") if isinstance(c, dict) else ""

            if su in ("user_message_chunk", "agent_message_chunk"):
                last_msg_at = time.time()
                quiet_since = last_msg_at
                msgs_ready = True

            if su == "user_message_chunk" and txt:
                key = mid or req or f"u{len(users)}"
                if key not in users:
                    users[key] = {"text": "", "req": req}
                    order.append(("user", key))
                users[key]["text"] += txt
            elif su == "agent_message_chunk" and txt:
                key = mid or f"a{len(agents)}"
                if key not in agents:
                    agents[key] = {"text": "", "req": req}
                    order.append(("agent", key))
                agents[key]["text"] += txt
            elif su == "tool_call":
                tool_calls.append({
                    "title": str(u.get("title") or u.get("kind") or "tool")[:120],
                    "status": u.get("status") or "",
                    "req": req,
                })
            elif su == "session_info_update":
                if u.get("title"):
                    title = str(u["title"])

        msgs = []
        for kind, key in order:
            if kind == "user":
                t = _strip_user_tag(users[key]["text"])
                if t:
                    msgs.append({"role": "user", "text": t,
                                 "requestId": users[key]["req"]})
            else:
                t = agents[key]["text"].strip()
                if t:
                    msgs.append({"role": "agent", "text": t,
                                 "requestId": agents[key]["req"]})
        return {
            "title": title,
            "messages": msgs,
            "tools": tool_calls,
            "artifacts": list(artifacts.values()),
            "sessionId": None,
        }

    # -- 沙箱文件 ------------------------------------------------------------

    def _sandbox(self, conv_id: str) -> dict:
        """返回 {endpoint, token, sandboxId}；endpoint 缺失时由 e2bEndpoint 推导。"""
        info = self.session_info(conv_id)
        dep = (info.get("e2bDataEndpoint") or "").strip()
        if not dep:
            ep = (info.get("e2bEndpoint") or "").replace("/v2", "/console")
            sid = info.get("sandboxId") or conv_id
            dom = info.get("clusterDomainSuffix") or "workbuddy.agentos-worker.net"
            dep = f"https://49983-{sid}.{dom}" if ep else ""
        if not dep:
            raise AcpError("sandbox", "沙箱数据端点不可用", 502)
        dep = dep.replace("http://", "https://").rstrip("/")
        return {"endpoint": dep, "token": info["token"],
                "sandboxId": info.get("sandboxId") or conv_id}

    def list_files(self, conv_id: str, path: str = "/workspace",
                   depth: int = 2) -> list[dict]:
        """列沙箱目录（ListDir），返回扁平条目。"""
        sb = self._sandbox(conv_id)
        r = self.http.post(
            f"{sb['endpoint']}/filesystem.Filesystem/ListDir",
            headers={"Content-Type": "application/json",
                     "Connect-Protocol-Version": "1",
                     "X-Access-Token": sb["token"], "User-Agent": UA},
            json={"path": path, "depth": int(depth)}, timeout=30)
        if r.status_code != 200:
            raise AcpError("listdir", f"ListDir {r.status_code}：{r.text[:120]}",
                           502 if r.status_code < 500 else 504)
        entries = r.json().get("entries") or []
        out = []
        for e in entries:
            t = str(e.get("type") or "")
            is_dir = t in ("FILE_TYPE_DIR", "FILE_TYPE_DIRECTORY") or t == "2"
            try:
                size = int(e.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            out.append({
                "path": e.get("path") or "",
                "name": e.get("name") or "",
                "dir": is_dir,
                "size": size,
            })
        return out

    def read_file(self, conv_id: str, path: str) -> tuple[bytes, str]:
        """读沙箱文件，返回 (bytes, content_type)。"""
        sb = self._sandbox(conv_id)
        from urllib.parse import quote
        r = self.http.get(
            f"{sb['endpoint']}/files?path={quote(path)}",
            headers={"X-Access-Token": sb["token"], "User-Agent": UA},
            timeout=60)
        if r.status_code != 200:
            raise AcpError("readfile",
                           f"读文件 {r.status_code}：{r.text[:160]}",
                           404 if r.status_code == 400 else 502)
        return r.content, (r.headers.get("Content-Type") or "application/octet-stream")

    # -- 协作（项目成员）------------------------------------------------------

    def project_members(self, project_id: str) -> dict:
        r = self.http.get(f"{BASE}/console/as/projects/{project_id}/members",
                          headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("members", f"成员列表 {r.status_code}", 502)
        items = (r.json().get("data") or {}).get("items") or []
        return {
            "members": [{
                "userId": m.get("userId") or "",
                "nickname": m.get("nickname") or "",
                "role": m.get("role") or "",
                "roleId": m.get("roleId") or "",
            } for m in items],
            "count": len(items),
        }

    # -- 任务协作（会话成员，即 APP 里「加号」邀请的那套）--------------------

    def task_members(self, conv_id: str) -> dict:
        """列任务（会话）成员。roleId: task.owner / task.collaborator。"""
        r = self.http.get(
            f"{BASE}/console/as/conversations/{conv_id}/members",
            headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("task_members", f"任务成员 {r.status_code}", 502)
        items = (r.json().get("data") or {}).get("items") or []
        return {
            "members": [{
                "userId": m.get("userId") or "",
                "nickname": m.get("nickname") or "",
                "role": m.get("role") or "",
                "roleId": m.get("roleId") or "",
                "invitedBy": m.get("invitedBy") or "",
                "joinedAt": m.get("joinedAt") or "",
            } for m in items],
            "count": len(items),
        }

    def task_invite(self, conv_id: str, project_id: str, invitee_uid: str) -> dict:
        """把一个项目成员加进任务（APP 里点加号的效果）。

        仅任务 owner 可调用，否则 403 not a task collaborator。
        对已是成员的人是**幂等**的：返回 200 并给出该成员记录。
        """
        r = self.http.post(
            f"{BASE}/console/as/tasks/{conv_id}/collaboration/invite",
            headers=self._h(), timeout=30,
            json={"projectId": project_id, "inviteeUid": invitee_uid})
        if r.status_code != 200:
            body = r.text[:200]
            raise AcpError("task_invite", f"邀请失败 {r.status_code}：{body}", 403
                           if r.status_code == 403 else 502)
        return r.json().get("data") or {}

    def task_remove_member(self, conv_id: str, user_id: str) -> dict:
        """把成员移出任务。仅 owner 可调用。"""
        r = self.http.delete(
            f"{BASE}/console/as/conversations/{conv_id}/members/{user_id}",
            headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("task_remove", f"移除失败 {r.status_code}：{r.text[:160]}",
                           403 if r.status_code == 403 else 502)
        return r.json().get("data") or {}

    def task_invite_link(self, conv_id: str, expires_in: int | None = None) -> dict:
        """生成任务邀请链接（点开即可加入）。"""
        body: dict = {}
        if expires_in:
            body["expiresIn"] = int(expires_in)
        r = self.http.post(
            f"{BASE}/console/as/tasks/{conv_id}/collaboration/invite-link",
            headers=self._h(), timeout=30, json=body)
        if r.status_code != 200:
            raise AcpError("invite_link", f"生成链接失败 {r.status_code}：{r.text[:160]}",
                           403 if r.status_code == 403 else 502)
        return r.json().get("data") or {}

    def project_join_entry(self, project_id: str) -> dict:
        r = self.http.get(f"{BASE}/console/as/projects/{project_id}/join-entry",
                          headers=self._h(), timeout=30)
        if r.status_code != 200:
            raise AcpError("join_entry", f"join-entry {r.status_code}", 502)
        return r.json().get("data") or {}

    def _close_connection(self, link: str, stok: str, conn_id: str) -> None:
        """DELETE {link} 主动回收连接，5 秒超时，失败只记日志不阻塞。"""
        try:
            self.http.delete(link, headers=self._acp_headers(stok, conn_id),
                             timeout=5)
        except Exception as exc:                         # noqa: BLE001
            _agent_log(f"[acp] 关闭连接失败（忽略）：{type(exc).__name__}: {exc}")

    def _acp_headers(self, stok: str, conn_id: str) -> dict:
        return {"Authorization": f"Bearer {stok}",
                "acp-connection-id": conn_id,
                "x-teams-mode": "true",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Origin": BASE, "Referer": BASE + "/",
                "User-Agent": UA}

    def _rpc_wait(self, post, evq, rid: int, body: dict, pick: Callable,
                  wait: float) -> Any:
        post(body)
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                kind, val = evq.get(timeout=1)
            except queue.Empty:
                continue
            if kind != "data":
                continue
            try:
                j = json.loads(val)
            except Exception:                            # noqa: BLE001
                continue
            got = pick(j)
            if got:
                return got
        return None

    def _prompt_wait(self, post, evq, pid: int, sess_id: str, prompt: str,
                     on_event, wait: float) -> tuple[str, str, str]:
        post({"jsonrpc": "2.0", "id": pid, "method": "session/prompt",
              "params": {"sessionId": sess_id,
                         "prompt": [{"type": "text", "text": prompt}]}})
        reply: list[str] = []
        thought: list[str] = []
        tools: list[str] = []
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                kind, val = evq.get(timeout=1)
            except queue.Empty:
                continue
            if kind == "err":
                raise AcpError("sse", f"SSE 连接异常：{val}", 502)
            if kind != "data":
                continue
            try:
                j = json.loads(val)
            except Exception:                            # noqa: BLE001
                continue
            if j.get("id") == pid:                       # 任务结束
                err = j.get("error")
                if err:
                    raise AcpError("prompt", str(err.get("message") or err)[:200])
                break
            if j.get("method") != "session/update":
                continue
            u = (j.get("params") or {}).get("update") or {}
            su = u.get("sessionUpdate", "")
            c = u.get("content") or {}
            txt = c.get("text", "") if isinstance(c, dict) else ""
            if su == "agent_message_chunk" and txt:
                reply.append(txt)
            elif su == "agent_thought_chunk" and txt:
                thought.append(txt)
            elif su == "tool_call":
                tools.append(str(u.get("title") or "")[:120])
            if on_event:
                try:
                    on_event(u)
                except Exception:                        # noqa: BLE001
                    pass
        return "".join(reply), "".join(thought), tools


def _extract_models(result: dict) -> tuple[list[dict], str | None]:
    """从 session/new 回包里抽模型清单与当前模型 id。

    **实测回包形状**（与直觉不同，踩过坑）::

        result.models = {
            "currentModelId": "auto",
            "availableModels": [{"modelId": "...", "name": "..."}],   # 精简索引
            "_meta": {"codebuddy.ai": {"availableModels": [ {...完整模型对象...} ]}},
        }

    ``result.models`` 是**对象**而不是数组；完整字段（maxInputTokens /
    supportsReasoning / reasoning / relatedModels / credits …）藏在
    ``_meta["codebuddy.ai"].availableModels``（18 条），外层
    ``availableModels`` 只有 modelId + name。因此优先取 _meta 里的完整
    对象，取不到才退回外层精简项（补 ``id`` 字段）。
    """
    raw = result.get("models")
    cur = None
    if isinstance(raw, dict):
        cur = raw.get("currentModelId")
        inner = (raw.get("_meta") or {})
        full: list = []
        if isinstance(inner, dict):
            for ns in inner.values():                    # 各命名空间（codebuddy.ai …）
                if isinstance(ns, dict):
                    cand = ns.get("availableModels")
                    if isinstance(cand, list):
                        full.extend(cand)
        if full:
            models = full
        else:
            brief = raw.get("availableModels") or []
            models = [{**b, "id": b.get("modelId")}
                      for b in brief if isinstance(b, dict)]
    elif isinstance(raw, list):
        models = raw
    else:
        models = []
    # 补 id：个别条目只给了 modelId
    clean: list[dict] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        if not m.get("id") and m.get("modelId"):
            m = {**m, "id": m["modelId"]}
        if m.get("id"):
            clean.append(m)
    if not cur:
        cur = ((result.get("model") or {}).get("id")
               or (result.get("currentModel") or {}).get("id"))
    return clean, cur


def _iter_sse_lines(resp) -> "Any":
    """按 UTF-8 解码 SSE 数据行。

    requests 的 decode_unicode=True 在响应头缺 charset 时按 ISO-8859-1
    解码，会把中文拆成乱码（实测：agent 回复的中文全变成 è¿å 这种）。
    因此改为拿原始 bytes 自己按 UTF-8 解码。
    """
    for raw in resp.iter_lines(chunk_size=1):
        if not raw:
            continue
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            yield raw.decode("utf-8", "replace")


_USER_TAG_RE = __import__("re").compile(r'<user_message\b[^>]*/?>\s*')


def _strip_user_tag(text: str) -> str:
    """剥掉云端给用户消息加的 <user_message uid="..."/> 前缀。"""
    return _USER_TAG_RE.sub("", text or "").strip()


def pick_agent_doc(documents: list) -> Any:
    """账号池里第一个带 consoleToken 的账号（ACP 驱动的前提）。"""
    for d in documents:
        if ((getattr(d, "raw", {}) or {}).get("auth") or {}).get("consoleToken"):
            return d
    return None
