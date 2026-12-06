"""探针：console token（短信换的 azp=console 票）能否覆盖推理面。

背景：桌面扫码登录发 azp=invite 票（推理用），短信发 azp=console 票
（会话用）。若 console 票也能打 /v2/* 推理面端点，则扫码登录可退役，
整个体系只剩一次短信授权（28 天自动续期）= 真正的「登录一次」。

逐个打推理链的轻量端点（模型目录/成长任务/积分），200 = 覆盖，
401/403 = azp 隔离确实存在。只读探测，不耗积分。
用法：python3 tools/probe_console_as_infer.py
"""
import sys

sys.path.insert(0, __file__.rsplit("/", 2)[0])

from wbspy.store import load_accounts          # noqa: E402
from wbspy.upstream import TIMEOUT             # noqa: E402

import requests                                # noqa: E402

ORIGIN = "https://www.workbuddy.cn"

# 推理客户端实际使用的轻量 GET 端点（upstream.py 模型目录/任务/积分链路）
ENDPOINTS = [
    "/v2/enterprises/personal/models",
    "/v3/config",
    "/v2/activity/growth/tasks",
]


def main() -> None:
    doc = next((d for d in load_accounts()
                if (d.raw.get("auth") or {}).get("consoleToken")), None)
    if doc is None:
        print("没有做过云端授权的账号，先短信授权一个。")
        return
    tok = doc.raw["auth"]["consoleToken"]
    print(f"账号：{doc.label()}  console token 前8位：{tok[:8]}…")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}",
                      "User-Agent": "wbspy-probe/0.1"})
    ok = 0
    for ep in ENDPOINTS:
        try:
            r = s.get(ORIGIN + ep, timeout=TIMEOUT)
        except Exception as exc:
            print(f"GET {ep} → 异常 {exc!r}")
            continue
        body = (r.text or "")[:150].replace("\n", " ")
        print(f"GET {ep} → {r.status_code}  {body}")
        ok += r.status_code < 300
    print()
    if ok == len(ENDPOINTS):
        print("✅ console 票全覆盖推理面 → 扫码登录可退役，砍成一次登录")
    elif ok:
        print(f"⚠️ 部分覆盖（{ok}/{len(ENDPOINTS)}）→ 需逐端点确认")
    else:
        print("❌ 推理面拒绝 console 票 → azp 隔离是双向的，两次登录保留")


if __name__ == "__main__":
    main()
