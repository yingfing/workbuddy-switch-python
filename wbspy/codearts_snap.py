"""华为云 CodeArts snap 网关：纯 HTTP 签名通道（零浏览器依赖）。

对应 issue #1 / #2：
* 签到走 snap-access 的 IDE 通道（SDK-HMAC-SHA256 签名，凭据用账号池的
  codeartsCredential AK/SK + security_token），headless 环境可用；
* 续期走 snap-manager 的 login ticket 重取——ticket 轮询流程本身拿不到
  PKCE 材料（refresh_token/code_verifier），但 ticket_id+secret 落库后
  可以重新 GET 凭据端点换一套新 AK/SK/ST（协议未实测，先落地+离线测试）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

SNAP = "https://snap-access.cn-north-4.myhuaweicloud.com"
OPS_DELIVERY = f"{SNAP}/v1/ops/delivery"
OPS_CLAIM = f"{SNAP}/v1/ops/claim"
OPS_CONFIRM = f"{SNAP}/v1/ops/confirm"
OPS_CHANNEL = "IDE"                    # 注意是 IDE 不是 WEB
TICKET_ENDPOINT = f"{SNAP}/snap-manager/v1/login/ticket"
UA = "WorkBuddy-Switch/1.0"
_TIMEOUT = 20

# ---------------------------------------------------------------- 签名 ------


def _canonical_query(query: str) -> str:
    """华为云规范：key 按字典序、值 URI 编码且对 / 之类二次编码。"""
    if not query:
        return ""
    pairs = []
    for kv in query.split("&"):
        if not kv:
            continue
        k, _, v = kv.partition("=")
        pairs.append((k, v))
    return "&".join(f"{k}={v}" for k, v in sorted(pairs))


def _escape(path: str) -> str:
    # S3 风格：不转义 /，其余按 RFC3986
    return path.replace("%2F", "/").replace("/", "%2F") if "%" in path \
        else path.replace("/", "%2F") if False else path


def snap_signed_headers(cred: dict, method: str, url: str,
                        body: bytes | str = b"",
                        traceid: str | None = None) -> dict:
    """华为云 SDK-HMAC-SHA256 签名头。body 参与哈希（POST 必须一致）。"""
    if isinstance(body, str):
        body = body.encode()
    parsed = urlparse(url)
    host = parsed.netloc
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = _escape(parsed.path or "/")
    # 官方 SDK 签名器 getCanonicalURI 会对 path 补尾斜杠（r.endsWith("/")||(r+="/")），
    # 缺尾斜杠时服务端验签必然失败（APIG.0301 verify ak sk signature fail）
    if not path.endswith("/"):
        path += "/"
    signed = {"host": host, "x-sdk-date": now}
    if cred.get("security_token"):      # 临时凭据必须参与签名（在 canonical 之前）
        signed["x-security-token"] = str(cred["security_token"])
    headers_lines = "".join(f"{k}:{v}\n" for k, v in signed.items())
    signed_names = ";".join(signed)
    canonical = (method.upper() + "\n" + path + "\n"
                 + _canonical_query(parsed.query) + "\n"
                 + headers_lines + "\n" + signed_names + "\n"
                 + hashlib.sha256(body or b"").hexdigest())
    sts = "SDK-HMAC-SHA256\n" + now + "\n" + hashlib.sha256(
        canonical.encode()).hexdigest()
    sig = hmac.new(str(cred.get("secret_access_key") or "").encode(),
                   sts.encode(), hashlib.sha256).hexdigest()
    out = {
        "Host": host,
        "X-Sdk-Date": now,
        "Authorization": (f"SDK-HMAC-SHA256 Access={cred.get('access_key_id')},"
                          f" SignedHeaders={signed_names}, Signature={sig}"),
        "Content-Type": "application/json",
        "User-Agent": UA,
        # 官方插件 getWelfareDelivery 固定携带（缺 Agent-Type 服务端 400）
        "Agent-Type": "PromptCenter",
        "X-Language": "zh-cn",
        "x-snap-traceid": traceid or uuid.uuid4().hex[:24],
    }
    st = cred.get("security_token")
    if st:
        out["X-Security-Token"] = st
    return out


def snap_call(cred: dict, method: str, url: str, body: dict | None = None,
              timeout: int = _TIMEOUT) -> dict:
    payload = json.dumps(body).encode() if body is not None else b""
    headers = snap_signed_headers(cred, method, url, payload)
    resp = requests.request(method, url, data=payload or None,
                            headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"snap {method} {url.rsplit('/', 1)[-1]} "
                           f"HTTP {resp.status_code}: {resp.text[:120]}")
    try:
        return resp.json() or {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- 签到 ------


def checkin_snap(doc, log=print) -> dict:
    """IDE 通道签到（纯 HTTP）。凭据缺失/失败抛异常，由调用方降级浏览器。

    返回 {kind, message}，kind ∈ claimed/already/inactive/skipped。
    """
    cred = (getattr(doc, "raw", {}) or {}).get("codeartsCredential") or {}
    if not (cred.get("access_key_id") and cred.get("secret_access_key")):
        raise RuntimeError("codeartsCredential 缺 AK/SK")
    # ① 套餐信息：判 is_credit_package（Token 计费号不在积分活动范围）
    try:
        pkg = snap_call(cred, "GET",
                        f"{SNAP}/v1/ops/package?channel={OPS_CHANNEL}")
    except RuntimeError as exc:
        if "404" in str(exc):
            pkg = {}            # 端点未实测；404 不阻断，后续步骤兜底判断
        else:
            raise
    if pkg and not _read_bool(pkg, "is_credit_package"):
        return {"kind": "inactive",
                "message": "Token 计费账号，不在积分活动范围"}
    # ② 投递列表：找 USER_LOGIN 类型的活动
    data = snap_call(cred, "GET", f"{OPS_DELIVERY}?channel={OPS_CHANNEL}")
    items = data.get("deliveries") or data.get("data") or data.get("list") or []
    if isinstance(items, dict):
        items = items.get("deliveries") or []
    activity = next((x for x in items
                     if str(x.get("type") or x.get("loginType") or "")
                     .upper() == "USER_LOGIN"), None)
    if activity is None:
        return {"kind": "skipped", "message": "未找到 USER_LOGIN 签到活动"}
    cid = str(activity.get("campaignId") or activity.get("campaign_id") or "")
    # ③ 领取
    claim = snap_call(cred, "POST", OPS_CLAIM,
                      {"campaignId": cid, "channel": OPS_CHANNEL})
    if not ((claim.get("data") or {}).get("id")
            if isinstance(claim.get("data"), dict) else claim.get("id")):
        detail = str(claim.get("message") or claim.get("msg") or "")
        if re.search(r"已领|already|repeat|duplicate", detail, re.I):
            return {"kind": "already", "message": detail or "今日已领取"}
        return {"kind": "skipped", "message": f"claim 未返回 id：{detail[:120]}"}
    # ④ 确认
    try:
        snap_call(cred, "POST", OPS_CONFIRM, {"campaignId": cid})
    except RuntimeError:
        pass                    # confirm 失败不回滚，福利大概率已入账
    return {"kind": "claimed", "message": f"IDE 通道签到成功（活动 {cid}）"}


def _read_bool(payload, key: str) -> bool:
    """FMH readBool 语义：data 包裹、字符串 'true'/'1' 都算真。"""
    for node in (payload, payload.get("data") if isinstance(payload, dict) else None):
        if not isinstance(node, dict):
            continue
        v = node.get(key)
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.lower() in ("true", "1", "yes"):
            return True
    return False


# ---------------------------------------------------------------- 续期 ------


def refresh_ticket(doc) -> dict:
    """重取 login ticket 换新凭据（issue #2 的续期路径，协议未实测）。

    依赖登录时落库的 codeartsCredential.ticket_id/secret；返回 auth 字段
    （对齐 pool._do_refresh 契约）并顺带回写 codeartsCredential。

    注意：VSCode 通道登录（codearts-vscode flow）落库的是
    codeartsVSCode.refresh_token，续期走 codearts_vscode.full_refresh，
    由 CodeArtsClient.refresh 自动选择。
    """
    from .document import parse_auth
    cred = dict((getattr(doc, "raw", {}) or {}).get("codeartsCredential") or {})
    tid, secret = cred.get("ticket_id"), cred.get("ticket_secret")
    if not (tid and secret):
        raise RuntimeError("codearts 无 ticket_id/secret（老凭据需重新登录）")
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "plugin-name": "snap_AIIDE", "plugin-version": "5.2.0"}
    resp = requests.get(TICKET_ENDPOINT, params={"ticket_id": tid},
                        headers=headers, timeout=15)  # 官方不带 secret
    data = resp.json() if resp.ok else {}
    if not (data or {}).get("credential"):
        resp = requests.get(TICKET_ENDPOINT,
                            params={"ticket_id": tid, "secret": secret},
                            headers=headers, timeout=15)
        data = resp.json() if resp.ok else {}
    c = (data or {}).get("credential") or {}
    access, st = c.get("access") or "", (c.get("securitytoken")
                                         or c.get("securityToken") or "")
    if not (access and st):
        raise RuntimeError(f"ticket 重取失败 HTTP {resp.status_code}，需重新登录")
    expires_raw = str(c.get("expires_at") or c.get("expiresAt") or "")
    exp_ms = None
    if expires_raw:
        try:
            import calendar
            exp_ms = calendar.timegm(time.strptime(
                expires_raw[:19], "%Y-%m-%dT%H:%M:%S")) * 1000
        except (ValueError, OverflowError, OSError):
            exp_ms = None
    cred.update({"access_key_id": access, "secret_access_key": c.get("secret", ""),
                 "security_token": st, "expires_at": expires_raw})
    cred["refreshed_at"] = int(time.time() * 1000)
    doc.raw["codeartsCredential"] = cred
    doc.raw.setdefault("auth", {})
    return {"accessToken": st,
            "expiresAt": exp_ms,
            "refreshToken": doc.raw["auth"].get("refreshToken")}


class CodeArtsClient:
    """账号池客户端：chat 走 snap 推理面（未接，暂不可用）；refresh 走 ticket。"""

    def __init__(self, doc):
        self.doc = doc
        self.http = requests.Session()

    def refresh(self) -> dict:
        # VSCode 通道（refresh_token+DPoP，无浏览器）优先；旧 ticket 重取降级
        if ((self.doc.raw or {}).get("codeartsVSCode") or {}).get("refresh_token"):
            from .codearts_vscode import full_refresh
            return full_refresh(self.doc)
        return refresh_ticket(self.doc)

    def chat(self, payload: dict) -> requests.Response:
        raise RuntimeError("CodeArts 推理面未接入（snap /v2/chat/completions "
                           "待实现），走不了账号池聊天路由")
