"""浏览器扩展中继（browser relay）。

不开调试端口（不发 --remote-debugging-port、不监听 9222）：浏览器扩展用
WebSocket **主动**连上网关，网关把指令转发给扩展，扩展执行后把结果回传。
受管机器因此不需要开放任何入站端口。

一个进程可同时挂多个扩展连接（多台机器 / 多个浏览器 profile），按
``clientId``（扩展自报）定向寻址；不指定则广播给所有在线连接，取最先
成功的回包。

协议
----
扩展 → 网关，连接建立后第一帧（握手）::

    {"type": "hello", "clientId": "edge-pc-a", "info": {"ua": "Edge/131"}}

网关 → 扩展::

    {"type": "welcome", "clientId": "edge-pc-a", "serverTime": ...}
    {"id": "ab12cd34", "action": "screenshot", "params": {}, "seq": 7}
    {"type": "pong", "t": ...}          # 回扩展的 {"type":"ping"} 保活
    {"type": "error", "error": "..."}   # 握手不合法 / 握手超时

扩展 → 网关，指令回包::

    {"id": "ab12cd34", "ok": true,  "result": {...}}
    {"id": "ab12cd34", "ok": false, "error": "元素不存在"}

网关只做转发：``action`` 与 ``params`` 原样抛给扩展，具体语义由扩展实现
（动作清单见 ``ACTIONS``，也会从 ``/v1/browser/status`` 自我描述）。

线程模型
--------
所有连接状态（注册表 / pending future）只在后台循环线程里变更，因此注册
表本身不需要锁；对外接口（``execute`` / ``clients`` / ``kick`` …）都是
阻塞式的，可由任意线程（FastAPI 线程池、脚本）直接调用，内部用
``asyncio.run_coroutine_threadsafe`` 投递。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from typing import Any, Callable

__all__ = [
    "BrowserRelay", "RelayClient", "RelayError", "RelayTimeout",
    "ACTIONS", "DEFAULT_TIMEOUT", "DEFAULT_TIMEOUTS", "describe_actions",
    "resolve_timeout",
]

# 指令默认超时（秒）：截图 / 执行 JS / 抓登录态都可能慢，单独放宽
DEFAULT_TIMEOUT = 30.0
DEFAULT_TIMEOUTS: dict[str, float] = {
    "screenshot": 60.0,
    "eval_js": 60.0,
    "capture_auth": 90.0,
    "navigate": 45.0,
    "read_dom": 30.0,
    "click": 20.0,
    "type": 20.0,
    "scroll": 20.0,
    "tabs.list": 15.0,
    "tabs.new": 20.0,
    "tabs.close": 20.0,
    "tabs.activate": 20.0,
    "ping": 10.0,
}
MAX_TIMEOUT = 600.0          # 调用方显式给超时的上限，防呆

# 动作目录：文档 / 自我描述用。网关不解释参数，只做原样转发。
ACTIONS: dict[str, dict[str, Any]] = {
    "screenshot": {
        "desc": "截图当前页",
        "params": {"format": "'png'（默认）| 'jpeg'", "quality": "jpeg 质量 0-100"},
        "result": "{format, data(base64 或 dataURL), width?, height?}",
    },
    "read_dom": {
        "desc": "读页面内容",
        "params": {"selector": "CSS 选择器，缺省 body",
                   "textOnly": "只要 innerText，默认 true",
                   "maxChars": "截断上限，默认 20000"},
        "result": "{url, title, text | html, truncated}",
    },
    "click": {
        "desc": "点击元素（选择器与坐标二选一）",
        "params": {"selector": "CSS 选择器", "x": "视口 x 坐标",
                   "y": "视口 y 坐标"},
        "result": "{clicked: true, selector | point}",
    },
    "type": {
        "desc": "输入文本",
        "params": {"selector": "CSS 选择器（缺省聚焦元素）", "text": "要输入的内容",
                   "clear": "先清空，默认 false", "submit": "输入后回车，默认 false"},
        "result": "{typed: 字符数}",
    },
    "scroll": {
        "desc": "滚动页面",
        "params": {"x": "滚动容器选择器，缺省窗口", "deltaY": "纵向像素，默认 0",
                   "deltaX": "横向像素，默认 0"},
        "result": "{scrollX, scrollY}",
    },
    "navigate": {
        "desc": "打开网址",
        "params": {"url": "目标网址"},
        "result": "{tabId, url}",
    },
    "tabs.list": {"desc": "列出标签页", "params": {},
                  "result": "{tabs: [{id, url, title, active}]}"},
    "tabs.new": {"desc": "新建标签页", "params": {"url": "初始网址，可选"},
                 "result": "{tabId}"},
    "tabs.close": {"desc": "关闭标签页", "params": {"tabId": "缺省当前标签"},
                   "result": "{closed: tabId}"},
    "tabs.activate": {"desc": "切换到指定标签页", "params": {"tabId": "标签 id"},
                      "result": "{active: tabId}"},
    "eval_js": {"desc": "在当前页执行 JS",
                "params": {"code": "JS 源码（async 函数体或表达式）"},
                "result": "任意 JSON 可序列化值"},
    "capture_auth": {
        "desc": "抓 WorkBuddy 登录态",
        "params": {"origin": "目标站点，缺省从当前页推断"},
        "result": "{origin, cookies: [...], localStorage: {...}, token?}",
    },
    "ping": {"desc": "连通性探测，扩展回 'pong'", "params": {}, "result": "'pong'"},
}


def describe_actions() -> list[dict[str, Any]]:
    """动作清单（供端点自我描述）。"""
    return [{"action": name, "desc": spec["desc"], "params": spec["params"],
             "result": spec["result"], "default_timeout": resolve_timeout(name)}
            for name, spec in ACTIONS.items()]


def resolve_timeout(action: str, wanted: Any = None) -> float:
    """指令超时：调用方显式给的优先 → 动作表 → 全局默认。"""
    if isinstance(wanted, bool):
        wanted = None
    if isinstance(wanted, (int, float)) and wanted > 0:
        return float(min(float(wanted), MAX_TIMEOUT))
    return DEFAULT_TIMEOUTS.get(action or "", DEFAULT_TIMEOUT)


class RelayError(Exception):
    """中继层错误：无连接 / 连接断开 / 扩展回 ok:false。"""

    def __init__(self, message: str, code: str = "relay_error",
                 status: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class RelayTimeout(RelayError):
    def __init__(self, message: str, code: str = "relay_timeout",
                 status: int = 504) -> None:
        super().__init__(message, code, status)


class RelayClient:
    """一条扩展连接。字段只在中继循环线程里读写。"""

    __slots__ = ("client_id", "connected_at", "last_seen", "info", "remote",
                 "pending", "seq", "ws")

    def __init__(self, client_id: str, info: dict | None = None,
                 remote: str = "", ws: Any = None) -> None:
        self.client_id = client_id
        now = time.time()
        self.connected_at = now
        self.last_seen = now
        self.info = dict(info or {})
        self.remote = remote
        self.ws = ws
        self.pending: dict[str, asyncio.Future] = {}
        self.seq = 0

    def touch(self) -> None:
        self.last_seen = time.time()

    def info_dict(self) -> dict[str, Any]:
        """对外可见字段（不泄露 ws 对象）。"""
        return {"clientId": self.client_id,
                "connectedAt": round(self.connected_at, 3),
                "lastSeen": round(self.last_seen, 3),
                "uptime": round(time.time() - self.connected_at, 1),
                "info": {k: v for k, v in self.info.items() if k != "_ws"},
                "remote": self.remote,
                "pending": len(self.pending)}


class BrowserRelay:
    """扩展连接注册表 + 指令派发器（线程安全）。"""

    def __init__(self, log: Callable[[str], None] | None = None,
                 hello_timeout: float = 20.0) -> None:
        self._log = log or (lambda _m: None)
        self._clients: dict[str, RelayClient] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self.hello_timeout = hello_timeout

    # -- 生命周期 ---------------------------------------------------------
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """拿到后台循环（首次调用时起线程），等到循环真正在跑才返回。"""
        loop = self._loop
        if loop is not None and loop.is_running():
            return loop
        with self._start_lock:
            loop = self._loop
            if loop is not None and loop.is_running():
                return loop
            self._ready.clear()

            def _run() -> None:
                # 循环在线程里建、在线程里跑：三处（ensure / 投递 / 等待）必须是
                # 同一个 loop 对象，否则跨循环 set_result 不唤醒等待方。
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                self._loop = new_loop            # 先发布，再 open 就绪信号
                self._ready.set()
                try:
                    new_loop.run_forever()
                except Exception:                     # noqa: BLE001
                    pass
                finally:
                    try:
                        new_loop.close()
                    except Exception:                 # noqa: BLE001
                        pass

            self._thread = threading.Thread(target=_run, name="browser-relay",
                                            daemon=True)
            self._thread.start()
            # 关锁外等待：线程起来后自会 set，不会死锁
        if not self._ready.wait(timeout=10):
            raise RelayError("中继循环线程启动超时。", "relay_not_ready", 503)
        loop = self._loop
        if loop is None:
            raise RelayError("中继循环未就绪。", "relay_not_ready", 503)
        return loop

    def shutdown(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)

    def _call(self, coro, timeout: float = 30.0):
        """把协程投递到循环线程并阻塞等结果（可跨线程调用）。"""
        fut = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        return fut.result(timeout=timeout)

    # -- WS 连接接管（在循环线程内被 await）-------------------------------
    async def serve(self, websocket: Any, client_id_hint: str = "") -> None:
        """接管一条已通过鉴权的 WS 连接；gateway 端点 ``await`` 它即可。

        只用 ``receive_text`` / ``send_text`` / ``close`` 三个方法（Starlette
        与 websockets 库的公共子集），方便测试替换成假对象。
        """
        # 注意：这里**不能**把连接搬到中继自己的 loop 上跑。Starlette/uvicorn 的
        # WebSocket 对象内部是 asyncio.Future + transport，归属 uvicorn 的 loop；
        # 在别的 loop 里 await receive_text 会永久挂起（实测）。因此收发仍在
        # uvicorn 的 loop 上，只有「回包 -> 唤醒等待方」这一跳跨线程，用
        # loop.call_soon_threadsafe 投递（见 _resolve）。
        remote = _peer_of(websocket)
        try:
            raw = await asyncio.wait_for(_recv_text(websocket),
                                         timeout=self.hello_timeout)
        except asyncio.TimeoutError:
            await _safe_send(websocket, {"type": "error",
                                         "error": "握手超时：第一帧须为 hello。"})
            await _safe_close(websocket)
            return
        except Exception as exc:                          # noqa: BLE001
            self._log(f"扩展握手读取失败：{type(exc).__name__}: {exc}")
            await _safe_close(websocket)
            return

        if raw is None:
            await _safe_close(websocket)
            return
        msg = _loads(raw)
        if not isinstance(msg, dict) or msg.get("type") != "hello":
            await _safe_send(websocket, {"type": "error",
                                         "error": '第一帧必须是 {"type":"hello"}'})
            await _safe_close(websocket)
            return

        cid = str(msg.get("clientId") or client_id_hint or "").strip()
        if not cid:
            cid = "ext-" + uuid.uuid4().hex[:8]
        info = msg.get("info")
        client = RelayClient(cid, info=info if isinstance(info, dict) else {},
                             remote=remote, ws=websocket)

        self._register(client)
        await _safe_send(websocket, {"type": "welcome", "clientId": cid,
                                     "serverTime": round(time.time(), 3)})
        reason = "客户端关闭"
        try:
            while True:
                raw = await _recv_text(websocket)
                if raw is None:
                    reason = "对端关闭"
                    break
                msg = _loads(raw)
                if not isinstance(msg, dict):
                    continue
                client.touch()
                mtype = msg.get("type")
                if mtype == "hello":
                    await _safe_send(websocket, {"type": "welcome",
                                                 "clientId": cid})
                elif mtype == "ping":
                    await _safe_send(websocket, {"type": "pong",
                                                 "t": round(time.time(), 3)})
                elif msg.get("id"):
                    self._resolve(msg)
        except asyncio.CancelledError:
            reason = "连接被取消"
            raise
        except Exception as exc:                          # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}"[:160] if str(exc) \
                else type(exc).__name__
        finally:
            self._unregister(client, reason)
            await _safe_close(websocket)

    # -- 注册表（仅循环线程内调用）----------------------------------------
    def _register(self, client: RelayClient) -> None:
        old = self._clients.get(client.client_id)
        self._clients[client.client_id] = client
        if old is not None and old is not client:
            # 同一 clientId 重连：旧连接上的挂起指令立即失败，不必等满超时
            _fail_pending(old, RelayError(
                f"同一 clientId（{client.client_id}）已被新连接替换，"
                "旧连接上的指令作废。", "relay_replaced", 502))
            self._log(f"浏览器扩展重连并替换旧连接：{client.client_id}")
        else:
            self._log(f"浏览器扩展已连接：{client.client_id}"
                      f"（{client.remote or '-'}）")

    def _unregister(self, client: RelayClient, reason: str) -> None:
        if self._clients.get(client.client_id) is client:
            self._clients.pop(client.client_id, None)
        _fail_pending(client, RelayError(
            f"浏览器扩展已断开（{reason}），指令未完成。",
            "relay_disconnected", 503))
        self._log(f"浏览器扩展已下线：{client.client_id}（{reason}）")

    def _resolve(self, msg: dict) -> None:
        """扩展回包：交给等待中的 future（迟到/未知 id 直接丢弃）。

        ``serve`` 跑在 uvicorn 的 loop 上，而 ``pending`` 里的 future 属于中继
        自己的 loop。跨 loop 直接 ``set_result`` 只是把 future 标成 done，**不会
        唤醒**在那边 await 它的协程（实测：睡满 wait_for 的 timeout 才醒）。所以
        必须用 ``call_soon_threadsafe`` 投递到 future 所属的 loop 去完成。
        """
        mid = str(msg.get("id") or "")
        if not mid:
            return
        for client in list(self._clients.values()):
            fut = client.pending.get(mid)
            if fut is not None:
                if fut.done():
                    return
                _settle(fut, msg)
                return

    # -- 指令派发 ---------------------------------------------------------
    async def _send_and_wait(self, client: RelayClient, msg_id: str, action: str,
                             params: dict, used: float) -> dict:
        """发一条指令并等它的回包；超时抛 RelayTimeout。"""
        fut = self._loop_future()
        client.pending[msg_id] = fut
        client.seq += 1
        frame = {"id": msg_id, "action": action, "params": params,
                 "seq": client.seq}
        try:
            if client.ws is None:
                raise RelayError("扩展连接已失效。", "relay_gone", 503)
            await asyncio.wait_for(
                client.ws.send_text(json.dumps(frame, ensure_ascii=False)),
                timeout=10.0)
            return await asyncio.wait_for(fut, timeout=used)
        except asyncio.TimeoutError:
            raise RelayTimeout(
                f"指令 {action} 超时（{used:g} 秒内扩展未回包，clientId="
                f"{client.client_id}）。扩展可能没实现该动作，或页面正忙。")
        finally:
            client.pending.pop(msg_id, None)

    def _loop_future(self) -> asyncio.Future:
        return self._ensure_loop().create_future()

    async def execute_async(self, action: str, params: dict | None = None,
                            client_id: str = "", timeout: Any = None) -> dict:
        """异步派发：返回扩展回包 ``{id, ok, result|error}``。

        失败抛 ``RelayError``（无连接 / 扩展报错）或 ``RelayTimeout``。
        """
        action = str(action or "").strip()
        if not action:
            raise RelayError("action 不能为空。", "relay_bad_request", 400)
        params = params if isinstance(params, dict) else {}
        used = resolve_timeout(action, timeout)

        targets = self._select(client_id)
        if not targets:
            raise RelayError(
                "没有在线的浏览器扩展"
                + (f"（clientId={client_id}）" if client_id else "")
                + "。请确认扩展已安装并已连上网关 /v1/browser/ws。",
                "no_browser_client", 503)

        msg_id = uuid.uuid4().hex[:16]
        tasks = [asyncio.ensure_future(
            self._send_and_wait(c, msg_id, action, params, used)) for c in targets]
        winner: dict | None = None
        errors: list[BaseException] = []
        try:
            pending = set(tasks)
            while pending and winner is None:
                done, pending = await asyncio.wait(
                    pending, timeout=used + 5.0,
                    return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for task in done:
                    exc = task.exception()
                    if exc is not None:
                        errors.append(exc)
                        continue
                    res = task.result()
                    if isinstance(res, dict) and res.get("ok") is False:
                        errors.append(RelayError(
                            str(res.get("error") or "扩展返回失败"),
                            "ext_error", 502))
                        continue
                    winner = res
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        if winner is not None:
            return winner
        if errors:
            first = errors[0]
            if isinstance(first, RelayError):
                raise first
            raise RelayError(f"{type(first).__name__}: {first}", "relay_error", 502)
        raise RelayTimeout(
            f"指令 {action} 超时（{used:g} 秒内无可用回包）。", "relay_timeout", 504)

    def _select(self, client_id: str) -> list[RelayClient]:
        if client_id:
            client = self._clients.get(str(client_id))
            return [client] if client is not None else []
        return list(self._clients.values())

    # -- 阻塞式便捷接口（FastAPI 同步端点 / 脚本直接调）--------------------
    def execute(self, action: str, params: dict | None = None, client_id: str = "",
                timeout: Any = None) -> dict:
        used = resolve_timeout(action, timeout)
        return self._call(self.execute_async(action, params, client_id, timeout),
                          timeout=used + 25.0)

    def clients(self) -> list[dict]:
        return [c.info_dict() for c in self._clients.values()]

    def count(self) -> int:
        return len(self._clients)

    def kick(self, client_id: str) -> bool:
        """服务端主动断开某扩展（调试用）。"""
        async def _go() -> bool:
            client = self._clients.pop(str(client_id), None)
            if client is None:
                return False
            _fail_pending(client, RelayError("服务端主动断开该扩展连接。",
                                             "relay_kicked", 503))
            if client.ws is not None:
                try:
                    await client.ws.close()
                except Exception:                         # noqa: BLE001
                    pass
            self._log(f"服务端主动断开浏览器扩展：{client_id}")
            return True
        return self._call(_go(), timeout=10.0)

    def as_dict(self) -> dict:
        rows = self.clients()
        return {"connected": len(rows), "clients": rows}


# -- 小工具 ---------------------------------------------------------------
async def _recv_text(ws: Any):
    """读一帧；连接正常关闭返回 None，异常继续抛。"""
    try:
        return await ws.receive_text()
    except Exception as exc:                              # noqa: BLE001
        if _is_disconnect(exc):
            return None
        raise


async def _safe_send(ws: Any, payload: dict) -> None:
    try:
        await ws.send_text(json.dumps(payload, ensure_ascii=False))
    except Exception:                                     # noqa: BLE001
        pass


async def _safe_close(ws: Any) -> None:
    try:
        await ws.close()
    except Exception:                                     # noqa: BLE001
        pass


def _loads(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:                                     # noqa: BLE001
        return None


def _is_disconnect(exc: BaseException) -> bool:
    name = type(exc).__name__
    return ("Disconnect" in name or "ConnectionClosed" in name
            or "closed" in name.lower())


def _peer_of(ws: Any) -> str:
    try:
        peer = getattr(ws, "client", None)
        if isinstance(peer, (tuple, list)) and peer:
            return f"{peer[0]}:{peer[1]}"
        return str(peer or "")
    except Exception:                                     # noqa: BLE001
        return ""


def _settle(fut: asyncio.Future, msg: dict) -> None:
    """把结果投递到 future 所属 loop 上完成（跨线程安全）。"""
    try:
        loop = fut.get_loop()
    except Exception:                                     # noqa: BLE001
        loop = None
    def _set() -> None:
        if not fut.done():
            fut.set_result(msg)
    try:
        if loop is None or loop.is_closed():
            return
        if loop.is_running():
            loop.call_soon_threadsafe(_set)
        else:
            _set()
    except RuntimeError:
        _set()


def _fail_pending(client: RelayClient, exc: RelayError) -> None:
    """让该连接上所有挂起指令失败（同样要跨 loop 投递，理由见 _settle）。"""
    for fut in list(client.pending.values()):
        if fut.done():
            continue
        try:
            loop = fut.get_loop()
        except Exception:                                 # noqa: BLE001
            loop = None
        def _set(f=fut) -> None:
            if not f.done():
                f.set_exception(exc)
        try:
            if loop is not None and loop.is_running() and not loop.is_closed():
                loop.call_soon_threadsafe(_set)
            else:
                _set()
        except Exception:                                 # noqa: BLE001
            pass
    client.pending.clear()
