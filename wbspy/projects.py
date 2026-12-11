"""WorkBuddy 项目（Genie 项目）接口封装。

白盒逆向来源：docs/protocols/projects-api.md。要点：

- 项目只是分组容器，真正干活仍走 ACP（wbspy/acp_agent.py）
- 项目下的会话列表是**子资源**：
      GET /console/as/projects/{projectId}/conversations?page=&size=
  字段名是 conversationId / title，不是 id / name
- 项目下新建会话用**下划线**参数 project_id，不是 projectId
- 项目页在官网是 iframe 嵌 Genie，用 /console/as/genie/embed-token 取短期票
"""
from __future__ import annotations

import time
from typing import Any

import requests

BASE = "https://www.workbuddy.cn"
CONSOLE = "/console/as"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")


class ProjectError(RuntimeError):
    """项目接口调用失败。"""

    def __init__(self, op: str, detail: str, status: int = 502):
        super().__init__(f"{op}: {detail}")
        self.op, self.status = op, status


def _headers(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}",
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": BASE,
            "Referer": BASE + "/"}


def _unwrap(resp: requests.Response, op: str) -> Any:
    """统一解包 {code,msg,data}，异常统一抛 ProjectError。"""
    if resp.status_code == 401:
        raise ProjectError(op, "consoleToken 失效或无项目权限", 401)
    if resp.status_code == 403:
        raise ProjectError(op, "access_denied（该项目可能未 join 或无权限）", 403)
    if resp.status_code >= 400:
        raise ProjectError(op, f"HTTP {resp.status_code}: {resp.text[:200]}",
                           resp.status_code if resp.status_code < 600 else 502)
    try:
        body = resp.json()
    except ValueError:
        raise ProjectError(op, f"响应不是 JSON: {resp.text[:200]}")
    if isinstance(body, dict) and body.get("code") not in (None, 0):
        raise ProjectError(op, f"code={body.get('code')} {body.get('msg')}")
    return body.get("data") if isinstance(body, dict) else body


class ProjectClient:
    """项目接口客户端。一条账号一个实例即可。"""

    def __init__(self, token: str, http: requests.Session | None = None):
        if not token:
            raise ProjectError("init", "缺少 consoleToken", 401)
        self.tok = token
        self.http = http or requests.Session()

    # -- 项目 ---------------------------------------------------------------
    def list(self, page: int = 1, size: int = 50) -> dict:
        """项目列表。返回 {items, page, size, total}。"""
        r = self.http.get(f"{BASE}{CONSOLE}/projects",
                          params={"page": page, "size": size},
                          headers=_headers(self.tok), timeout=25)
        data = _unwrap(r, "list_projects") or {}
        items = data.get("items") or []
        # 归一化：补 id 别名，前端统一用 id
        for p in items:
            p.setdefault("id", p.get("projectId"))
        return {"items": items, "page": data.get("page", page),
                "size": data.get("size", size), "total": data.get("total", len(items))}

    def get(self, project_id: str) -> dict:
        r = self.http.get(f"{BASE}{CONSOLE}/projects/{project_id}",
                          headers=_headers(self.tok), timeout=25)
        return _unwrap(r, "get_project") or {}

    # -- 项目下的会话 -------------------------------------------------------
    def conversations(self, project_id: str, page: int = 1, size: int = 20,
                      order: str = "desc", order_by: str = "updatedAt") -> dict:
        """项目下的会话列表。

        ★ 这是子资源路径，不是 /conversations?projectId=。
        返回字段为 conversationId/title（不是 id/name），此处补别名。
        """
        r = self.http.get(
            f"{BASE}{CONSOLE}/projects/{project_id}/conversations",
            params={"page": page, "size": size,
                    "order": order, "orderBy": order_by},
            headers=_headers(self.tok), timeout=25)
        data = _unwrap(r, "list_project_conversations") or {}
        items = data.get("items") or []
        for c in items:
            c.setdefault("id", c.get("conversationId"))
            c.setdefault("name", c.get("title"))
            c["projectId"] = project_id
        return {"items": items, "page": data.get("page", page),
                "size": data.get("size", size), "total": data.get("total", len(items))}

    def create_conversation(self, project_id: str, prompt: str,
                            model: str = "deepseek-r1") -> dict:
        """在项目下建会话。

        ★ 参数名是 project_id（下划线），传 projectId 会被静默忽略。
        ★ 路径必须以 / 结尾（/conversations/），否则落到别处。
        """
        r = self.http.post(
            f"{BASE}{CONSOLE}/conversations/",
            json={"prompt": prompt[:100], "project_id": project_id,
                  "model": model},
            headers=_headers(self.tok), timeout=30)
        return _unwrap(r, "create_project_conversation") or {}

    def delete_conversation(self, conversation_id: str) -> bool:
        """删除会话。端点不固定，逐个试（网页端在部分环境用 batch 或软删）。"""
        for method, url in (
            ("DELETE", f"{BASE}{CONSOLE}/conversations/{conversation_id}"),
            ("POST", f"{BASE}{CONSOLE}/conversations/{conversation_id}/archive"),
        ):
            try:
                r = self.http.request(method, url, headers=_headers(self.tok),
                                      timeout=20)
                if r.status_code < 400:
                    return True
            except requests.RequestException:
                continue
        return False

    # -- embed 票据 ---------------------------------------------------------
    def embed_token(self) -> dict:
        """取 Genie 嵌入票（短期，供 iframe/前端用，不含长期凭据）。"""
        r = self.http.get(f"{BASE}{CONSOLE}/genie/embed-token",
                          headers=_headers(self.tok), timeout=20)
        data = _unwrap(r, "embed_token") or {}
        exp = data.get("expiresAt")
        return {"token": data.get("token"), "uid": data.get("uid"),
                "expiresAt": exp,
                "expiresIn": (int(exp - time.time()) if isinstance(exp, (int, float))
                              else None)}
