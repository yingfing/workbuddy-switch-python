"""华为云 CodeArts VSCode 版登录流程（PKCE+DPoP，见 codearts_vscode.py）。

与旧 codearts-ticket 流程的区别：凭据由 code 回调直接兑换（AK/SK 24h +
refresh_token 长期续期），**续期彻底不需要浏览器**；旧流程的 ticket 重取
仅作降级回退（见 codearts_snap.CodeArtsClient.refresh）。
"""

from __future__ import annotations

from .. import codearts_vscode as cvs
from ..document import parse_auth
from .core import Ticket, qr_svg


def _legacy_secret_doc(ticket: "Ticket") -> "Document | None":
    """官方 legacy secret 路径：portal 绑定后凭据可从 snap-manager
    ticket 端点取回（ticket_id 取自 redirect 参数，与面板 state 无关）。"""
    import calendar
    import json as _json
    import time as _time
    from urllib.parse import urlparse, parse_qs
    from .codearts_snap import SNAP as _SNAP
    redirect = (ticket.callback or {}).get("redirect") or ""
    q = parse_qs(urlparse(redirect).query)
    portal_tid = (q.get("ticket_id") or [""])[0]
    secret = (ticket.callback or {}).get("secret") or ""
    if not (portal_tid and secret):
        return None
    import requests as _rq
    try:
        resp = _rq.get(f"{_SNAP}/snap-manager/v1/login/ticket",
                       params={"ticket_id": portal_tid, "secret": secret},
                       headers={"Content-Type": "application/json;charset=UTF-8",
                                "plugin-name": "vscode-codebot",
                                "plugin-version": "26.9.101"}, timeout=15)
        data = resp.json() if resp.ok else {}
    except (_rq.RequestException, ValueError):
        return None
    cred = (data or {}).get("credential") or {}
    st = cred.get("securitytoken") or cred.get("securityToken") or ""
    if not (cred.get("access") and st):
        return None
    exp_raw = str(cred.get("expires_at") or "")
    try:
        exp_ms = calendar.timegm(_time.strptime(exp_raw[:19],
                                                "%Y-%m-%dT%H:%M:%S")) * 1000
    except (ValueError, OverflowError, OSError):
        exp_ms = None
    doc = parse_auth({
        "account": {"uid": str(cred.get("user_id") or cred.get("domain_id")
                               or "codearts-user"),
                    "nickname": cred.get("user_name") or "CodeArts 账号"},
        "auth": {"accessToken": st, "domain": "codearts.huaweicloud.com",
                 "expiresAt": exp_ms},
    })
    doc.raw.setdefault("channel", "codearts")
    doc.raw["codeartsCredential"] = {
        "access_key_id": cred["access"], "secret_access_key": cred.get("secret", ""),
        "security_token": st, "expires_at": exp_raw,
        "domain_id": cred.get("domain_id", ""), "user_id": cred.get("user_id", ""),
        "user_name": cred.get("user_name", ""),
        "ticket_id": portal_tid, "ticket_secret": secret,
    }
    return doc


def _callback_base(ticket: "Ticket | None" = None) -> str:
    import os
    return (os.environ.get("WBSPY_PUBLIC_ORIGIN")
            or (ticket.origin_hint if ticket is not None else "")
            or "").rstrip("/")


def start(channel, ticket: Ticket) -> None:
    base = _callback_base(ticket)
    state = ticket.state or ticket.id
    # 回调必须是真实可达的面板 /authorize（state 由 deliver_callback 匹配）
    callback = (f"{base}/authorize?state={state}" if base
                else "http://127.0.0.1:0/authorize")
    verifier, challenge = cvs.pkce_pair()
    url = cvs.authorize_url(callback, challenge)
    ticket.kind = "browser"
    ticket.platform = "codearts"
    ticket.origin = cvs.STS_OPEN_LOGIN
    ticket.state = state
    ticket.secret = verifier                      # PKCE verifier（兑 code 用一次）
    ticket.code = url                             # 完整授权 URL（日志/对照用）
    ticket.auth_url = url
    ticket.qr_content = url
    ticket.qr_svg = qr_svg(url)
    ticket.message = ("在新窗口打开华为云授权页完成登录（只需一次）；之后凭据"
                      "由 refresh_token 自动续期，不再需要浏览器"
                      "（DeepSeek/GLM/openPangu 每日免费额度）")


def poll(ticket: Ticket) -> "Document | None":
    cb = ticket.callback or {}
    code = cb.get("code") or ""
    if not code and cb.get("secret"):
        return _legacy_secret_doc(ticket)
    if not code:
        return None
    base = _callback_base(ticket)
    redirect_uri = (f"{base}/authorize?state={ticket.state}" if base
                    else "http://127.0.0.1:0/authorize")
    try:
        vscode_cred = cvs.full_login(code, ticket.secret, redirect_uri)
    except RuntimeError as exc:
        ticket.error = f"CodeArts 凭据兑换失败：{exc}"
        return None
    doc = parse_auth({
        "account": {"uid": "codearts-vscode-user", "nickname": "CodeArts (VSCode)"},
        "auth": {"accessToken": vscode_cred["security_token"],
                 "refreshToken": vscode_cred.get("refresh_token") or "",
                 "domain": "codearts.huaweicloud.com",
                 "expiresAt": int((vscode_cred.get("obtained_at") or 0)
                                  + 24 * 3600 * 1000)},
    })
    doc.raw.setdefault("channel", "codearts")
    doc.raw["codeartsCredential"] = {          # snap IDE 签到通道直接复用
        "access_key_id": vscode_cred["access_key_id"],
        "secret_access_key": vscode_cred["secret_access_key"],
        "security_token": vscode_cred["security_token"],
        "expires_at": vscode_cred.get("expires_at", ""),
        "ticket_id": "", "ticket_secret": "",   # 无 ticket 材料（续期走 VSCode）
    }
    doc.raw["codeartsVSCode"] = {
        "refresh_token": vscode_cred["refresh_token"],
        "dpop_jwk": vscode_cred["dpop_jwk"],
        "obtained_at": vscode_cred["obtained_at"],
    }
    return doc
