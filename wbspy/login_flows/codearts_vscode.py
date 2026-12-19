"""华为云 CodeArts VSCode 版登录流程（PKCE+DPoP，见 codearts_vscode.py）。

与旧 codearts-ticket 流程的区别：凭据由 code 回调直接兑换（AK/SK 24h +
refresh_token 长期续期），**续期彻底不需要浏览器**；旧流程的 ticket 重取
仅作降级回退（见 codearts_snap.CodeArtsClient.refresh）。
"""

from __future__ import annotations

from .. import codearts_vscode as cvs
from ..document import parse_auth
from .core import Ticket, qr_svg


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
    code = (ticket.callback or {}).get("code") or ""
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
