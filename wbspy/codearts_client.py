"""CodeArts 客户端：STS 续期 + snap 网关对话/模型目录。

协议照 vendor/channel-pack oauth.ts 与 FreeModelHub codearts 适配器移植：
- 续期：POST https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens
        headers: DPoP (ES256 ieee-p1363 JWS, 每次现签) + form 编码
        body:    client_id / code_verifier / grant_type / refresh_token
        响应:    { credentials: { access_key_id, secret_access_key,
                                 security_token, expiration }, refresh_token }
        ⚠️ refresh_token 一次性，响应里给了新值必须回写。
- 对话：SDK-HMAC-SHA256 全头签名 + x-auth-token=security_token
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import datetime

import requests

from .document import Document

STS_TOKEN_ENDPOINT = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
SNAP = "https://snap-access.cn-north-4.myhuaweicloud.com"
CHAT_BASE = f"{SNAP}/api/v2"
MODEL_BUILTIN = f"{SNAP}/v1/model/builtin"
CLIENT_ID = "codearts-agent"

# 免登录可用的兜底模型（目录拉取失败时用）
FALLBACK_MODELS = [
    {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash"},
    {"id": "glm-5.3-flash", "name": "GLM-5.3 Flash"},
    {"id": "glm-5.3", "name": "GLM-5.3"},
]


# ---------------------------------------------------------------- DPoP
def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _ub64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---- P-256 纯 Python 实现（不依赖 cryptography，Android 上也能跑）----
_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_A = _P - 3
_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_GX = 0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296
_GY = 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5


def _ec_add(pt1, pt2):
    if pt1 is None: return pt2
    if pt2 is None: return pt1
    x1, y1 = pt1; x2, y2 = pt2
    if x1 == x2 and (y1 + y2) % _P == 0: return None
    if pt1 == pt2:
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, _P - 2, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, _P - 2, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _ec_mul(k, pt):
    res = None
    addend = pt
    while k:
        if k & 1:
            res = _ec_add(res, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return res


def _es256_sign(priv: int, msg: bytes) -> bytes:
    """RFC 6979 确定性 k 的 ECDSA P-256 签名，返回 raw r||s（各 32 字节）。"""
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    # RFC 6979: 用 HMAC-SHA256 生成确定性 k
    x = _ec_mul(priv, (_GX, _GY))[0]
    h1 = hashlib.sha256(msg).digest()
    V = b"\x01" * 32
    K = b"\x00" * 32
    K = hmac.new(K, V + b"\x00" + x.to_bytes(32, "big") + z.to_bytes(32, "big"), hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    K = hmac.new(K, V + b"\x01", hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    while True:
        V = hmac.new(K, V, hashlib.sha256).digest()
        k = int.from_bytes(V, "big") % _N
        if k == 0: continue
        R = _ec_mul(k, (_GX, _GY))
        if R is None: continue
        r = R[0] % _N
        if r == 0: continue
        k_inv = pow(k, _N - 2, _N)
        s = (k_inv * (z + r * priv)) % _N
        if s == 0: continue
        # 规范化 s（低 s 值，RFC 6979 要求）
        if s > _N // 2:
            s = _N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def sign_dpop(jwk: dict, htu: str, htm: str = "POST") -> str:
    """DPoP proof JWT（ES256，ieee-p1363 raw r||s）。纯 Python，无外部依赖。"""
    jti = _b64url(os.urandom(16))
    now = int(time.time())
    header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": jwk}
    payload = {"jti": jti, "htm": htm, "htu": htu, "iat": now}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    priv = int.from_bytes(_ub64(jwk["d"]), "big")
    sig = _es256_sign(priv, f"{h}.{p}".encode())
    return f"{h}.{p}.{_b64url(sig)}"


# ---------------------------------------------------------------- HMAC 签名
def _hmac_sha256(key: bytes, msg: str) -> str:
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def sign_snap(method: str, url: str, credential: dict, body: str = "") -> dict:
    """SDK-HMAC-SHA256 全头签名（照 vendor/channel-pack signSnapRequest）。"""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or ""
    path = parsed.path or "/"
    query = parsed.query
    ak = credential.get("access_key_id", "")
    sk = credential.get("secret_access_key", "")
    st = credential.get("security_token", "")

    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body.encode()).hexdigest() if body else hashlib.sha256(b"").hexdigest()

    canonical_headers = (
        f"content-type:application/json;charset=UTF-8\n"
        f"host:{host}\n"
        f"x-auth-token:{st}\n"
        f"x-sdk-date:{amz_date}\n"
    )
    signed_headers = "content-type;host;x-auth-token;x-sdk-date"
    canonical_request = (
        f"{method}\n{path}\n{query}\n{canonical_headers}\n{signed_headers}\n{payload_hash}")
    scope = f"{datestamp}/cn-north-4/snap"
    string_to_sign = (
        f"SDK-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}")
    signature = _hmac_sha256(sk.encode(), string_to_sign)
    return {
        "Content-Type": "application/json;charset=UTF-8",
        "X-Sdk-Date": amz_date,
        "Authorization": (
            f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={signed_headers}, Signature={signature}"),
        "X-Auth-Token": st,
    }


class CodeartsError(Exception):
    pass


class CodeartsClient:
    """CodeArts：STS 续期 + snap 网关调用。"""

    def __init__(self, doc: Document):
        self.doc = doc
        self.cred = dict(doc.raw.get("codeartsCredential") or {})

    # -- 续期 ------------------------------------------------------------
    def refresh(self) -> dict:
        """用 refresh_token 换新凭据，返回可合并进 auth 的新值。"""
        rt = self.cred.get("refresh_token") or ""
        cv = self.cred.get("code_verifier") or ""
        jwk = self.cred.get("dpop_private_key_jwk") or {}
        if not (rt and cv and jwk):
            raise CodeartsError("凭据缺 refresh_token/code_verifier/dpop_jwk，需重新登录")
        r = requests.post(
            STS_TOKEN_ENDPOINT,
            data={"client_id": CLIENT_ID, "code_verifier": cv,
                  "grant_type": "refresh_token", "refresh_token": rt},
            headers={"DPoP": sign_dpop(jwk, STS_TOKEN_ENDPOINT),
                     "Content-Type": "application/x-www-form-urlencoded"},
            timeout=30)
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.status_code != 200 or not (data or {}).get("credentials"):
            msg = json.dumps(data, ensure_ascii=False)[:160] if data else r.text[:160]
            raise CodeartsError(f"STS 续期失败 HTTP {r.status_code} {msg}")
        c = data["credentials"]
        new_rt = data.get("refresh_token") or rt
        exp_ms = self._parse_expiration(c.get("expiration"))
        # 回写凭据（STS 会轮换 RT，不回写下次续不了）
        self.cred.update({
            "access_key_id": c["access_key_id"],
            "secret_access_key": c.get("secret_access_key", ""),
            "security_token": c["security_token"],
            "refresh_token": new_rt,
            "expires_at": c.get("expiration", ""),
        })
        self.doc.raw["codeartsCredential"] = self.cred
        return {"accessToken": c["security_token"],
                "refreshToken": new_rt,
                "expiresAt": exp_ms}

    @staticmethod
    def _parse_expiration(exp: str) -> int | None:
        if not exp:
            return None
        try:
            return int(datetime.datetime.fromisoformat(
                exp.replace("Z", "+00:00")).timestamp() * 1000)
        except (ValueError, TypeError):
            return None

    # -- 模型目录 --------------------------------------------------------
    def models(self) -> list[dict]:
        try:
            r = requests.get(MODEL_BUILTIN, headers=sign_snap("GET", MODEL_BUILTIN, self.cred),
                             timeout=20)
            data = r.json().get("data") or {}
            rows = data.get("models") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not rows:
                return self._fallback()
            out = []
            for m in rows:
                mid = m.get("model_id") or m.get("id") or m.get("name")
                if not mid:
                    continue
                out.append({"id": mid,
                            "name": m.get("model_name") or m.get("display_name") or mid,
                            "contextWindow": m.get("context_window") or 128000,
                            "maxOutputTokens": m.get("max_output_tokens") or 8192,
                            "vision": bool(m.get("support_vision"))})
            return out or self._fallback()
        except Exception:
            return self._fallback()

    @staticmethod
    def _fallback() -> list[dict]:
        return [dict(m) for m in FALLBACK_MODELS]

    # -- 对话 ------------------------------------------------------------
    def chat(self, body: dict) -> dict:
        model = body.get("model") or "deepseek-v4.1-flash"
        payload = {
            "model_id": model,
            "messages": self._convert_messages(body.get("messages") or []),
            "stream": False,
            "max_tokens": body.get("max_tokens") or 4096,
        }
        if body.get("temperature") is not None:
            payload["temperature"] = body["temperature"]
        if body.get("top_p") is not None:
            payload["top_p"] = body["top_p"]
        text = json.dumps(payload, ensure_ascii=False)
        url = f"{CHAT_BASE}/chat/completions"
        r = requests.post(url, data=text,
                          headers=sign_snap("POST", url, self.cred, text),
                          timeout=300)
        try:
            data = r.json()
        except ValueError:
            raise CodeartsError(f"HTTP {r.status_code} 非 JSON 响应")
        if r.status_code != 200:
            raise CodeartsError(f"HTTP {r.status_code} {json.dumps(data, ensure_ascii=False)[:200]}")
        return self._to_openai(data, model)

    @staticmethod
    def _convert_messages(msgs: list[dict]) -> list[dict]:
        out = []
        for m in msgs:
            role = m.get("role") or "user"
            content = m.get("content")
            if isinstance(content, list):          # 多模态 → 纯文本
                parts = [c.get("text", "") for c in content if isinstance(c, dict)]
                content = "\n".join(p for p in parts if p)
            if role == "system":
                out.append({"role": "system", "content": str(content)})
            elif role == "assistant":
                out.append({"role": "assistant", "content": str(content)})
            else:
                out.append({"role": "user", "content": str(content)})
        return out

    @staticmethod
    def _to_openai(data: dict, model: str) -> dict:
        """snap 响应 → OpenAI 兼容格式。"""
        choices = data.get("choices") or []
        text = ""
        reasoning = ""
        finish = "stop"
        if choices:
            c0 = choices[0] if isinstance(choices[0], dict) else {}
            msg = c0.get("message") or {}
            text = msg.get("content") or c0.get("content") or ""
            reasoning = msg.get("reasoning_content") or c0.get("reasoning_content") or ""
            finish = c0.get("finish_reason") or "stop"
        if not text and isinstance(data.get("output"), dict):
            text = data["output"].get("text", "")
        if not text and isinstance(data.get("content"), list):
            text = "\n".join(
                c.get("text", "") for c in data["content"] if isinstance(c, dict))
        usage = data.get("usage") or {}
        out = {
            "id": data.get("id") or f"chatcmpl-{int(time.time()*1000)}",
            "object": "chat.completion",
            "created": data.get("created") or int(time.time()),
            "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": text},
                         "finish_reason": finish}],
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            },
        }
        if reasoning:
            out["choices"][0]["message"]["reasoning_content"] = reasoning
        return out
