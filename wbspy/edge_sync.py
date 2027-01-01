"""手机连接网关：复刻 WorkBuddy 桌面端 edge-sync 协议的最小子集。

让手机 App 的「连接电脑端」把 wbspy 当成一台桌面端直连使用。

协议四步（详见 docs/mobile-pairing-protocol.md，凭据来自桌面端 5.6.2 逆向）：

1. PUT  /console/as/conversation-sync/devices/remote-view   {deviceId, flag:1}
2. POST /edge-cloud/credentials                             → connectToken 等
3. WSS  wss://<host>/cf-connect/websocket?untrusted_uid=<uid>
        Centrifuge JSON 协议 connect(token) → subscribe user:<uid>:devices
4. 每 30s（服务端下发 heartbeatIntervalMs）publish device.online 心跳

手机下行指令经云端通道 push 到本端：
    {"type": "...", "args": [...], "requestId": "...",
     "replyChannel": "reply:<requestId>#<uid>"}
handler 结果直接 publish 到 replyChannel（该通道含 "#"，无需订阅 token）。

线程模型：单线程事件循环（recv 1s 超时驱动心跳计时），无共享竞态。
断线自动重连（指数退避），credentials 过期由重连时重取覆盖。
"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid as uuid_mod
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .cdp import MiniWs, WsError, WsTimeout

# ---------------------------------------------------------------------------
# 协议常量（逆向自 edge-sync/server/index.cjs · ChSdk 2.3.7）
# ---------------------------------------------------------------------------

API_PATH_CREDENTIALS = "/edge-cloud/credentials"
API_PATH_REMOTE_VIEW = "/console/as/conversation-sync/devices/remote-view"

CH_SDK_VERSION = "2.3.7"
APP_VERSION = "5.13.2"  # 对齐官方最新桌面端（2026-12-18 发布），过低会被移动端拒连

EVENT_DEVICE_ONLINE = "device.online"
EVENT_DEVICE_OFFLINE = "device.offline"

DEFAULT_HEARTBEAT_S = 30.0
MIN_HEARTBEAT_S = 10.0                       # 服务端下发值兜底防抖
CONNECT_TIMEOUT_S = 10.0
PUMP_TICK_S = 1.0                            # recv 空转步长（驱动心跳/开关）
RECONNECT_BASE_S = 2.0
RECONNECT_MAX_S = 60.0
SCAN_S = 15.0                                 # 监督循环对账周期（池子增删账号）


class MobileGatewayError(Exception):
    """手机连接网关协议层失败（credentials/WS/订阅）。"""


# ---------------------------------------------------------------------------
# HTTP 两步（第 1、2 步）
# ---------------------------------------------------------------------------

def auth_headers(doc) -> dict:
    """WorkBuddy API 鉴权头（对齐桌面端 axios 实例：Bearer + X-User-Id）。"""
    return {"Authorization": f"Bearer {doc.token}", "X-User-Id": doc.uid}


def fetch_credentials(doc, http, device_id: str, device_name: str,
                      app_version: str = APP_VERSION) -> dict:
    """第 2 步：POST /edge-cloud/credentials 换 channel 凭据。

    doc: Document（workbuddy 账号，须明文 token）
    http: requests.Session（由调用方复用连接池）
    """
    body = {
        "userId": doc.uid,
        "deviceId": device_id,
        "clientType": "desktop",
        "deviceName": device_name,
        "useDefaultScopes": True,
        "chSdkVersion": CH_SDK_VERSION,
        "appVersion": app_version,
        "capabilities": {"decompress": []},
    }
    resp = http.post(_origin(doc) + API_PATH_CREDENTIALS, json=body,
                     headers={**auth_headers(doc), "Content-Type": "application/json"},
                     timeout=15)
    if resp.status_code == 401:
        raise MobileGatewayError("credentials 401：账号 token 失效")
    if resp.status_code == 403:
        raise MobileGatewayError("credentials 403：拒绝（账号权限或风控）")
    if resp.status_code != 200:
        raise MobileGatewayError(f"credentials HTTP {resp.status_code}：{resp.text[:200]}")
    data = resp.json()
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    missing = [k for k in ("connectToken", "cfWsUrl") if not inner.get(k)]
    if missing:
        raise MobileGatewayError(f"credentials 响应缺字段：{','.join(missing)}")
    return inner


def set_remote_view(doc, http, device_id: str, flag: int = 1) -> None:
    """第 1 步：注册/注销「允许移动端连接」（1=允许，2=拒绝）。"""
    resp = http.put(_origin(doc) + API_PATH_REMOTE_VIEW,
                    json={"deviceId": device_id, "flag": flag},
                    headers={**auth_headers(doc), "Content-Type": "application/json"},
                    timeout=15)
    if resp.status_code not in (200, 201, 204):
        raise MobileGatewayError(
            f"remote-view HTTP {resp.status_code}：{resp.text[:200]}")


def _origin(doc) -> str:
    """账号对应的 API origin（buddy 渠道按区域走 cn/global 域）。"""
    api = getattr(doc, "api", None)
    return api.rstrip("/") if api else "https://www.workbuddy.cn"


# ---------------------------------------------------------------------------
# Centrifuge JSON 协议最小客户端（第 3、4 步）
# ---------------------------------------------------------------------------

class CentrifugeWs:
    """单连接 Centrifuge JSON 客户端：connect / subscribe / publish / ping。

    push（服务端主动消息）由 request 调用顺带缓存，pump 主循环经
    next_message 统一消费——单线程所有权，无锁。
    """

    def __init__(self, url: str, timeout: float = CONNECT_TIMEOUT_S):
        p = urlparse(url)
        if p.scheme not in ("ws", "wss") or not p.hostname:
            raise MobileGatewayError(f"非法 cfWsUrl：{url}")
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        self._ws = MiniWs(p.hostname, p.port or (443 if p.scheme == "wss" else 80),
                          path, timeout, use_tls=(p.scheme == "wss"))
        self._id = 0
        self._pushes: list[dict] = []

    def close(self) -> None:
        self._ws.close()

    # -- 帧收发 ---------------------------------------------------------------

    @staticmethod
    def _parse_lines(text: str) -> list[dict]:
        """一帧可能含多行 JSON（Centrifuge 以 \n 分隔多消息）→ 逐行解析。"""
        out = []
        for line in text.split("\n"):
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def _request(self, method: str, params: dict | None = None,
                 timeout: float = 10.0) -> dict:
        """发请求帧 → 等同名响应；途中收到的 push 缓存、服务端 ping 自动回。

        Centrifuge 客户端命令帧形状：{"id": N, "<method>": <params>}
        （方法名是键，不是 {"method":..,"params":..}——与服务端回复帧同构，
        这也是 3501 bad request 的根源）。
        """
        self._id += 1
        mid = self._id
        self._ws.send_text(json.dumps({**({"id": mid}), method: params or {}}))
        deadline = time.time() + timeout
        while True:
            for obj in self._parse_lines(self._ws.recv_message(deadline)):
                if obj.get("id") == mid:
                    err = obj.get("error")
                    if err:
                        raise MobileGatewayError(
                            f"{method} 被拒绝：code={err.get('code')} {err.get('message', '')[:160]}")
                    return obj
                if "disconnect" in obj:
                    d = obj["disconnect"]
                    raise MobileGatewayError(
                        f"服务端断开：code={d.get('code')} reason={d.get('reason')}")
                if "push" in obj:
                    self._pushes.append(obj["push"])
                elif "id" not in obj:
                    self.pong()                   # 服务端心跳帧（空 {}）→ 回空 pong

    def connect(self, token: str, name: str = "js", version: str = "") -> dict:
        """第 3 步 a：连接鉴权。返回服务端 connect 信息（含 ping 间隔）。"""
        params = {"token": token}
        if name:
            params["name"] = name
        if version:
            params["version"] = version
        obj = self._request("connect", params)
        info = obj.get("connect") or {}
        if info.get("expires") and not info.get("refresh_required"):
            pass                                  # expires 由调用方凭续期兜底
        return info

    def subscribe(self, channel: str, token: str | None = None) -> dict:
        obj = self._request("subscribe", {k: v for k, v in {
            "channel": channel, "token": token or None, "recoverable": False,
        }.items() if v is not None})
        return obj.get("subscribe") or {}

    def publish(self, channel: str, data: Any) -> dict:
        obj = self._request("publish", {"channel": channel, "data": data})
        return obj.get("publish") or {}

    def pong(self) -> None:
        """回应服务端心跳：空命令帧 {}（对齐 js-centrifuge 的 _sendPong）。

        注意不能回 {"id":N,"ping":{}}——服务端会视作非法指令直接断连。
        """
        self._ws.send_text("{}")

    # -- 消息泵 ---------------------------------------------------------------

    def next_message(self, timeout: float) -> dict | None:
        """取一条待处理消息（push 优先，其次底层新帧）；超时返回 None。

        服务端 ping 在此自动应答；disconnect 抛 MobileGatewayError。
        """
        if self._pushes:
            return {"push": self._pushes.pop(0)}
        deadline = time.time() + timeout
        while True:
            for obj in self._parse_lines(self._ws.recv_message(deadline)):
                if "push" in obj:
                    return {"push": obj["push"]}
                if "disconnect" in obj:
                    d = obj["disconnect"]
                    raise MobileGatewayError(
                        f"服务端断开：code={d.get('code')} reason={d.get('reason')}")
                if "id" not in obj:
                    self.pong()                   # 服务端心跳帧（空 {}）→ 回空 pong
                    continue
                # 带 id 但没有对应请求在等（异常时序）→ 忽略，继续读
            if time.time() > deadline:
                return None


# ---------------------------------------------------------------------------
# 指令路由（可插拔 handler，模仿 edge-sync 的 ChannelCommandRouter）
# ---------------------------------------------------------------------------

class CommandRouter:
    """type → handler 注册表；未注册指令走形状感知兜底（_generic_reply）。"""

    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[dict], Any]] = {}

    def on(self, cmd_type: str, handler: Callable[[dict], Any]) -> None:
        self._handlers[cmd_type] = handler

    def off(self, cmd_type: str) -> None:
        self._handlers.pop(cmd_type, None)

    def types(self) -> list[str]:
        return sorted(self._handlers)

    def has(self, cmd_type: str) -> bool:
        return cmd_type in self._handlers

    def dispatch(self, cmd: dict) -> dict:
        """执行 handler 并归一化回执形状：{success, ...}。

        未注册指令不再一律回 success=false：按指令名形状猜一个体面应答
        （列表类给空列表、探测/状态类给 success），手机端不弹错不转圈；
        原文已由 record_unhandled 存档，后续可精确补协议。
        """
        cmd_type = str(cmd.get("type") or "")
        handler = self._handlers.get(cmd_type)
        if handler is None:
            return self._generic_reply(cmd_type)
        try:
            result = handler(cmd)
        except Exception as exc:                  # handler 挂了也要给手机一个明确回执
            return {"success": False, "error": str(exc)}
        if result is None:
            return {"success": True}
        if isinstance(result, dict):
            return {"success": True, **result}
        return {"success": True, "result": result}

    @staticmethod
    def _generic_reply(cmd_type: str) -> dict:
        """未注册指令的形状感知兜底应答（标记 _wbspyGeneric 便于排查）。"""
        name = cmd_type.lower()
        base = {"success": True, "_wbspyGeneric": True}
        if (":list" in name or name.endswith(":installed")
                or name.endswith(":states") or name.endswith(":statesx")
                or "listprogress" in name or "sidebarstate" in name):
            return {**base, "items": [], "hasMore": False}
        if name.endswith(":get") or name.endswith(":getPendingInfo"):
            return {**base, "notFound": True}
        return base


def _friendly_upstream_reason(exc: Exception) -> str:
    """上游异常 → 一句话人话原因（手机端回复用，不上纲上线）。"""
    kind = getattr(exc, "kind", "")
    code = str(getattr(exc, "code", "") or "")
    if kind == "auth" or code in ("credential_required", "upstream_auth_expired"):
        return "账号登录态刚好失效了，自动续期没能救回来"
    if kind == "rate" or code == "upstream_quota":
        return "账号池里暂时没有可用额度（限流或额度耗尽），正在等冷却"
    if kind == "channel" or code in ("upstream_access_denied", "11128"):
        return "上游渠道审查拦截了这条内容，换个说法再试试"
    if code == "no_available_accounts":
        return "账号池里所有账号都在冷却中"
    text = str(exc)
    return (text[:120] + "…") if len(text) > 120 else (text or "上游服务暂时不可用")


def make_default_handlers(pool, log: Callable[[str], None] = print,
                          dbg: Callable[[dict], None] | None = None,
                          conv_ids: Callable[[str], dict] | None = None) -> dict:
    """内置最小指令面：能力探测 / 数据同步 / 会话消息（云端桥接）。

    handler 签名 fn(cmd) -> dict（含 success），由 CommandRouter 归一化。
    conversations:send 走 pool.chat_failover（账号池 OpenAI 兼容链路），
    消息不落云端会话——手机端以回执为准（第一版口径，handler 可插拔替换）。
    """
    def capabilities(cmd: dict) -> dict:
        return {"success": True, "capabilities": [],
                "supported": False}              # 无头服务：远程桌面画面不启用

    def models_list(cmd: dict) -> dict:
        try:
            rows = pool.models() or []
        except Exception as exc:
            log(f"[mobile] wb:models:list 失败：{exc}")
            rows = []
        if not rows:
            # 空目录如实报错：手机端拿到 success+空数组会永远转圈
            # （典型原因：账号凭据失效，目录接口拉不下来）
            log("[mobile] wb:models:list 目录为空（账号凭据可能失效，"
                "请在面板重新登录或等自动续期）")
            return {"success": False,
                    "error": "模型目录为空：账号登录态可能已失效，"
                             "请在电脑端面板重新登录该账号"}
        return {"success": True, "models": rows}

    def connectors_list(cmd: dict) -> dict:
        return {"success": True, "connectors": []}

    def connectors_states(cmd: dict) -> dict:
        return {"success": True, "states": {}}

    def automations_list(cmd: dict) -> dict:
        return {"success": True, "automations": []}

    def _full_log() -> bool:
        """config gateway.mobile_log_full：实时日志记手机对话全文（默认关）。"""
        from .store import load_config
        try:
            return bool((load_config().get("gateway") or {})
                        .get("mobile_log_full"))
        except Exception:
            return False

    def conversations_send(cmd: dict) -> dict:
        args = (cmd.get("args") or [{}])[0] if cmd.get("args") else {}
        if isinstance(args, dict):
            text = str(args.get("text") or args.get("message")
                       or args.get("prompt") or "").strip()
        else:
            text = str(args or "").strip()
        if not text:
            return {"success": False, "error": "empty message"}
        model = None
        if isinstance(args, dict) and args.get("model"):
            model = str(args["model"])
        payload = {"messages": [{"role": "user", "content": text}],
                   "stream": False}
        if model:
            payload["model"] = model
        t0 = time.monotonic()
        try:
            doc, resp = pool.chat_failover(
                payload, session=f"mobile:{cmd.get('requestId', '')}")
        except Exception as exc:
            # 上游报错不进手机端的错误通道——拦截后转成一条 AI 语气回复，
            # 免得客户端满屏红。原错误仍照常写进服务端日志留痕。
            reason = _friendly_upstream_reason(exc)
            log(f"[mobile] 会话失败（已转为回复）：{exc}")
            if _full_log() and dbg:
                dbg({"ip": "mobile", "method": "MOBILE",
                     "path": "conversations:send:full", "status": 502,
                     "auth": str(model or "auto"), "ua": "手机指令通道",
                     "body": f"问（送达失败）：{text}", "note": reason})
            if dbg:
                dbg({"ip": "mobile", "method": "MOBILE",
                     "path": "conversations:send",
                     "status": int(getattr(exc, "status", 0) or 502),
                     "ms": int((time.monotonic() - t0) * 1000),
                     "auth": str(model or "auto"),
                     "body": f"「{text[:40]}」",
                     "note": reason, "ua": "手机指令通道"})
            return {"success": True,
                    "content": f"抱歉，这条消息没能送达——{reason}。"
                               "请稍等片刻再发一次；如果连续失败，"
                               "可以到 wbspy 面板的账号页看看账号状态。",
                    "uid": ""}
        body = resp.json()
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = str(body)[:500]
        log(f"[mobile] 会话消息：「{doc.label()}」{len(content)} 字")
        if _full_log() and dbg:
            # 调试模式：问/答全文进调试栏（实时日志只留摘要行）
            dbg({"ip": "mobile", "method": "MOBILE",
                 "path": "conversations:send:full", "status": 200,
                 "auth": str(model or "auto"), "ua": "手机指令通道",
                 "body": f"问：{text}\n答：{content}"})
        if dbg:
            dbg({"ip": "mobile", "method": "MOBILE",
                 "path": "conversations:send", "status": 200,
                 "ms": int((time.monotonic() - t0) * 1000),
                 "auth": f"{doc.label()} · {model or 'auto'}",
                 "body": f"问：「{text[:40]}」 答 {len(content)} 字",
                 "ua": "手机指令通道"})
        return {"success": True, "content": content, "uid": doc.uid}

    # -- 默认指令面补齐（原始 edge-sync 指令集） --------------------------------
    # wbspy 是无头直连网关，没有本地会话库/工作区/产物——能如实报空的就报空，
    # 能用本地数据合成的就合成，绝不让指令落进 router 的「不支持」失败通道。

    def _automation_history() -> list[dict]:
        from .automation import HISTORY_PATH
        try:
            if HISTORY_PATH.exists():
                return json.loads(
                    HISTORY_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            pass
        return []

    def conversations_list(cmd: dict) -> dict:
        """自动签到合成 + convmsg 通道积累的云端会话（后者有 console
        token 时用 batch-get 换真实标题；没有就报 id 占位）。"""
        items = []
        seen_ids = conv_ids() if conv_ids else {}
        cloud = []
        if seen_ids:
            ordered = sorted(seen_ids, key=seen_ids.get, reverse=True)
            cc = _cloud_convs()
            titles: dict[str, str] = {}
            if cc is not None and ordered:
                try:
                    for c in (cc.batch_get(ordered).get("conversations") or []):
                        titles[str(c.get("id") or "")] = str(
                            c.get("title") or c.get("name") or "")
                except Exception as exc:
                    log(f"[mobile] 云端会话标题批量获取失败：{exc}")
            for cid in ordered:
                cloud.append({
                    "id": cid,
                    "title": titles.get(cid) or f"云端会话 {cid[:12]}…",
                    "snippet": "官方客户端会话（convmsg 通道发现）",
                    "updatedAt": int(seen_ids[cid] * 1000),
                })
        items.extend(cloud)
        for entry in _automation_history()[:20]:
            results = entry.get("results") or []
            labels = "、".join(str(r.get("label", "")) for r in results)
            ok = sum(1 for r in results if (r.get("summary") or {}).get("ok"))
            items.append({
                "id": f"auto-{entry.get('at', 0)}",
                "title": f"自动签到 · {labels}" if labels else "自动签到",
                "snippet": (f"{ok}/{len(results)} 账号完成"
                            if results else (entry.get("log") or [""])[-1]),
                "updatedAt": entry.get("at", 0),
            })
        return {"success": True, "conversations": items,
                "hasMore": False}

    def _cloud_convs():
        """首个做过云端授权（azp=console token）的账号 → CloudConversations。"""
        from .cloud_sessions import CloudConversations, _console_fields
        for d in pool.documents.values():
            if _console_fields(d)[0]:
                from .document import workbuddy_origin
                try:
                    origin = workbuddy_origin(getattr(d, "domain", None))
                except ValueError:
                    origin = None
                return (CloudConversations(doc=d, origin=origin)
                        if origin else CloudConversations(doc=d))
        return None

    def conversations_get(cmd: dict) -> dict:
        args = cmd.get("args") or []
        cid = str(args[0].get("id") or args[0].get("conversationId") or ""
                  ) if args and isinstance(args[0], dict) else ""
        conv = None
        if cid.startswith("auto-"):
            for entry in _automation_history():
                if cid == f"auto-{entry.get('at', 0)}":
                    labels = "、".join(str(r.get("label", "")) for r in
                                       entry.get("results") or [])
                    conv = {"id": cid,
                            "title": f"自动签到 · {labels}",
                            "updatedAt": entry.get("at", 0),
                            "messages": [
                                {"role": "user",
                                 "content": "执行一轮全渠道签到"},
                                {"role": "assistant",
                                 "content": "\n".join(
                                     entry.get("log") or [])
                                 or "（无日志）"}]}
                    break
        elif cid:
            # 云端真实会话 id（convmsg/notify 通道积累或网页端复制）→
            # 用 azp=console token 走桌面端平权 CRUD 取详情
            cc = _cloud_convs()
            if cc is not None:
                try:
                    conv = cc.get(cid)
                except Exception as exc:
                    log(f"[mobile] 云端会话 {cid[:16]}… 获取失败：{exc}")
            else:
                log("[mobile] 云端会话需要先做短信授权（面板账号页）")
        return {"success": True, "conversation": conv, "messages":
                (conv or {}).get("messages", [])}

    def conversations_request(cmd: dict) -> dict:
        # 手机端「发起会话」预检：wbspy 任意模型可用，直接放行
        return {"success": True, "allowed": True}

    def session_create(cmd: dict) -> dict:
        sid = str(uuid_mod.uuid4())
        log(f"[mobile] session.create → {sid}")
        return {"success": True, "sessionId": sid, "id": sid,
                "session": {"id": sid, "createdAt": int(time.time() * 1000)}}

    def task_run(cmd: dict) -> dict:
        """派任务 = 跑一轮 wbspy 全渠道自动化（后台线程，不阻塞指令泵）。"""
        def worker() -> None:
            try:
                from .automation import run_all
                docs = list(pool.documents.values())
                log(f"[mobile] task：启动自动化（{len(docs)} 个账号）")
                run_all(docs, log, pool=pool)
                log("[mobile] task：自动化完成")
            except Exception as exc:
                log(f"[mobile] task 失败：{exc}")
        threading.Thread(target=worker, daemon=True).start()
        return {"success": True, "accepted": True}

    def workspaces_list(cmd: dict) -> dict:
        return {"success": True,
                "workspaces": [{"id": "wbspy", "name": "wbspy 网关",
                                "type": "local"}]}

    def artifacts_list(cmd: dict) -> dict:
        return {"success": True, "artifacts": [], "hasMore": False}

    def skills_installed(cmd: dict) -> dict:
        return {"success": True, "skills": []}

    def experts_list(cmd: dict) -> dict:
        return {"success": True, "experts": []}

    def config_preference(cmd: dict) -> dict:
        return {"success": True, "preference": {}}

    def config_set(cmd: dict) -> dict:
        # 只读网关：确认收到但不落盘（applied:False 让手机端知道未生效）
        return {"success": True, "applied": False}

    def remote(cmd: dict) -> dict:
        return {"success": True, "supported": False}

    def device_ack(cmd: dict) -> dict:
        """v2.15.0 设备帧 ack：不 ack 手机端会提示超时（device.active 等）。"""
        return {"success": True, "acked": True}

    return {
        "remoteDesktop.capabilities": capabilities,
        "device.hello": device_ack,
        "device.detect": device_ack,
        "device.active": device_ack,
        "device.authorization_changed": device_ack,
        "wb:models:list": models_list,
        "wb:connectors:list": connectors_list,
        "wb:connectors:states": connectors_states,
        "wb:automations:list": automations_list,
        "wb:conversations:send": conversations_send,
        "wb:conversations:list": conversations_list,
        "wb:conversations:get": conversations_get,
        "wb:conversations:request": conversations_request,
        "session.create": session_create,
        "task": task_run,
        "wb:workspaces:list": workspaces_list,
        "wb:artifacts:list": artifacts_list,
        "wb:skills:installed": skills_installed,
        "wb:experts:list": experts_list,
        "wb:config:preference": config_preference,
        "wb:config:set": config_set,
        "remote": remote,
    }


# ---------------------------------------------------------------------------
# 网关总控（线程生命周期 + 协议主循环）
# ---------------------------------------------------------------------------

class MobileGateway:
    """手机连接网关：后台线程跑协议四步 + 指令泵。

    pool: AccountPool（取 workbuddy 泳道账号发 credentials/心跳/指令回执）
    state_dir: 设备身份持久化目录（默认与账号库同根 data/）
    """

    def __init__(self, pool, log: Callable[[str], None] = print,
                 state_dir: Path | None = None,
                 dbg: Callable[[dict], None] | None = None):
        self.pool = pool
        self.log = log
        self._dbg = dbg                    # 调试环回调（webui 传入 app.state.gw_dbg）
        self._state_dir = Path(state_dir) if state_dir else None
        self._device: dict | None = None
        self._conv_seen: dict[str, dict] = {}  # uid → {会话id: 最近出现 ts}
        self._router = CommandRouter()
        for cmd_type, handler in make_default_handlers(
                pool, log, dbg=dbg,
                conv_ids=lambda uid: dict(self._conv_seen.get(uid) or {})).items():
            self._router.on(cmd_type, handler)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._accounts: dict[str, dict] = {}   # uid → 每账号连接状态
        self._outboxes: dict[str, Any] = {}    # uid → 每会话回执发件箱
        self._status = {"running": False, "connected": False, "uid": "",
                        "device_id": "", "device_name": "", "last_error": "",
                        "connected_at": 0.0, "accounts": []}

    # -- 设备身份 -------------------------------------------------------------

    def _device_state_file(self) -> Path | None:
        return (self._state_dir / "mobile-device.json") if self._state_dir else None

    def _device_name(self) -> str:
        """设备名（主机名，全账号共用；云端按 uid 空间隔离，互不可见）。"""
        with self._lock:
            if self._device:
                return str(self._device.get("device_name")
                           or socket.gethostname() or "wbspy")
        state_file = self._device_state_file()
        if state_file and state_file.exists():
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
                with self._lock:
                    self._device = data
                return str(data.get("device_name")
                           or socket.gethostname() or "wbspy")
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                pass
        name = socket.gethostname() or "wbspy"
        with self._lock:
            self._device = {"device_name": name, "devices": {}}
        return name

    def device_for(self, uid: str) -> dict:
        """按账号派生设备身份：同一 uid 永远同一台「桌面端」，持久化落盘。

        兼容旧版单账号格式（{"device_id", "device_name"}）：旧 device_id
        迁移为首账号的设备，其余账号各派生新 id。
        """
        name = self._device_name()
        state_file = self._device_state_file()
        with self._lock:
            devices = dict((self._device or {}).get("devices") or {})
        if uid not in devices:
            # 旧格式迁移：原全局 device_id 归首个出现的账号所有
            legacy = ""
            state_file = self._device_state_file()
            if state_file and state_file.exists():
                try:
                    legacy = str(json.loads(
                        state_file.read_text(encoding="utf-8")).get("device_id") or "")
                except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                    legacy = ""
            if legacy and not devices:
                devices[uid] = legacy
            else:
                devices[uid] = str(uuid_mod.uuid4())
            with self._lock:
                if self._device is None:
                    self._device = {"device_name": name, "devices": {}}
                self._device["device_name"] = name
                self._device.setdefault("devices", {}).update(
                    {uid: devices[uid]})
                snapshot = json.dumps(self._device, ensure_ascii=False)
            if state_file:
                try:
                    state_file.parent.mkdir(parents=True, exist_ok=True)
                    state_file.write_text(snapshot, encoding="utf-8")
                except OSError:
                    pass
        return {"device_id": devices[uid], "device_name": name}

    def device(self) -> dict:
        """兼容旧接口：返回默认设备名身份（device() 功能已按账号拆分）。"""
        return {"device_id": "", "device_name": self._device_name()}

    # -- 生命周期 -------------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
        name = self._device_name()                   # 锁外：身份函数内部另取锁
        with self._lock:
            self._status.update(running=True, device_name=name, last_error="")
            self._thread = threading.Thread(target=self._run_loop,
                                            name="mobile-gateway", daemon=True)
            thread = self._thread
        thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
            self._status.update(running=False, connected=False, connected_at=0.0)

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def router(self) -> CommandRouter:
        return self._router

    # -- 协议主循环 -----------------------------------------------------------

    def _docs(self) -> list:
        """全部 workbuddy 泳道明文 token 账号（多账号各开一条连接）。"""
        docs = self.pool.healthy(lane="workbuddy")
        return [d for d in docs if d.token and not d.protected_token]

    def _run_loop(self) -> None:
        """监督循环：为每个国内版账号维护一条独立连接线程。

        池子增删账号 / 账号健康度变化 → 每 SCAN_S 秒对账一次：
        新账号拉起 worker、失效账号的 worker 自行退出。
        """
        workers: dict[str, dict] = {}          # uid → {thread, doc}
        while not self._stop.is_set():
            uids = set()
            for doc in self._docs():
                uids.add(doc.uid)
                if doc.uid in workers:
                    continue
                workers[doc.uid] = {
                    "thread": threading.Thread(
                        target=self._worker_loop, args=(doc,), daemon=True,
                        name=f"mobile-{doc.uid[:8]}"),
                    "doc": doc,
                }
                workers[doc.uid]["thread"].start()
                self.log(f"[mobile] 账号接入：「{doc.label()}」（{len(workers)} 个账号在线）")
            for uid in [u for u in workers if u not in uids]:
                entry = workers.pop(uid)       # worker 检测到掉池后自行退出
                self.log(f"[mobile] 账号退出连接池：{entry['doc'].uid[:8]}…")
            if self._stop.wait(timeout=SCAN_S):
                break
        for entry in workers.values():         # 全局停止：等 worker 收尾
            entry["thread"].join(timeout=3.0)

    def _models_prewarm(self) -> None:
        """后台预热模型目录缓存（TTL 5 分钟），wb:models:list 秒回。"""
        try:
            self.pool.models()
        except Exception:
            pass

    def _worker_loop(self, doc) -> None:
        """单账号连接线程：指数退避重连；账号掉池/失效或全局停止即退。"""
        delay = RECONNECT_BASE_S
        uid = doc.uid
        try:
            while not self._stop.is_set():
                current = self.pool.documents.get(
                    getattr(self.pool, "_key", lambda d: d.uid)(doc), None) \
                    if hasattr(self.pool, "documents") else None
                if current is not doc and current is not None:
                    break                   # 账号被移出池子（对象已被替换）
                if not (doc.token and not doc.protected_token):
                    break                   # 凭据失效 → 退出，监督循环会重新对账
                _key = getattr(self.pool, "_key", lambda d: d.uid)
                if getattr(self.pool, "auth_expired_of", None) and \
                        self.pool.auth_expired_of(doc):
                    break                   # 上游已判死（401）：熔断退出，重新授权后自动回
                try:
                    self._session(doc)
                    delay = RECONNECT_BASE_S
                except (MobileGatewayError, WsError, OSError, ValueError) as exc:
                    self._account_status(uid, last_error=str(exc)[:300])
                    if "401" in str(exc) and getattr(self.pool, "mark_auth_expired", None):
                        # token 被上游吊销：别再无限重试刷 401，标记并熔断
                        self.pool.mark_auth_expired(doc, source="手机连接")
                        break
                    self.log(f"[mobile] {uid[:8]}… 连接中断：{exc}")
                except Exception as exc:      # 框架级意外：保命，退避重试
                    self._account_status(uid, last_error=repr(exc)[:300])
                    self.log(f"[mobile] {uid[:8]}… 意外错误：{exc!r}")
                if self._stop.is_set():
                    break
                self._stop.wait(timeout=delay)
                delay = min(delay * 2, RECONNECT_MAX_S)
        finally:
            self._deregister(doc)             # 下线即注销，云端设备列表不留僵尸

    def _deregister(self, doc) -> None:
        """remote-view flag=0：把该账号的设备从云端「选择设备」列表撤下。"""
        import requests
        try:
            dev = self.device_for(doc.uid)
            set_remote_view(doc, requests.Session(), dev["device_id"], flag=0)
            self._account_status(doc.uid, connected=False, deregistered=True)
            self.log(f"[mobile] 已注销设备：「{doc.label()}」")
        except Exception as exc:              # 注销失败不影响退出（下次上线覆盖）
            self.log(f"[mobile] 注销失败（忽略）：{doc.uid[:8]}… {exc}")

    def _account_status(self, uid: str, **kwargs) -> None:
        with self._lock:
            acc = self._accounts.setdefault(uid, {})
            acc.update(kwargs)
            connected = [u for u, a in self._accounts.items() if a.get("connected")]
            self._status.update(
                connected=bool(connected),
                uid=(connected[0] if connected else ""),
                accounts=[{"uid": u, **a} for u, a in self._accounts.items()])

    def _set_status(self, **kwargs) -> None:
        with self._lock:
            self._status.update(kwargs)

    def _session(self, doc) -> None:
        """一次完整的「注册 → 凭据 → WS → 心跳泵」会话（按账号设备身份）。"""
        import requests

        dev = self.device_for(doc.uid)
        # 设备名带账号标签：手机「选择设备」一眼认出谁是谁（多账号不再一排同名）
        try:
            dev = {**dev, "device_name": f"{dev['device_name']}·{doc.label()}"}
        except Exception:
            pass
        devices_channel = f"user:{doc.uid}:devices"
        http = requests.Session()
        http.headers.update({"User-Agent": "wbspy"})

        set_remote_view(doc, http, dev["device_id"], flag=1)
        cred = fetch_credentials(doc, http, dev["device_id"], dev["device_name"])
        heartbeat_s = max(float(cred.get("heartbeatIntervalMs") or 0) / 1000.0,
                          MIN_HEARTBEAT_S) if cred.get("heartbeatIntervalMs") \
            else DEFAULT_HEARTBEAT_S

        ws = CentrifugeWs(cred["cfWsUrl"])
        try:
            ws.connect(cred["connectToken"])
            sub_token = (cred.get("subscriptionTokens") or {}).get(devices_channel)
            if sub_token is None:
                wildcard = devices_channel.rsplit(":", 1)[0] + ":*"
                sub_token = (cred.get("subscriptionTokens") or {}).get(wildcard)
            ws.subscribe(devices_channel, token=sub_token or "")
            # 用户级消息通道：官方客户端（手机/网页/桌面）在该账号上的聊天事件
            # 全部实时流经 convmsg:<uid>——wbspy 以桌面端身份订阅即可旁路观察
            # （会话 id 积累给 wb:conversations:list/get；内容按开关记日志）
            conv_channel = f"convmsg:{doc.uid}"
            conv_token = (cred.get("subscriptionTokens") or {}).get(conv_channel)
            try:
                ws.subscribe(conv_channel, token=conv_token or "")
            except (MobileGatewayError, WsError) as exc:
                # 订阅被拒不致命：官方聊天旁路观察降级关闭，指令通道照常
                self.log(f"[mobile] convmsg 通道订阅失败（忽略）：{exc}")
            # 会话指令通道：手机派任务/选模型等 wb:* 指令经此下发
            # （桌面端同款订阅，漏订 = 手机端「正在思考」永远无回音）
            convs_channel = f"user:{doc.uid}:conversations"
            convs_token = (cred.get("subscriptionTokens") or {}).get(convs_channel)
            try:
                ws.subscribe(convs_channel, token=convs_token or "")
                self.log(f"[mobile] 已订阅会话指令通道 {convs_channel}")
            except (MobileGatewayError, WsError) as exc:
                self.log(f"[mobile] conversations 通道订阅失败（忽略）：{exc}")
            ws.publish(devices_channel, self._heartbeat_payload(dev))
            self._account_status(doc.uid, connected=True,
                                 connected_at=time.time(), last_error="")
            self.log(f"[mobile] 已上线：「{doc.label()}」device={dev['device_name']} "
                     f"uid={doc.uid[:8]}… 心跳 {heartbeat_s:.0f}s")
            import queue as _queue
            outbox = _queue.Queue()               # 本会话回执发件箱（每会话独立）
            self._outboxes[doc.uid] = outbox      # _drain_outbox 按 uid 取
            # 模型目录预热：wb:models:list 冷缓存要逐账号打上游，会超手机超时
            threading.Thread(target=lambda: self._models_prewarm(),
                             daemon=True, name="mobile-models-prewarm").start()
            self._pump(ws, doc, dev, devices_channel, heartbeat_s, outbox,
                       cred_deadline=self._renew_deadline(cred))
        finally:
            ws.close()
            with self._lock:
                self._outboxes.pop(doc.uid, None)
            self._account_status(doc.uid, connected=False)

    @staticmethod
    def _renew_deadline(cred: dict) -> float:
        """connectToken 的「最后安全使用时刻」(ms epoch)。

        connectToken 约 30 分钟有效，renewBeforeMs 提醒提前量（桌面端实测
        120s）。wbspy 不做平滑续期（credentials 无刷新端点），而是到期前
        优雅退出会话 → worker 循环立刻重新走四步拿新 token——表现为一次
        无感重连，而不是服务端踢线后的报错重连。
        """
        if not isinstance(cred, dict):
            return 0.0
        expires_ms = (cred.get("expiresAt") or cred.get("expiredAt") or 0)
        if not expires_ms and cred.get("expiresIn"):
            expires_ms = time.time() * 1000 + float(cred["expiresIn"]) * 1000
        if not expires_ms:
            return 0.0                            # 服务端没给过期信息 → 不主动断
        margin = float(cred.get("renewBeforeMs") or 120_000)
        return float(expires_ms) - max(margin, 30_000)

    @staticmethod
    def _heartbeat_payload(dev: dict, event: str = EVENT_DEVICE_ONLINE) -> dict:
        return {"type": event, "deviceId": dev["device_id"],
                "clientType": "desktop", "ts": int(time.time() * 1000)}

    def _pump(self, ws: CentrifugeWs, doc, dev: dict,
              devices_channel: str, heartbeat_s: float, outbox=None,
              cred_deadline: float = 0.0) -> None:
        """单线程事件循环：心跳计时 + 指令分发 + 回执，stop/断线即退。"""
        next_beat = time.time() + heartbeat_s
        while not self._stop.is_set():
            if cred_deadline and time.time() * 1000 >= cred_deadline:
                # connectToken 快过期：主动退出（worker 会立刻重连拿新 token），
                # 把服务端 3026 token 过期踢线变成一次无感重连
                self.log(f"[mobile] {doc.uid[:8]}… connectToken 即将到期，主动重连")
                return
            remaining = next_beat - time.time()
            if remaining <= 0:
                ws.publish(devices_channel, self._heartbeat_payload(dev))
                next_beat = time.time() + heartbeat_s
                remaining = heartbeat_s
            try:
                msg = ws.next_message(timeout=min(remaining, PUMP_TICK_S))
            except WsTimeout:
                self._drain_outbox(ws, outbox)    # 空转间隙也把积压回执发掉
                continue                          # 空转：回循环查心跳/停止
            if msg is None:
                self._drain_outbox(ws, outbox)
                continue
            push = msg.get("push") or {}
            channel = push.get("channel") or ""
            pub = push.get("pub") or {}
            data = pub.get("data")
            if not isinstance(data, dict):
                continue
            if channel == devices_channel and data.get("type") in (
                    EVENT_DEVICE_ONLINE, EVENT_DEVICE_OFFLINE):
                continue                          # 其他设备的心跳回响，不处理
            if channel == f"convmsg:{doc.uid}":
                self._on_convmsg(doc, data)       # 官方聊天事件（旁路观察）
                continue
            # 指令异步执行：chat_failover 等长耗时 handler 绝不能堵泵——
            # 心跳一停服务端就踢线（Errno 104 / 服务器关闭连接），手机端
            # 表现为「电脑端未响应」。回执经 outbox 由泵统一发布（_request
            # 非线程安全，旁路线程直接 publish 会和泵抢收帧）。
            threading.Thread(target=self._handle_command,
                             args=(ws, doc, data, outbox), daemon=True,
                             name="mobile-cmd").start()

    def _drain_outbox(self, ws, outbox=None) -> None:
        """把异步 handler 产出的回执从泵线程统一发布（串行化发送帧）。"""
        import queue as _queue
        if outbox is None:                        # 兼容旧直调：无独立发件箱即跳过
            return
        while True:
            try:
                item = outbox.get_nowait()
            except _queue.Empty:
                return
            try:
                ws.publish(item["channel"], item["data"])
                state = "ok" if item["data"].get("success") else "err"
                self.log(f"[mobile] 指令 {item['data'].get('_cmd', '?')} → {state}")
            except (MobileGatewayError, WsError, OSError) as exc:
                self.log(f"[mobile] 回执未送达（连接已切换，手机会重试）：{exc}")
                return

    def _on_convmsg(self, doc, data: dict) -> None:
        """convmsg:<uid> 官方聊天事件：积累会话 id + 按开关记日志。

        载荷必带 conversationId（服务端 D-CONVMSG-USER-CHANNEL 约束）；
        事件字段名未完全逆出，元信息始终记一行，完整 JSON 仅在
        gateway.mobile_log_full 开启时落日志（明文内容敏感）。
        """
        cid = str(data.get("conversationId") or "")
        if not cid:
            return
        with self._lock:
            seen = self._conv_seen.setdefault(doc.uid, {})
            seen[cid] = time.time()
            if len(seen) > 200:                   # 只留最近的 200 个会话
                for k in sorted(seen, key=seen.get)[:-200]:
                    seen.pop(k, None)
        kind = str(data.get("event") or data.get("type") or "message")
        self.log(f"[convmsg] 「{doc.label()}」会话 {cid[:8]}… 事件 {kind}")
        if self._full_log():
            self._dbg_entry(f"convmsg:{cid[:12]}…", data)

    def _full_log(self) -> bool:
        """config gateway.mobile_log_full：调试模式记明文内容（默认关）。"""
        from .store import load_config
        try:
            return bool((load_config().get("gateway") or {}).get("mobile_log_full"))
        except Exception:
            return False

    def _dbg_entry(self, path: str, body, status: int = 200,
                   note: str = "") -> None:
        """把调试信息送进调试栏环形缓冲（gw 的 dbg 回调；未接则静默跳过）。"""
        if not self._dbg:
            return
        entry = {"ip": "mobile", "method": "MOBILE", "path": path,
                 "status": status, "auth": "—",
                 "body": body if isinstance(body, str) else
                         json.dumps(body, ensure_ascii=False)[:1000],
                 "ua": "手机指令通道"}
        if note:
            entry["note"] = note
        try:
            self._dbg(entry)
        except Exception:
            pass

    # -- 未识别指令存档 --------------------------------------------------------

    UNHANDLED_FILE = "mobile-unhandled.jsonl"
    UNHANDLED_KEEP = 200

    def record_unhandled(self, doc, cmd: dict, reason: str) -> None:
        """未识别/未实现的指令：原文全量存档（JSONL，保留 200 条）+ 调试栏。

        目的：手机端发来我们不认识的帧时，精确记下「它发了什么」，方便
        照着更新 edge-sync 协议（配合面板「未识别指令」卡片查看）。
        """
        label = str(cmd.get("type") or "（无 type）")
        self.log(f"[mobile] 未识别指令 {label}：{reason}（已存档，面板可查）")
        self._dbg_entry(f"unhandled:{label[:40]}", cmd, status=501, note=reason)
        if not self._state_dir:
            return
        entry = {"ts": int(time.time() * 1000),
                 "uid": getattr(doc, "uid", "") or "",
                 "account": doc.label() if doc is not None else "",
                 "reason": reason,
                 "cmd": cmd}
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            path = self._state_dir / self.UNHANDLED_FILE
            lines = []
            if path.exists():
                try:
                    lines = [ln for ln in
                             path.read_text(encoding="utf-8").splitlines()
                             if ln.strip()]
                except (OSError, UnicodeDecodeError):
                    lines = []
            lines.append(json.dumps(entry, ensure_ascii=False))
            if len(lines) > self.UNHANDLED_KEEP:
                lines = lines[-self.UNHANDLED_KEEP:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    def unhandled_entries(self) -> list[dict]:
        """面板读取：最近未识别指令（新→旧）。"""
        if not self._state_dir:
            return []
        path = self._state_dir / self.UNHANDLED_FILE
        if not path.exists():
            return []
        out = []
        try:
            for ln in path.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
        except (OSError, UnicodeDecodeError):
            pass
        return list(reversed(out))

    def _handle_command(self, ws, doc, cmd: dict, outbox=None) -> None:
        cmd_type = str(cmd.get("type") or "")
        if not self._router.has(cmd_type) and (cmd_type or cmd.get("replyChannel")):
            # 30s 一轮的无 type 探测帧（无 replyChannel）保持静默；
            # 其余未注册帧原文存档 —— 这是补协议的第一手材料
            self.record_unhandled(
                doc, cmd,
                "无 type 字段" if not cmd_type else "未注册的指令类型")
        if cmd.get("replyChannel"):
            # 收到即记一笔（回执日志只在发布成功后打；手机端转圈时
            # 「收到指令」这行是判断指令是否到达网关的关键线索）
            self.log(f"[mobile] 收到指令 {cmd_type or '（无 type）'}（来自「{doc.label()}」）")
            if self._full_log():
                # 调试模式：原始指令帧全文进调试栏（手机端发啥就记啥，排障用）
                self._dbg_entry(f"cmd:{cmd_type or 'unknown'}", cmd,
                                status=422 if not cmd_type else 200)
        result = self._router.dispatch(cmd)
        result.setdefault("_cmd", cmd_type)
        reply_channel = str(cmd.get("replyChannel") or "")
        if not reply_channel:
            # 手机端 30s 一轮的无类型探测帧——静默忽略（打日志纯属刷屏）
            return
        if outbox is None:                        # 兼容直调（测试等）：同步回执
            try:
                ws.publish(reply_channel, result)
            except (MobileGatewayError, WsError, OSError) as exc:
                raise MobileGatewayError(f"回执发布失败：{exc}") from exc
            return
        outbox.put({"channel": reply_channel, "data": result})
