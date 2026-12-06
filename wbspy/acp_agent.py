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
            max_wait: float = 240.0,
            on_event: Callable[[dict], None] | None = None) -> dict:
        """派任务并等最终回复。conv_id 缺省自动建新会话。

        返回 {"reply","thought","tools","conversation_id","session_id"}；
        reply = 聚合的 agent_message_chunk（最终答案），thought/tools 仅留痕。
        """
        cid = conv_id or self.create_conversation()
        info = self.session_info(cid)
        link, stok = info["link"], info["token"]
        conn_id = str(uuid.uuid4())
        evq: queue.Queue = queue.Queue()

        def reader():
            try:
                resp = self.http.get(link, headers=self._acp_headers(stok, conn_id),
                                     stream=True, timeout=(10, max_wait + 60))
                evq.put(("http", resp.status_code))
                if resp.status_code != 200:
                    return
                for line in resp.iter_lines(decode_unicode=True, chunk_size=1):
                    if line and line.startswith("data:"):
                        evq.put(("data", line[5:].strip()))
            except Exception as exc:                     # noqa: BLE001
                evq.put(("err", repr(exc)))

        threading.Thread(target=reader, daemon=True).start()
        time.sleep(SSE_READY_WAIT)

        def post(obj: dict) -> requests.Response:
            h = self._acp_headers(stok, conn_id)
            h["x-request-id"] = uuid.uuid4().hex
            return self.http.post(link, headers=h, json=obj, timeout=90)

        # initialize（能力声明，不校验内容——失败在后续步骤暴露）
        post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": True,
                                          "writeTextFile": True}},
            "clientInfo": {"name": "wbspy-agent", "version": "0.2.83"}}})
        time.sleep(2.0)

        # session/new → sessionId（从 SSE 的 JSON-RPC 响应取）
        prompt_id = 3
        sess_id = self._rpc_wait(post, evq, 2, {
            "jsonrpc": "2.0", "id": 2, "method": "session/new",
            "params": {"cwd": info.get("cwd") or "/workspace",
                       "mcpServers": []}},
            lambda j: (j.get("result") or {}).get("sessionId")
            or (j.get("params") or {}).get("sessionId"),
            wait=max_wait / 2)
        if not sess_id:
            raise AcpError("session/new", "未从 SSE 收到 sessionId", 504)

        # session/prompt → 等结果行（id 匹配）并聚合 message chunk
        reply, thought, tools = self._prompt_wait(
            post, evq, prompt_id, sess_id, prompt, on_event,
            wait=max_wait)
        return {"reply": reply, "thought": thought, "tools": tools,
                "conversation_id": cid, "session_id": sess_id}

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


def pick_agent_doc(documents: list) -> Any:
    """账号池里第一个带 consoleToken 的账号（ACP 驱动的前提）。"""
    for d in documents:
        if ((getattr(d, "raw", {}) or {}).get("auth") or {}).get("consoleToken"):
            return d
    return None
