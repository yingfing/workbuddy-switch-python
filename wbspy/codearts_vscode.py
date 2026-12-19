"""华为云 CodeArts VSCode 版登录通道：OAuth 2.0 + PKCE + DPoP（零浏览器运行时）。

逆向自官方 vscode-codebot 插件 26.9.101（out/extension.js，见
docs/codearts-vscode-plugin.md）：

1. 浏览器授权一次：
   {portal}/portal/authorize?client_id=vscode-codebot&code_challenge=…(S256)
     &ticket_id=…&auth_callback_url=<面板>/authorize?state=…&port=…
2. code → POST https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens
   （DPoP proof 头，form-urlencoded，grant_type=authorization_code）
   → IAM subject token（x-subject-token）+ refresh_token
3. subject_token → POST https://iam.myhuaweicloud.com/v3.0/OS-CREDENTIAL/securitytokens
   （auth.identity.token.id=x-subject-token，duration 24h）
   → 临时 AK/SK/securitytoken——与 snap IDE 通道（codearts_snap）完全兼容
4. 续期：refresh_token → STS（grant_type=refresh_token）→ 新 subject_token
   → 新 AK/SK。**全程纯 HTTP，浏览器只在首次授权出现。**

零新依赖：DPoP 的 ES256 (P-256 ECDSA) 纯 Python 实现。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import uuid
from urllib.parse import quote_plus, urlparse

import requests

STS_OPEN_LOGIN = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
IAM_TMP_AKSK = "https://iam.myhuaweicloud.com/v3.0/OS-CREDENTIAL/securitytokens"
PORTAL_AUTHORIZE = "https://codearts.huaweicloud.com/portal/authorize"
CLIENT_ID = "vscode-codebot"          # 固定为官方插件名（public client，无 secret）
AUTH_EXPIRATION = 60 * 60 * 24        # 临时 AK/SK 有效期 24h（官方插件常量）
_TIMEOUT = 20

# ---------------------------------------------------------------- PKCE ------


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge S256)。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


# ------------------------------------------------------- P-256 ECDSA --------
# 纯 Python（零依赖）。NIST P-256：y² = x³ - 3x + b (mod p)


_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_A = _P - 3
_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_GX = 0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296
_GY = 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5


def _inv(x: int, m: int = _P) -> int:
    return pow(x, -1, m)


def _ec_add(p1: tuple, p2: tuple) -> tuple:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 + _A) * _inv(2 * y1) % _P
    else:
        lam = (y2 - y1) * _inv((x2 - x1) % _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    return (x3, (lam * (x1 - x3) - y1) % _P)


def _ec_mul(k: int, point: tuple) -> tuple:
    result, addend = None, point
    while k:
        if k & 1:
            result = _ec_add(result, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return result


class DpopKey:
    """DPoP 用的 ES256 (P-256) 密钥对，可序列化进凭据库供续期复用。"""

    def __init__(self, d: int | None = None):
        self.d = d or (secrets.randbelow(_N - 1) + 1)
        pub = _ec_mul(self.d, (_GX, _GY))
        self.x, self.y = pub

    # -- 序列化 ---------------------------------------------------------------

    @property
    def jwk_pub(self) -> dict:
        return {"kty": "EC", "crv": "P-256",
                "x": _b64u(self.x.to_bytes(32, "big")),
                "y": _b64u(self.y.to_bytes(32, "big"))}

    @property
    def priv_jwk(self) -> dict:
        return dict(self.jwk_pub, d=_b64u(self.d.to_bytes(32, "big")))

    @classmethod
    def from_jwk(cls, jwk: dict) -> "DpopKey":
        return cls(int.from_bytes(_b64u_dec(jwk["d"]), "big"))

    # -- 签名 -----------------------------------------------------------------

    def sign(self, data: bytes) -> str:
        """RFC6979 不做严格要求：k 随机即可（验证方只验 r/s 数学正确性）。"""
        z = int.from_bytes(hashlib.sha256(data).digest(), "big") % _N
        while True:
            k = secrets.randbelow(_N - 1) + 1
            rx, _ = _ec_mul(k, (_GX, _GY))
            r = rx % _N
            if r == 0:
                continue
            s = (pow(k, -1, _N) * (z + r * self.d)) % _N
            if s == 0:
                continue
            return _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64u_dec(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------- DPoP ------


def dpop_proof(key: DpopKey, method: str, url: str,
               nonce: str | None = None) -> str:
    """DPoP JWT proof（typ=dpop+jwt, alg=ES256，绑定 method + htu）。"""
    header = dict({"typ": "dpop+jwt", "alg": "ES256"}, jwk=key.jwk_pub)
    payload = {"iat": int(time.time()), "jti": secrets.token_hex(8),
               "htm": method.upper(), "htu": url}
    if nonce:
        payload["nonce"] = nonce
    h = _b64u(json.dumps(header, separators=(",", ":")).encode())
    p = _b64u(json.dumps(payload, separators=(",", ":")).encode())
    return f"{h}.{p}.{key.sign(f'{h}.{p}'.encode())}"


# ------------------------------------------------------------ token 兑换 ----


def authorize_url(callback: str, challenge: str,
                  theme: str = "light", locale: str = "zh-cn") -> str:
    """构造官方 VSCode 插件同款授权页 URL（callback 指向面板 /authorize?state=…）。"""
    parsed = urlparse(callback)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return (
        f"{PORTAL_AUTHORIZE}?theme={quote_plus(theme)}"
        f"&locale={quote_plus(locale)}"
        f"&uri_scheme={quote_plus(CLIENT_ID)}"
        f"&client_id={quote_plus(CLIENT_ID)}"
        f"&port={port}"
        f"&code_challenge={quote_plus(challenge)}"
        "&code_challenge_method=S256"
        f"&ticket_id={quote_plus(str(uuid.uuid4()))}"
        f"&auth_callback_url={quote_plus(callback)}"
        f"&plugin-name={CLIENT_ID}&plugin-version=26.9.101")


def _token_request(key: DpopKey, form: dict) -> dict:
    """POST STS /v1/oauth2/tokens；401 且带 DPoP-Nonce 时按规范重试一次。"""
    body = "&".join(f"{k}={quote_plus(v)}" for k, v in form.items())
    headers = {"DPoP": dpop_proof(key, "POST", STS_OPEN_LOGIN),
               "Content-Type": "application/x-www-form-urlencoded"}
    resp = requests.post(STS_OPEN_LOGIN, data=body, headers=headers,
                         timeout=_TIMEOUT)
    if resp.status_code == 401:
        nonce = resp.headers.get("DPoP-Nonce") or resp.headers.get("dpop-nonce")
        if nonce:
            headers["DPoP"] = dpop_proof(key, "POST", STS_OPEN_LOGIN, nonce)
            resp = requests.post(STS_OPEN_LOGIN, data=body, headers=headers,
                                 timeout=_TIMEOUT)
    if resp.status_code >= 400:
        raise RuntimeError(f"STS token HTTP {resp.status_code}: {resp.text[:140]}")
    out = resp.json() if resp.content else {}
    # x-subject-token 在响应头（华为云 IAM 习惯）；body 兜底
    if resp.headers.get("x-subject-token"):
        out["x-subject-token"] = resp.headers["x-subject-token"]
    return out


def exchange_code(code: str, verifier: str, redirect_uri: str,
                  key: DpopKey | None = None) -> dict:
    """code → {access_token/x-subject-token, refresh_token, expires_in}。"""
    return _token_request(key or DpopKey(), {
        "grant_type": "authorization_code", "client_id": CLIENT_ID,
        "code": code, "code_verifier": verifier, "redirect_uri": redirect_uri})


def refresh_token_request(refresh_token: str, key: DpopKey) -> dict:
    """refresh_token → 新 token（续期主路径，无浏览器）。"""
    return _token_request(key, {
        "grant_type": "refresh_token", "client_id": CLIENT_ID,
        "refresh_token": refresh_token})


def tmp_aksk(subject_token: str) -> dict:
    """subject_token → 临时 AK/SK/securitytoken（24h），兼容 snap 签名通道。"""
    resp = requests.post(IAM_TMP_AKSK, json={"auth": {"identity": {
        "methods": ["token"], "token": {"id": subject_token,
                                        "duration_seconds": AUTH_EXPIRATION}}}},
        headers={"Content-Type": "application/json"}, timeout=_TIMEOUT)
    if resp.status_code >= 400:
        raise RuntimeError(f"IAM securitytokens HTTP {resp.status_code}: "
                           f"{resp.text[:140]}")
    cred = (resp.json().get("credential") or {})
    access = cred.get("access") or ""
    secret = cred.get("secret") or ""
    st = ""
    for item in cred.get("securitytokens") or []:
        st = item.get("id") or ""
        break
    if not (access and secret and st):
        raise RuntimeError(f"IAM securitytokens 响应缺字段：{str(cred)[:120]}")
    return {"access_key_id": access, "secret_access_key": secret,
            "security_token": st}


def full_login(code: str, verifier: str, redirect_uri: str,
               key: DpopKey | None = None) -> dict:
    """code → AK/SK 完整链（登录时调用一次）。返回 codeartsVSCode 凭据结构。"""
    key = key or DpopKey()
    tok = exchange_code(code, verifier, redirect_uri, key)
    subject = tok.get("x-subject-token") or tok.get("access_token") or ""
    if not subject:
        raise RuntimeError(f"STS 响应缺 subject token：{str(tok)[:140]}")
    cred = tmp_aksk(subject)
    return {"access_key_id": cred["access_key_id"],
            "secret_access_key": cred["secret_access_key"],
            "security_token": cred["security_token"],
            "refresh_token": tok.get("refresh_token") or "",
            "dpop_jwk": key.priv_jwk,
            "expires_at": cred.get("expires_at", ""),
            "obtained_at": int(time.time() * 1000)}


def full_refresh(doc) -> dict:
    """refresh_token 续期 → 新 AK/SK。返回 codearts_snap.refresh_ticket 同款 auth 字段。"""
    cred = dict((getattr(doc, "raw", {}) or {}).get("codeartsVSCode") or {})
    rt, jwk = cred.get("refresh_token"), cred.get("dpop_jwk")
    if not (rt and jwk):
        raise RuntimeError("codeartsVSCode 缺 refresh_token/dpop_jwk")
    key = DpopKey.from_jwk(jwk)
    tok = refresh_token_request(rt, key)
    subject = tok.get("x-subject-token") or tok.get("access_token") or ""
    if not subject:
        raise RuntimeError(f"STS refresh 响应缺 subject token：{str(tok)[:140]}")
    fresh = tmp_aksk(subject)
    cred.update({"access_key_id": fresh["access_key_id"],
                 "secret_access_key": fresh["secret_access_key"],
                 "security_token": fresh["security_token"],
                 "obtained_at": int(time.time() * 1000)})
    if tok.get("refresh_token"):        # 某些实现会轮换 refresh_token
        cred["refresh_token"] = tok["refresh_token"]
    cred["refreshed_at"] = int(time.time() * 1000)
    doc.raw["codeartsVSCode"] = cred
    doc.raw.setdefault("auth", {})
    return {"accessToken": fresh["security_token"], "expiresAt": None,
            "refreshToken": cred["refresh_token"]}
