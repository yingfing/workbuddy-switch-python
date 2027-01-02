"""云端会话自主收发（lite 核心，2027-01-02 E2E 协议破解后实装）。

wbspy 以自己的设备身份注册为 executor：手机/网页在 WorkBuddy 里把任务
发给「这台电脑」，云端把 sendPrompt 派发到 executor:<deviceId> 通道，
wbspy 用自家模型池作答并按官方形状流式回推——全程不依赖官方桌面端。

协议事实（docs/edgesync-capture-analysis-20270102.md + edge-sync 源码）：
- WSS 订阅通道明文收；发布一律走 cf-publish HTTP + AES-256-GCM 信封
- 密钥：credentials 直接下发 encryptionKeys/signingKeys（频道名→base64）
  reply:<rid>#<uid> 用 reply:#<uid> 这条基钥
- 信封 AAD = "msgId|partIndex|partTotal|keyVersion"；签名 HMAC-SHA256
  覆盖 v→msgId→partIndex→partTotal→eventId→ts→iv→ciphertext→tag→
  keyVersion→senderDeviceId（JSON 字段顺序固定，紧凑分隔符）
- 鉴权：publishToken（credentials 下发）作 Bearer
- 流式内容形状：convmsg:<uid> 上 JSON-RPC {"jsonrpc":"2.0",
  "method":"session/update","params":{...ACP update...}}
- 回执：replyChannel 上 {"success":true,"channel":"<cmd.type>","result":...}
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid as uuid_mod
import zlib
from pathlib import Path
from typing import Any, Callable

import requests

from .edge_sync import (
    APP_VERSION,
    CentrifugeWs,
    MobileGatewayError,
    WsError,
    WsTimeout,
    auth_headers,
    fetch_credentials,
    set_remote_view,
)

DEFAULT_ORIGIN = "https://www.workbuddy.cn"
SEND_TIMEOUT_S = 180.0
HEARTBEAT_S = 25.0

MODELS_DATA = Path(__file__).parent / "data" / "cloud-models.json"
MODELS_REMOTE_CACHE = Path(__file__).parent / "data" / "cloud-models-remote.json"
MODELS_REFRESH_TTL_S = 6 * 3600  # 远端刷新间隔，6 小时足够适应运营活动调整

# /v3/config 需要完整桌面端指纹（UA 版本必须与 X-Client-Version 一致，
# 否则 400 "check ua, get coding copilot version error"）。
CONFIG_HEADERS = {
    "User-Agent": "WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0",
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
    "X-Client-Version": "5.11.8",
    "X-Client-Platform": "linux",
    "X-Client-Product": "WorkBuddy",
    "X-Domain": "www.workbuddy.cn",
    "X-Product": "SaaS",
}


def _load_default_models() -> list[dict]:
    """官方 wb:models:list 完整表（22 个模型，2027-01-02 抓包解密固化）。

    字段：倍率 credits、输入/输出 tokens、上下文档位 contextWindow、
    推理等级 reasoning.supportedEfforts、图片支持 supportsImages 等。
    文件缺失时退回最小三档，保证 executor 永远能应答。
    """
    try:
        data = json.loads(MODELS_DATA.read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return [
        {"id": "fast-model", "name": "快速", "vendor": "f",
         "maxInputTokens": 300000, "maxOutputTokens": 48000,
         "supportsToolCall": True, "supportsImages": True,
         "supportsReasoning": True, "credits": "x0.15", "custom": False},
        {"id": "balanced-model", "name": "均衡", "vendor": "f",
         "maxInputTokens": 300000, "maxOutputTokens": 48000,
         "supportsToolCall": True, "supportsImages": True,
         "supportsReasoning": True, "credits": "x0.50", "isDefault": True,
         "custom": False},
        {"id": "deep-model", "name": "极致", "vendor": "f",
         "maxInputTokens": 300000, "maxOutputTokens": 48000,
         "supportsToolCall": True, "supportsImages": True,
         "supportsReasoning": True, "credits": "x1.00", "custom": False},
    ]

DEFAULT_MODELS = _load_default_models()


def _remote_cache_fresh() -> list[dict] | None:
    """读远端模型表缓存（带 TTL），过期/缺失返回 None。"""
    try:
        cache = json.loads(MODELS_REMOTE_CACHE.read_text(encoding="utf-8"))
        ts = cache.get("ts", 0)
        items = cache.get("models")
        if items and time.time() - ts < MODELS_REFRESH_TTL_S:
            return items
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None


def fetch_models_remote(token: str, origin: str = DEFAULT_ORIGIN,
                        timeout: float = 15.0) -> list[dict] | None:
    """从服务端 /v3/config 拉最新模型表（含倍率/档位/推理等级）。

    成功后写 cloud-models-remote.json 缓存（含时间戳）并返回列表；
    失败返回 None（调用方退回快照）。这是官方动态配置源——
    元旦等运营活动改倍率/上线新模型时服务端改这里即可生效。
    """
    try:
        r = requests.get(f"{origin}/v3/config",
                         headers={**CONFIG_HEADERS,
                                  "Authorization": f"Bearer {token}"},
                         verify=False, timeout=timeout)
        data = r.json().get("data") or {}
        # 会话可见模型 = 带 credits 倍率字段的条目（内部/补全/视频/图像模型无该字段）。
        # 元旦等运营活动会下发 *-paid 低倍率档与新模型，此处天然动态适应。
        items = [m for m in (data.get("models") or []) if m.get("credits")]
        if not items:
            return None
        MODELS_REMOTE_CACHE.write_text(
            json.dumps({"ts": time.time(), "models": items},
                       ensure_ascii=False), encoding="utf-8")
        return items
    except Exception:
        return None


def load_models(token: str, origin: str = DEFAULT_ORIGIN) -> list[dict]:
    """模型表加载顺序：远端缓存(TTL 内) → 远端拉取 → 静态快照 → 最小三档。"""
    fresh = _remote_cache_fresh()
    if fresh:
        return fresh
    remote = fetch_models_remote(token, origin)
    if remote:
        return remote
    return DEFAULT_MODELS


class CloudChatError(MobileGatewayError):
    """云端会话收发失败。"""


class _DocShim:
    def __init__(self, token: str, uid: str, origin: str):
        self.token, self.uid, self.origin = token, uid, origin

    def label(self) -> str:
        return self.uid[:8]


class CloudExecutor:
    """云端 executor：连上后由 on_prompt 回调作答并流式回推。

    on_prompt(text, conversation_id, model) -> 迭代器/生成器，逐段产出
    助手文本增量；函数结束后视为本轮结束。
    """

    def __init__(self, token: str, uid: str, origin: str = DEFAULT_ORIGIN,
                 device_name: str = "wbspy-lite",
                 on_prompt: Callable[..., Any] | None = None,
                 models: list[dict] | None = None,
                 log: Callable[[str], None] = print):
        self.doc = _DocShim(token, uid, origin)
        self.device_name = device_name
        self.on_prompt = on_prompt
        self.models = models or load_models(token, origin)
        self.log = log
        self.device_id = f"wbspy-lite-{uuid_mod.uuid4().hex[:12]}"
        self._ws: CentrifugeWs | None = None
        self._cred: dict = {}
        self._http = requests.Session()
        self._http.headers.update({"User-Agent": "wbspy"})
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error = ""
        self._turn_done = False
        self._last_answer = ""

    # -- 密码学原语 ----------------------------------------------------------

    def _key(self, table: dict, ch: str) -> str:
        """频道 → 密钥：精确名 > base#uid > 首段:#uid（reply 基钥）。"""
        if ch in table:
            return table[ch]
        if "#" in ch:
            base = ch.split("#")[0]
            if base + ":#" + self.doc.uid in table:
                return table[base + ":#" + self.doc.uid]
            return table.get(base.split(":")[0] + ":#" + self.doc.uid, "")
        return ""

    def _decrypt(self, ch: str, env: dict) -> Any:
        k = base64.b64decode(self._key(self._cred["encryptionKeys"], ch))
        iv = base64.b64decode(env["iv"])
        ct = base64.b64decode(env["ciphertext"])
        tag = base64.b64decode(env["tag"])
        aad = f"{env['msgId']}|{env['partIndex']}|{env['partTotal']}|{env['keyVersion']}".encode()
        pt = AESGCM_raw(k).decrypt(iv, ct + tag, aad)
        if env.get("enc") == "deflate":
            pt = zlib.decompress(pt)
        return json.loads(pt)

    def publish_envelope(self, ch: str, obj: Any) -> None:
        """加密信封 HTTP 发布到任意频道（cf-publish）。"""
        cred = self._cred
        plain = json.dumps(obj, ensure_ascii=False).encode()
        msg_id = base64.b32encode(os.urandom(13)).decode().rstrip("=")
        k = base64.b64decode(self._key(cred["encryptionKeys"], ch))
        sk = base64.b64decode(self._key(cred["signingKeys"], ch))
        iv = os.urandom(12)
        ct_tag = AESGCM_raw(k).encrypt(
            iv, plain, f"{msg_id}|0|1|{cred.get('keyVersion', 1)}".encode())
        env = {"v": 1, "msgId": msg_id, "partIndex": 0, "partTotal": 1,
               "eventId": str(uuid_mod.uuid4()),
               "ts": int(time.time() * 1000),
               "iv": base64.b64encode(iv).decode(),
               "ciphertext": base64.b64encode(ct_tag[:-16]).decode(),
               "tag": base64.b64encode(ct_tag[-16:]).decode(),
               "keyVersion": cred.get("keyVersion", 1),
               "senderDeviceId": self.device_id, "enc": ""}
        so = {kk: env[kk] for kk in ("v", "msgId", "partIndex", "partTotal",
                                     "eventId")}
        so.update(ts=env["ts"], iv=env["iv"], ciphertext=env["ciphertext"],
                  tag=env["tag"], keyVersion=env["keyVersion"],
                  senderDeviceId=self.device_id)
        env["sig"] = base64.b64encode(hmac.new(
            sk, json.dumps(so, separators=(",", ":")).encode(),
            hashlib.sha256).digest()).decode()
        resp = self._http.post(cred["apisixPublishUrl"],
                               json={"channel": ch, "data": env},
                               headers={"Authorization":
                                        f"Bearer {cred['publishToken']}"},
                               timeout=15)
        if resp.status_code != 200:
            raise CloudChatError(
                f"publish HTTP {resp.status_code}：{resp.text[:120]}")

    # -- 生命周期 ------------------------------------------------------------

    def connect(self) -> None:
        set_remote_view(self.doc, self._http, self.device_id, flag=1)
        self._cred = fetch_credentials(self.doc, self._http, self.device_id,
                                       self.device_name, APP_VERSION)
        ws = CentrifugeWs(self._cred["cfWsUrl"])
        ws.connect(self._cred["connectToken"])
        subs = self._cred.get("subscriptionTokens") or {}
        uid = self.doc.uid
        for ch in (f"user:{uid}:devices", f"convmsg:{uid}",
                   f"user:{uid}:conversations", f"executor:{self.device_id}"):
            try:
                ws.subscribe(ch, token=subs.get(ch, ""))
            except (MobileGatewayError, WsError) as exc:
                self.log(f"[lite] 订阅 {ch.rsplit(':', 1)[0]} 失败（忽略）：{exc}")
        self._ws = ws
        threading.Thread(target=self._heartbeat_loop, daemon=True,
                         name="cloud-exec-hb").start()

    def start(self) -> None:
        """connect + 后台事件循环（不阻塞）。"""
        self.connect()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="cloud-exec-loop")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _heartbeat_loop(self) -> None:
        ch = f"user:{self.doc.uid}:devices"
        while not self._stop.wait(HEARTBEAT_S):
            try:
                self.publish_envelope(ch, {
                    "type": "device.online", "deviceId": self.device_id,
                    "clientType": "desktop", "ts": int(time.time() * 1000)})
            except Exception:
                return

    # -- 事件循环 ------------------------------------------------------------

    def _loop(self) -> None:
        uid = self.doc.uid
        while not self._stop.is_set():
            try:
                msg = self._ws.next_message(timeout=2.0)
            except WsTimeout:
                continue
            except (WsError, OSError) as exc:
                self.last_error = str(exc)
                self.log(f"[lite] 连接中断：{exc}")
                return
            if msg is None:
                continue
            push = msg.get("push") or {}
            ch = push.get("channel") or ""
            data = (push.get("pub") or {}).get("data")
            if not isinstance(data, dict):
                continue
            try:
                plain = (self._decrypt(ch, data)
                         if "ciphertext" in data else data)
            except Exception as exc:
                self.log(f"[lite] 解密失败 {ch[:24]}…：{exc}")
                continue
            cmd_type = str(plain.get("type") or plain.get("channel") or "")
            if ch.startswith(f"executor:{self.device_id}"):
                self._on_executor_cmd(cmd_type, plain)
            elif ch == f"user:{uid}:conversations" \
                    and cmd_type == "wb:conversations:sendPrompt":
                self._on_send_prompt_echo(plain)

    def _reply(self, cmd: dict, result: Any) -> None:
        rc = str(cmd.get("replyChannel") or "")
        if not rc:
            return
        try:
            self.publish_envelope(rc, {"success": True,
                                       "channel": cmd.get("type"),
                                       "result": result})
        except CloudChatError as exc:
            self.log(f"[lite] 回执失败：{exc}")

    def _on_executor_cmd(self, cmd_type: str, cmd: dict) -> None:
        if cmd_type == "wb:models:list":
            self._reply(cmd, {"items": self.models})
        elif cmd_type == "wb:conversations:sendPrompt":
            self._execute_prompt(cmd)
        else:
            self.log(f"[lite] executor 收到未处理指令 {cmd_type}（已忽略）")

    def _on_send_prompt_echo(self, cmd: dict) -> None:
        """user:conversations 上的 sendPrompt 广播（含自己的回声）——记录。"""
        self.log(f"[lite] 云端广播 sendPrompt（会话 "
                 f"{str((cmd.get('args') or [''])[0])[:8]}…）")

    # -- 一轮作答 ------------------------------------------------------------

    def _execute_prompt(self, cmd: dict) -> None:
        args = cmd.get("args") or []
        conversation_id = str(args[0]) if len(args) > 0 else ""
        text = ""
        model = ""
        if len(args) > 1:
            for m in args[1]:
                if isinstance(m, dict) and m.get("type") == "text":
                    text += str(m.get("text") or "")
        if len(args) > 2 and isinstance(args[2], dict):
            model = str(args[2].get("model") or "")
        uid = self.doc.uid
        conv_ch = f"user:{uid}:conversations"
        msg_ch = f"convmsg:{uid}"
        session_id = conversation_id or f"lite-{uuid_mod.uuid4().hex[:12]}"
        message_id = uuid_mod.uuid4().hex
        self._reply(cmd, {"accepted": True, "sessionId": session_id})
        self.log(f"[lite] 接单：会话 {conversation_id[:8] or '（新）'}… "
                 f"问「{text[:30]}」")
        if self.on_prompt is None:
            chunks = iter([f"（lite 未接入作答回调）收到：{text}"])
        else:
            try:
                chunks = self.on_prompt(text, conversation_id, model) or iter(())
            except Exception as exc:
                chunks = iter([f"抱歉，处理失败：{exc}"])
        try:
            # message.created（开一条助手消息）
            self.publish_envelope(msg_ch, _session_update(
                session_id, conversation_id, message_id,
                {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": ""}}))
            buf = ""
            for piece in chunks:
                buf += str(piece)
                self.publish_envelope(msg_ch, _session_update(
                    session_id, conversation_id, message_id,
                    {"sessionUpdate": "agent_message_chunk",
                     "content": {"type": "text", "text": str(piece)}}))
            # 终态：本轮结束
            self.publish_envelope(msg_ch, _session_update(
                session_id, conversation_id, message_id,
                {"sessionUpdate": "session_end_turn",
                 "stopReason": "end_turn"}))
            self.publish_envelope(conv_ch, {
                "type": "wb.event.v1", "event": "task.finished",
                "eventId": str(uuid_mod.uuid4()),
                "deviceId": self.device_id,
                "occurredAt": int(time.time() * 1000),
                "payload": {"conversationId": conversation_id,
                            "sessionId": session_id,
                            "status": "completed"}})
            self._last_answer = buf
        except CloudChatError as exc:
            self.log(f"[lite] 流式回推失败：{exc}")
            buf = ""
        self._turn_done = True


def AESGCM_raw(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key)


def _session_update(session_id: str, conversation_id: str, message_id: str,
                    update: dict) -> dict:
    """官方 ACP session/update JSON-RPC 形状（publishMessageEvent 源码）。"""
    return {"jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": session_id,
                       "conversationId": conversation_id,
                       "messageId": message_id,
                       "update": dict(update)}}


def send_one_shot(token: str, uid: str, text: str, conversation_id: str = "",
                  on_prompt: Callable[..., Any] | None = None,
                  timeout: float = SEND_TIMEOUT_S) -> tuple[str, str]:
    """一次性：连上 → 发 sendPrompt → 等 executor 侧作答完成 → 返回。

    简化入口（测试用）；长驻服务请用 CloudExecutor.start()。
    """
    ex = CloudExecutor(token, uid, on_prompt=on_prompt)
    ex.connect()
    try:
        rid = str(uuid_mod.uuid4())
        cmd = {"type": "wb:conversations:sendPrompt",
               "args": [conversation_id,
                        [{"type": "text", "text": text}],
                        {"clientRequestId": f"lite_user_{uuid_mod.uuid4()}",
                         "clientTimestamp": int(time.time() * 1000)}],
               "commandId": f"local_cmd_{uuid_mod.uuid4()}",
               "requestId": rid,
               "replyChannel": f"reply:{rid}#{uid}"}
        ex.publish_envelope(f"user:{uid}:conversations", cmd)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(1)
            if getattr(ex, "_turn_done", False):
                break
        return conversation_id, getattr(ex, "_last_answer", "")
    finally:
        ex.close()
