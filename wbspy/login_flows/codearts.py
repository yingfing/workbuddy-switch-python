"""华为云 CodeArts：ticket 轮询（对齐 channel-pack runLoginFlow）。"""

from __future__ import annotations

import base64
import secrets
import time
import uuid
from urllib.parse import quote_plus

import requests

from ..document import parse_auth
from .core import Ticket, qr_svg

_CREDENTIAL_ENDPOINT = "https://snap-access.cn-north-4.myhuaweicloud.com"


def _callback_base(ticket: "Ticket | None" = None) -> str:
    """回调基地址：显式环境变量 > 登录请求推导（跟随面板部署）> 空。

    空 = 无法确定面板对外地址（CLI 等），此时退回官方占位符 127.0.0.1:0——
    跳转虽然落空，凭据仍可从 snap-manager 轮询端点取回（历史路径，未实测）。
    """
    import os
    return (os.environ.get("WBSPY_PUBLIC_ORIGIN")
            or (ticket.origin_hint if ticket is not None else "")
            or "").rstrip("/")


def start(channel, ticket: Ticket) -> None:
    # 本地 ticketId + secret，浏览器完成华为云登录后，凭据可从
    # snap-manager 轮询端点取回，无需本地回调服务器。
    #
    # 回调地址必须是**真实可达**的面板 /authorize 端点（state 参数用于
    # deliver_callback 匹配票据）——官方插件占位符 127.0.0.1:0 对浏览器
    # 是死路，登录完成的跳转会失败，导致 ticket 链路断裂（用户实测反馈）。
    #
    # URL 格式对齐官方 snap_jetbrains 插件实测：
    # /doer/login?ticket_id=…&theme=light&version=2&locale=zh-cn&…&fingerprint=base64(完整 URL)
    ticket_no = uuid.uuid4()
    secret = secrets.token_hex(32)
    base = _callback_base(ticket)
    callback = (f"{base}/authorize?state={ticket_no}" if base
                else "http://127.0.0.1:0/authentication")
    login_url = (
        "https://devcloud.cn-north-4.huaweicloud.com/doer/login"
        f"?ticket_id={quote_plus(str(ticket_no))}"
        "&theme=light&version=2&locale=zh-cn"
        "&plugin-name=snap_jetbrains&plugin-version=26.3.3"
        f"&auth_callback_url={quote_plus(callback)}"
        "&IdeaType=jetbrains")
    fingerprint = base64.b64encode(login_url.encode()).decode()
    url = f"{login_url}&fingerprint={quote_plus(fingerprint)}"
    ticket.kind = "browser"
    ticket.platform = "codearts"
    ticket.origin = _CREDENTIAL_ENDPOINT
    ticket.state = str(ticket_no)
    ticket.code = secret
    ticket.auth_url = url
    ticket.qr_content = url
    ticket.qr_svg = qr_svg(url)
    ticket.message = ("在新窗口打开华为云登录页完成登录；登录成功后的跳转"
                      "页面可无视，此处会自动检测到凭据（DeepSeek/GLM/"
                      "openPangu 每日免费额度）")


def poll(ticket: Ticket) -> "Document | None":
    # 官方插件取凭据只带 ticket_id（无 secret，VSCode 插件 fetchAccountInfoByTicketId
    # 逆向证实）；secret 参数保留兼容自造 ticket 的历史路径
    try:
        resp = requests.get(
            f"{ticket.origin}/snap-manager/v1/login/ticket",
            params={"ticket_id": ticket.state},
            headers={"Content-Type": "application/json;charset=UTF-8",
                     "plugin-name": "snap_AIIDE", "plugin-version": "5.2.0"},
            timeout=15)
        data = resp.json() if resp.ok else {}
        if not (data or {}).get("credential") and ticket.code:
            resp = requests.get(
                f"{ticket.origin}/snap-manager/v1/login/ticket",
                params={"ticket_id": ticket.state, "secret": ticket.code},
                headers={"Content-Type": "application/json;charset=UTF-8",
                         "plugin-name": "snap_AIIDE", "plugin-version": "5.2.0"},
                timeout=15)
            data = resp.json() if resp.ok else {}
    except (requests.RequestException, ValueError):
        return None
    cred = (data or {}).get("credential") or {}
    access = cred.get("access") or ""
    st = cred.get("securitytoken") or cred.get("securityToken") or ""
    if not (access and st):
        return None
    expires_raw = str(cred.get("expires_at") or cred.get("expiresAt") or "")
    exp_ms = None
    if expires_raw:
        try:
            # 华为云返回 UTC ISO 串（末尾 Z）；calendar.timegm 按 UTC 换算，
            # 不能用 time.mktime（本地时区）——否则快/慢 8 小时
            import calendar
            exp_ms = calendar.timegm(time.strptime(
                expires_raw[:19], "%Y-%m-%dT%H:%M:%S")) * 1000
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
        "access_key_id": access,
        "secret_access_key": cred.get("secret", ""),
        "security_token": st,
        "expires_at": expires_raw,
        "domain_id": cred.get("domain_id", ""),
        "user_id": cred.get("user_id", ""),
        "user_name": cred.get("user_name", ""),
        # 续期材料（issue #2）：ticket 重取用，security_token 2 小时过期后
        # 可凭 ticket_id+secret 再拉一套新凭据（协议未实测）
        "ticket_id": ticket.state,
        "ticket_secret": ticket.code,
    }
    if getattr(ticket, "callback", None):
        # 华为云登录完成的跳转参数原样留痕——回调链路参数名未逆向，
        # 留着对照官方插件行为（不影响凭据获取主路径）
        doc.raw["codeartsCallback"] = dict(ticket.callback)
    return doc
