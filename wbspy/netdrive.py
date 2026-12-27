"""WorkBuddy 云盘（NetDrive）协议级客户端。

逆向依据：docs/protocols/console-api.md §四（/console/as/netdrive/*），
鉴权与云端会话一致——azp=console 的 Bearer token（cloud_sessions.CloudConversations
同款三件套 + 自动续期）。

⚠️ 协议状态：端点清单来自抓包（端点名确定），**请求/响应形状未逐一实测**——
upload-to-drive 的分片协议 findings.md 明确列为未解决项。本模块按最可能的
形状实现并对错误形态给出可诊断的 UpstreamError；离线测试只锁定 URL/鉴权/
错误传播，不锁定猜测的请求体。真机联调后按实测结果修订。
"""

from __future__ import annotations

import base64
import time

import requests

from .cloud_sessions import (CloudConversations, UpstreamError, _console_fields,
                             refresh_console_token)

TIMEOUT = 30

TOKEN_TTL_S = 30 * 60          # access-token 客户端缓存 30 分钟（保守值）


class NetDriveClient(CloudConversations):
    """WorkBuddy 云盘客户端：令牌获取、上传、分享。

    继承 CloudConversations 的 token 三件套管理与自动续期——云盘端点同在
    /console/as/* 下，鉴权形态一致（docs/protocols/console-api.md §七）。
    """

    # -- 内部 ----------------------------------------------------------------

    def _raw(self, method: str, path: str, **kw) -> dict:
        """不走 CloudConversations 的 {code,data} 信封解析——云盘端点响应
        形状未实测，返回完整 JSON 便于联调对照。HTTP 错误仍抛 UpstreamError。"""
        resp = self.http.request(method, f"{self.origin}{path}",
                                 headers=self._headers(), timeout=TIMEOUT, **kw)
        try:
            return resp.json() or {}
        except ValueError:
            raise UpstreamError(resp.status_code, "upstream_transport_error",
                                f"云盘接口非 JSON 响应：HTTP {resp.status_code} "
                                f"{resp.text[:120]}")

    # -- 云盘访问令牌 ---------------------------------------------------------

    def drive_token(self, force: bool = False) -> str:
        """GET /console/as/netdrive/access-token → 云盘访问令牌（带进程内缓存）。

        令牌用于后续直连云盘存储面（ analogous tdrive 的 q-ak 票据），
        具体字段名真机联调后确认；这里宽容取 accessToken/token/data 之一。
        """
        cache = getattr(self, "_nd_token_cache", None)
        if not force and cache and cache[0] > time.time():
            return cache[1]
        tok = self._raw("GET", "/console/as/netdrive/access-token")
        value = (tok.get("accessToken") or tok.get("token")
                 or tok.get("data") or "")
        if isinstance(value, dict):
            value = value.get("accessToken") or value.get("token") or ""
        value = str(value)
        if not value:
            raise UpstreamError(502, "upstream_error",
                                f"云盘令牌响应无 accessToken 字段：{str(tok)[:200]}")
        self._nd_token_cache = (time.time() + TOKEN_TTL_S, value)
        return value

    def enterprise_info(self) -> dict:
        """GET /console/as/netdrive/enterprise-info → 企业空间信息。"""
        return self._raw("GET", "/console/as/netdrive/enterprise-info")

    # -- 上传 -----------------------------------------------------------------

    def upload_file(self, name: str, data: bytes, parent_id: str = "") -> dict:
        """POST /console/as/netdrive/upload-to-drive。

        请求形状（未实测，宽容实现）：JSON
        ``{fileName, parentId, contentBase64}``。服务端若要求分片/预签名
        （findings §115 未解决项），会以错误码返回——这里把响应原文带进
        异常，方便真机联调时对照修订。
        """
        body = {
            "fileName": name,
            "contentBase64": base64.b64encode(data).decode(),
        }
        if parent_id:
            body["parentId"] = parent_id
        return self._raw("POST", "/console/as/netdrive/upload-to-drive",
                         json=body)

    # -- 分享与跳转 -----------------------------------------------------------

    def share(self, file_id: str, **opts) -> dict:
        """POST /console/as/netdrive/share → 分享链接。"""
        return self._raw("POST", "/console/as/netdrive/share",
                         json={"fileId": file_id, **opts})

    def jump_code(self, target: str) -> dict:
        """POST /console/as/netdrive/issue-jump-code → 客户端跳转码。"""
        return self._raw("POST", "/console/as/netdrive/issue-jump-code",
                         json={"target": target})


def netdrive_client(doc=None, token: str = "", uid: str = "",
                    origin: str = "https://www.workbuddy.cn") -> NetDriveClient:
    """便捷构造：传账号 Document 或 (token, uid)。无 console token 抛 428 语义错误。"""
    if doc is not None:
        tok, _, _ = _console_fields(doc)
        if not tok:
            raise UpstreamError(428, "console_token_required",
                                "该账号尚未完成云端授权（无 consoleToken）")
    return NetDriveClient(doc=doc, token=token, uid=uid, origin=origin)
