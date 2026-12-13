"""豆包云电脑探针（issue 立项：docs/doubao-cloudpc.md）。

前置：本地账号库里有 doubao 账号（wbspy login doubao 扫码所得，web sessionid）。

探测内容（B 面：任务中心 API）：
  ① 用 sessionid 带 Cookie 访问 samantha 任务相关路径形态，枚举存在性
  ② 命中 200 的端点打印响应结构（找 sandbox endpoint / 任务 id 字段）
无账号时打印指引发起扫码登录。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wbspy.store import load_config          # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36")
BASE = "https://www.doubao.com"

# 待枚举的路径形态（真路径以抓包为准；命中 200 即为线索）
CANDIDATES = [
    "/samantha/task/list",
    "/samantha/task/tasks",
    "/samantha/agent/task/list",
    "/samantha/chat/task/list",
    "/alice/task/list",
    "/samantha/task/message/list",
    "/samantha/task/detail",
]


def load_doubao_cookie() -> str | None:
    for acct in (load_config().get("accounts") or []):
        if (acct.get("channel") or "").lower() != "doubao":
            continue
        auth = acct.get("auth") or {}
        tok = auth.get("accessToken") or auth.get("token") or ""
        if tok:
            return f"sessionid={tok}"
        cookie = auth.get("cookie") or ""
        if "sessionid=" in cookie:
            return cookie
    return None


def main() -> int:
    import requests
    cookie = load_doubao_cookie()
    if not cookie:
        print("无 doubao 账号：先运行 `wbspy login doubao` 扫码登录。")
        return 1
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": f"{BASE}/",
                      "Cookie": cookie})
    hits = []
    for path in CANDIDATES:
        try:
            r = s.get(f"{BASE}{path}", params={"aid": "497858",
                                               "device_platform": "web"},
                      timeout=15)
        except requests.RequestException as exc:
            print(f"{path}  → 网络错误 {exc!r}")
            continue
        snippet = r.text[:160].replace("\n", " ")
        print(f"{path}  → HTTP {r.status_code}  {snippet}")
        if r.status_code == 200:
            hits.append(path)
    print(f"\n命中 {len(hits)}/{len(CANDIDATES)}：{hits}")
    print("下一步：手机/网页发起一个云电脑任务抓包，对照 docs/doubao-cloudpc.md §三")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
