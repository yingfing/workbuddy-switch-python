"""华为云 CodeArts 登录：ticket 轮询（主）+ PKCE 本地回调（副，拿续期材料）。

主路径：浏览器完成华为云登录后，服务端把 AK/SK/ST 推给 ticket 轮询端点
       （/snap-manager/v1/login/ticket），即官方 channel-pack runLoginFlow。
副路径（PKCE）：授权回调会同时带 authorization code（FreeModelHub 的注释
       引 pack.js 1761–1801 说明是双形态回调）。用 code + code_verifier +
       DPoP 调 STS 换 refresh_token。

副路径的产物（refresh_token / code_verifier / dpop_private_key_jwk）是续期
的必需材料——只有它们齐了 pool 的续期线程才能自动续，否则 ST 2 小时一过
整池不可用。

端口起不来（无本地回调）的环境退回纯 ticket，行为不退化。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote_plus, urlparse

import requests

from ..codearts_client import CLIENT_ID, STS_TOKEN_ENDPOINT, sign_dpop
from ..document import parse_auth
from .core import Ticket, qr_svg

_CREDENTIAL_ENDPOINT = "https://snap-access.cn-north-4.myhuaweicloud.com"
_PORTAL_AUTHORIZE = "https://codearts.huaweicloud.com/portal/authorize"
_REDIRECT_PATH = "/oauth/callback"
_MIN_PORT = 10000
_MAX_PORT = 10050

# 当前会话的回调服务器（start 起、poll 收，poll 后即关闭）
_pending: dict = {"server": None}


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge S256)。"""
    verifier = secrets.token_urlsafe(32)          # 43 字符
    return verifier, _b64url(hashlib.sha256(verifier.encode()).digest())


def _gen_dpop_jwk() -> dict:
    """生成 P-256 DPoP 密钥对，返回含私钥的 JWK。"""
    import os
    from ..codearts_client import _GX, _GY, _N, _ec_mul
    while True:
        d = int.from_bytes(os.urandom(32), "big")
        if 0 < d < _N:
            break
    x, y = _ec_mul(d, (_GX, _GY))
    return {"kty": "EC", "crv": "P-256",
            "x": _b64url(x.to_bytes(32, "big")),
            "y": _b64url(y.to_bytes(32, "big")),
            "d": _b64url(d.to_bytes(32, "big"))}


class _CallbackServer:
    """本地 HTTP 回调：收 ?code=...&session_state=...。"""

    def __init__(self):
        self.port: int | None = None
        self.params: dict | None = None
        self._event = threading.Event()
        self._server: HTTPServer | None = None

    def start(self) -> bool:
        for port in range(_MIN_PORT, _MAX_PORT + 1):
            try:
                self._server = HTTPServer(("127.0.0.1", port), self._handler)
                self.port = port
                break
            except OSError:
                continue
        if self._server is None:
            return False
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return True

    def _handler(self, rh: BaseHTTPRequestHandler):
        parsed = urlparse(rh.path)
        if parsed.path == _REDIRECT_PATH:
            self.params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            rh.send_response(200)
            rh.send_header("Content-Type", "text/html; charset=utf-8")
            rh.end_headers()
            rh.wfile.write("<meta charset='utf-8'><body style='font:16px system-ui;"
                           "padding:48px;text-align:center'>华为云授权完成，"
                           "可关闭此页面返回 wbspy。</body>".encode())
            self._event.set()
        else:
            rh.send_response(404)
            rh.end_headers()

    def close(self):
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass


def start(channel, ticket: Ticket) -> None:
    ticket_no = uuid.uuid4()
    secret = secrets.token_hex(32)

    # 主路径（ticket）
    callback = "http://127.0.0.1:0/authentication"
    redirect_url = ("https://devcloud.cn-north-4.huaweicloud.com/doer/redirect"
                    "?IdeaType=jetbrains"
                    f"&auth_callback_url={quote_plus(callback)}"
                    "&plugin-name=snap_jetbrains&plugin-version=26.3.3"
                    f"&ticket_id={quote_plus(str(ticket_no))}")
    ticket_url = ("https://auth.huaweicloud.com/authui/login.html?service="
                  + quote_plus(redirect_url))

    ticket.kind = "browser"
    ticket.platform = "codearts"
    ticket.origin = _CREDENTIAL_ENDPOINT

    # 副路径（PKCE）：本地回调端口 + code_challenge
    verifier, challenge = _pkce_pair()
    jwk = _gen_dpop_jwk()
    server = _CallbackServer()
    has_server = server.start()

    if has_server:
        redirect_uri = f"http://127.0.0.1:{server.port}{_REDIRECT_PATH}"
        params = {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "theme": "2",
            "locale": "zh-cn",
        }
        auth_url = _PORTAL_AUTHORIZE + "?" + "&".join(
            f"{k}={quote_plus(v)}" for k, v in params.items())
        ticket.message = ("在新窗口打开华为云登录页完成登录。登录成功后自动获取"
                          "可续期的凭据（DeepSeek/GLM/openPangu 每日免费额度）；"
                          "若回调被拦截，ticket 轮询仍会兜底拿到 AK/SK。")
    else:
        auth_url = ticket_url
        ticket.message = ("在新窗口打开华为云登录页完成登录（无本地回调，"
                          "凭据不可续期）。")

    ticket.auth_url = auth_url
    ticket.qr_content = auth_url
    ticket.qr_svg = qr_svg(auth_url)

    # 会话私有数据：state 带 ticket_no|verifier|has_server；secret 带 jwk
    ticket.state = f"{ticket_no}|{verifier}|{'1' if has_server else '0'}"
    ticket.code = secret
    ticket.secret = json.dumps({"jwk": jwk})
    _pending["server"] = server if has_server else None


def _parts(ticket: Ticket) -> tuple[str, str, bool, dict | None]:
    """把 state/secret 解回 (ticket_no, verifier, has_server, jwk)。"""
    p = (ticket.state or "").split("|")
    ticket_no = p[0] if p else ""
    verifier = p[1] if len(p) > 1 else ""
    has_server = len(p) > 2 and p[2] == "1"
    jwk = None
    try:
        jwk = json.loads(ticket.secret or "{}").get("jwk")
    except Exception:
        jwk = None
    return ticket_no, verifier, has_server, jwk


def _exchange_code(verifier: str, jwk: dict, code: str, port: int) -> dict:
    """PKCE：code + verifier + DPoP 换 token，返回 {credentials, refresh_token}。"""
    r = requests.post(
        STS_TOKEN_ENDPOINT,
        data={"client_id": CLIENT_ID, "code": code, "code_verifier": verifier,
              "grant_type": "authorization_code",
              "redirect_uri": f"http://127.0.0.1:{port}{_REDIRECT_PATH}"},
        headers={"DPoP": sign_dpop(jwk, STS_TOKEN_ENDPOINT),
                 "Content-Type": "application/x-www-form-urlencoded"},
        timeout=30)
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code != 200 or not (data or {}).get("credentials"):
        raise RuntimeError(f"STS HTTP {r.status_code} {str(data)[:120]}")
    return data


def poll(ticket: Ticket) -> "Document | None":
    ticket_no, verifier, has_server, jwk = _parts(ticket)
    server = _pending.get("server")
    pkce = None

    # 副路径：本地回调收到 code 就先换 PKCE token。
    # ⚠️ poll 是轮询的：没收到 code 时绝不能关服务器，否则真正的回调来了没人接。
    if has_server and server and server.params and server.params.get("code"):
        try:
            pkce = _exchange_code(verifier, jwk, server.params["code"], server.port)
        except Exception:
            pkce = None
        # 收到 code 后才关（code 只能用一次，留着也没意义）
        server.close()
        _pending["server"] = None
    elif has_server and server and server.port:
        # 没收到 code：把实际端口写进 ticket，便于面板/日志显示正确回调地址
        ticket.callback_port = server.port

    # 主路径：ticket 轮询
    try:
        resp = requests.get(
            f"{ticket.origin}/snap-manager/v1/login/ticket",
            params={"ticket_id": ticket_no, "secret": ticket.code},
            headers={"Content-Type": "application/json;charset=UTF-8",
                     "plugin-name": "snap_AIIDE", "plugin-version": "5.2.0"},
            timeout=15)
        data = resp.json() if resp.ok else {}
    except (requests.RequestException, ValueError):
        data = {}
    cred = (data or {}).get("credential") if isinstance(data, dict) else None
    cred = cred if isinstance(cred, dict) else {}

    # 两个来源合并：AK/SK/ST 优先用 ticket，缺失用 PKCE
    pkce_c = (pkce or {}).get("credentials") or {}
    access = cred.get("access") or pkce_c.get("access_key_id") or ""
    st = (cred.get("securitytoken") or cred.get("securityToken")
          or pkce_c.get("security_token") or "")
    sk = cred.get("secret") or pkce_c.get("secret_access_key") or ""
    if not (access and st):
        return None

    # expires_at：PKCE 的 expiration 更准（服务端时间）
    exp_ms = None
    expiration = pkce_c.get("expiration", "")
    if expiration:
        try:
            import datetime as _dt
            exp_ms = int(_dt.datetime.fromisoformat(
                str(expiration).replace("Z", "+00:00")).timestamp() * 1000)
        except (ValueError, TypeError):
            exp_ms = None
    if exp_ms is None:
        raw = str(cred.get("expires_at") or cred.get("expiresAt") or "")
        if raw:
            try:
                import calendar
                exp_ms = calendar.timegm(
                    time.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S")) * 1000
            except (ValueError, OverflowError, OSError):
                exp_ms = None
    expires_raw = expiration or str(cred.get("expires_at") or "")

    # 续期材料：PKCE 产物
    refresh_token = (pkce or {}).get("refresh_token") or ""

    doc = parse_auth({
        "account": {"uid": str(cred.get("user_id") or cred.get("domain_id")
                               or pkce_c.get("user_id") or "codearts-user"),
                    "nickname": cred.get("user_name") or "CodeArts 账号"},
        "auth": {"accessToken": st, "domain": "codearts.huaweicloud.com",
                 "expiresAt": exp_ms,
                 **({"refreshToken": refresh_token} if refresh_token else {})},
    })
    doc.raw.setdefault("channel", "codearts")
    doc.raw["codeartsCredential"] = {
        "access_key_id": access,
        "secret_access_key": sk,
        "security_token": st,
        "expires_at": expires_raw,
        "domain_id": cred.get("domain_id", ""),
        "user_id": cred.get("user_id", ""),
        "user_name": cred.get("user_name", ""),
        # 续期材料：只有 PKCE 路径拿到了才落（半截材料没意义）
        **({"refresh_token": refresh_token} if refresh_token else {}),
        **({"code_verifier": verifier} if (verifier and refresh_token) else {}),
        **({"dpop_private_key_jwk": jwk}
           if (jwk and refresh_token) else {}),
    }
    return doc