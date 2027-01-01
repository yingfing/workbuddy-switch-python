"""云端会话客户端（桌面端平权）+ console token 短信授权。

背景（详见 docs/mobile-app-protocol.md §9）：
* `/console/as/conversations/*` 只认 **azp=console** 的 Bearer token；
  桌面端登录文件里的 token（azp=invite）一律 403。
* azp=console token 通过短信验证码换取（`/v2/plugin/login/token`，
  login_method=phone），约 28 天有效，可用 `X-Refresh-Token` 续期
  （wbspy 现有 refresh 端点同一套）。
* 会话 CRUD 与桌面端完全平权：create/get/batch-get/session/delete。

token 存储约定：账号 Document.auth.consoleToken / consoleRefreshToken /
consoleExpiresAt（parse_auth 的 auth 块扩展字段）。
"""
from __future__ import annotations

import json
import time
from typing import Any

import requests

from .upstream import TIMEOUT, UpstreamError

DEFAULT_ORIGIN = "https://www.workbuddy.cn"


# ---------------------------------------------------------------------------
# console token：短信授权 + 续期
# ---------------------------------------------------------------------------

def send_sms(phone: str, origin: str = DEFAULT_ORIGIN,
             http: requests.Session | None = None) -> dict:
    """向手机号下发官方验证码（有效期 300s；频控约 10~30 分钟/号）。"""
    s = http or requests.Session()
    resp = s.post(f"{origin}/v2/plugin/login/send-sms",
                  json={"phone": phone}, timeout=TIMEOUT)
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.ok and data.get("code") in (0, 200, "0", "200"):
        return {"ok": True, "expiresIn": (data.get("data") or {}).get("expires_in", 300)}
    raise UpstreamError(resp.status_code, "upstream_rejected",
                        f"验证码发送失败：{data.get('msg') or resp.text[:120]}")


def exchange_sms_token(phone: str, sms_code: str,
                       origin: str = DEFAULT_ORIGIN,
                       http: requests.Session | None = None) -> dict:
    """验证码换 azp=console token。返回 auth 扩展字段（含过期时间）。"""
    s = http or requests.Session()
    resp = s.post(f"{origin}/v2/plugin/login/token", json={
        "login_method": "phone", "phone": phone, "sms_code": sms_code,
    }, timeout=TIMEOUT)
    try:
        data = resp.json()
    except ValueError:
        raise UpstreamError(resp.status_code, "upstream_rejected",
                            f"换票失败：HTTP {resp.status_code}")
    inner = data.get("data") or {}
    token = inner.get("accessToken") or inner.get("access_token")
    if data.get("code") not in (0, 200, "0", "200") or not token:
        msg = inner.get("msg") or data.get("msg") or resp.text[:120]
        raise UpstreamError(resp.status_code, "upstream_rejected", f"换票失败：{msg}")
    return _auth_fields(inner, refresh_fallback=inner.get("refreshToken")
                        or inner.get("refresh_token") or "")


def _console_fields(doc) -> tuple[str, str, int | None]:
    """从 Document 取 console token 三件套（auth.consoleToken* 扩展字段）。

    捷径：桌面登录 token 本身可能就是 azp=console（实测 QQ 登录直出，
    token_source=enterprise_switch）——此时主凭据 token/refresh_token 直接
    当 console 三件套用，无需短信授权。"""
    auth = (getattr(doc, "raw", None) or {}).get("auth") or {}
    token = auth.get("consoleToken") or ""
    if token:
        return (token, auth.get("consoleRefreshToken") or "",
                auth.get("consoleExpiresAt"))
    if _azp_of(getattr(doc, "token", "")) == "console":
        exp = getattr(doc, "token_expires_at", None)
        return (doc.token, getattr(doc, "refresh_token", "") or
                auth.get("refreshToken") or "", exp)
    return ("", "", None)


def _azp_of(jwt: str) -> str:
    """解 JWT payload 的 azp 声明（不验签，仅本地判定用途）；失败返空。"""
    try:
        import base64
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return str(json.loads(base64.urlsafe_b64decode(payload)).get("azp") or "")
    except Exception:
        return ""


def refresh_console_token(doc, origin: str = DEFAULT_ORIGIN,
                          http: requests.Session | None = None) -> dict:
    """用 consoleRefreshToken 续期（同 wbspy 主凭据的续期端点），并写回 doc。"""
    token, refresh, _ = _console_fields(doc)
    if not refresh:
        raise UpstreamError(401, "credential_required",
                            "该账号尚未做过云端会话授权（短信验证）。")
    s = http or requests.Session()
    resp = s.post(f"{origin}/v2/plugin/auth/token/refresh", json={},
                  headers={"Content-Type": "application/json",
                           "Authorization": f"Bearer {token}",
                           "X-Refresh-Token": refresh}, timeout=TIMEOUT)
    try:
        data = resp.json()
    except ValueError:
        raise UpstreamError(401, "upstream_auth_expired", "console token 续期失败")
    inner = data.get("data") or {}
    token = inner.get("accessToken") or inner.get("access_token")
    if data.get("code") not in (0, 200, "0", "200") or not token:
        raise UpstreamError(401, "upstream_auth_expired", "console token 续期失败")
    fields = _auth_fields(inner, refresh_fallback=refresh)
    apply_console_fields(doc, fields)
    return fields


def apply_console_fields(doc, fields: dict) -> None:
    """把 console token 三件套写回账号 Document（raw.auth + 落盘由调用方管）。"""
    auth = doc.raw.setdefault("auth", {})
    auth.update(fields)


def _auth_fields(inner: dict, refresh_fallback: str = "") -> dict:
    token = inner.get("accessToken") or inner.get("access_token")
    expires_in = inner.get("expiresIn") or inner.get("expires_in") or 0
    return {
        "consoleToken": token,
        "consoleRefreshToken": inner.get("refreshToken")
        or inner.get("refresh_token") or refresh_fallback,
        "consoleExpiresAt": int(time.time() * 1000 + float(expires_in) * 1000)
        if expires_in else None,
    }


# ---------------------------------------------------------------------------
# 会话 CRUD（桌面端平权）
# ---------------------------------------------------------------------------

class CloudConversations:
    """azp=console token 的云端会话客户端。

    doc: 账号 Document（读 console_token / console_refresh_token / uid），
    或直接传 (token, uid)。
    """

    def __init__(self, doc=None, token: str = "", uid: str = "",
                 origin: str = DEFAULT_ORIGIN,
                 http: requests.Session | None = None):
        self.origin = origin.rstrip("/")
        self._doc = doc
        if doc is not None:
            self.token, _, self._expires_at = _console_fields(doc)
            self.uid = getattr(doc, "uid", "") or uid
        else:
            self.token, self.uid, self._expires_at = token, uid, None
        self.http = http or requests.Session()

    # -- 内部 ----------------------------------------------------------------

    def _headers(self) -> dict:
        tok = self.token
        if self._doc is not None and self._expires_at \
                and time.time() * 1000 > self._expires_at:
            refreshed = refresh_console_token(self._doc, self.origin, self.http)
            self.token = tok = refreshed["consoleToken"]
            self._expires_at = refreshed["consoleExpiresAt"]
        return {"Authorization": f"Bearer {tok}", "X-User-Id": self.uid,
                "Accept": "application/json", "Content-Type": "application/json"}

    def _request(self, method: str, path: str, **kw) -> dict:
        resp = self.http.request(method, f"{self.origin}{path}",
                                 headers=self._headers(), timeout=TIMEOUT, **kw)
        try:
            data = resp.json()
        except ValueError:
            raise UpstreamError(resp.status_code, "upstream_transport_error",
                                f"会话接口非 JSON 响应：HTTP {resp.status_code}")
        code = data.get("code")
        if resp.ok and code in (0, 200, "0", "200"):
            return data.get("data") or {}
        raise UpstreamError(resp.status_code, "upstream_access_denied",
                            f"会话接口失败：{data.get('msg') or resp.text[:120]}")

    # -- CRUD ----------------------------------------------------------------

    def get(self, conversation_id: str) -> dict:
        return self._request("GET", f"/console/as/conversations/{conversation_id}")

    def batch_get(self, ids: list[str]) -> dict:
        """批量取会话；返回 {"conversations": [...], "missingIds": [...]}。"""
        ids = [i for i in dict.fromkeys(ids) if i][:100]
        if not ids:
            return {"conversations": [], "missingIds": []}
        return self._request("POST", "/console/as/conversations/batch-get",
                             json={"ids": ids})

    def session(self, conversation_id: str) -> dict:
        """会话的沙箱信息（sandboxId / e2bDataEndpoint / 运行时 token）。"""
        return self._request("GET",
                             f"/console/as/conversations/{conversation_id}/session")

    def create(self, name: str = "new conversation") -> dict:
        return self._request("POST", "/console/as/conversations/v2",
                             json={"name": name})

    def delete(self, conversation_id: str) -> dict:
        return self._request("POST",
                             f"/console/as/conversations/{conversation_id}/delete",
                             json={})
