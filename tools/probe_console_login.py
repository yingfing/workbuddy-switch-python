"""探针：桌面 token 能否经 /console/client-login 换出 azp=console 权限。

背景（docs/mobile-app-protocol.md §9）：/console/as/* 只认 azp=console 的
Bearer，桌面登录 token（azp=invite）一律 403，目前只能走短信换票。逆向
手机 App（libapp.so AOT 字符串）发现 App 侧存在 `/console/client-login`
端点——疑似「拿现有凭据换 console 会话权限」的官方入口，若可通则短信
授权整条链路可以砍掉。

用法（在有真实账号的部署机上跑）：
    python3 tools/probe_console_login.py [origin]
默认 origin https://www.workbuddy.cn；token 取账号池第一个
api_ready 账号的 Bearer（与网关推理同源，只读探测，不改任何状态）。

逐个尝试已知变体并打印状态码/响应片段；403/404 = 该变体不通，
200 且返回 token 字段 = 短信授权可退役。
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 2)[0])

from wbspy.store import load_accounts          # noqa: E402
from wbspy.upstream import TIMEOUT             # noqa: E402

import requests                                # noqa: E402

VARIANTS = [
    ("GET", "/console/client-login", None),
    ("POST", "/console/client-login", {}),
    ("POST", "/console/client-login", {"token": "__T__"}),
    ("POST", "/console/client-login", {"accessToken": "__T__"}),
    ("POST", "/console/client-login", {"grant_type": "client_login"}),
    ("POST", "/v2/plugin/login/token", {"login_method": "client"}),
]


def main() -> None:
    origin = (sys.argv[1] if len(sys.argv) > 1
              else "https://www.workbuddy.cn").rstrip("/")
    doc = next((d for d in load_accounts() if d.api_ready), None)
    if doc is None:
        print("没有 api_ready 账号，先扫码登录一个。")
        return
    tok = (doc.raw.get("auth") or {}).get("token") or doc.token
    print(f"账号：{doc.label()}  token前8位：{(tok or '')[:8]}…")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}",
                      "User-Agent": "wbspy-probe/0.1"})
    for method, path, body in VARIANTS:
        url = origin + path
        try:
            if method == "GET":
                r = s.get(url, timeout=TIMEOUT)
            else:
                payload = json.loads(json.dumps(body).replace("__T__", tok))
                r = s.post(url, json=payload, timeout=TIMEOUT)
        except Exception as exc:
            print(f"{method} {path} {list((body or {}).keys())} → 异常 {exc!r}")
            continue
        text = (r.text or "")[:180].replace("\n", " ")
        print(f"{method} {path} {list((body or {}).keys())} → {r.status_code}  {text}")


if __name__ == "__main__":
    main()
