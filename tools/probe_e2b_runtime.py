"""探针 3：e2b 运行时直连验证（路线 A 的决定性一步）。

背景：probe_agent_drive 证明可建会话且详情含 e2bEndpoint / e2bDataEndpoint
（agentos runtime）。E2B 是开源沙箱协议（envd 标准端点 /healthz、文件、进程），
若 runtime 未魔改，直接用凭据连上即得完整 shell——无需破解消息协议。

流程：
  1. console token 建临时会话 → 取详情里的 e2b 字段（完整 JSON 落盘
     /tmp/wbspy_session_detail.json，之前截断看不全）
  2. 对 e2bEndpoint/e2bDataEndpoint 试 E2B envd 标准端点 + 常见认证头形态
  3. 全只读 GET，不执行任何命令；结束删会话
用法：python3 tools/probe_e2b_runtime.py
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 2)[0])

from wbspy.store import load_accounts          # noqa: E402
from wbspy.upstream import TIMEOUT             # noqa: E402

import requests                                # noqa: E402

ORIGIN = "https://www.workbuddy.cn"
# E2B envd 标准端点（e2b.dev 开源协议）+ 通用健康检查
E2B_PROBES = ["/healthz", "/", "/envd/healthz", "/openapi.json", "/version"]


def main() -> None:
    doc = next((d for d in load_accounts()
                if (d.raw.get("auth") or {}).get("consoleToken")), None)
    if doc is None:
        print("先决条件不满足：无云端授权账号（先短信授权）。")
        return
    tok = doc.raw["auth"]["consoleToken"]
    print(f"账号：{doc.label()}  console token 前8位：{tok[:8]}…")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}"})

    r = s.post(f"{ORIGIN}/console/as/conversations/v2",
               json={"name": "wbspy-probe-e2b"}, timeout=TIMEOUT)
    data = r.json().get("data") or {}
    cid = data.get("id") or data.get("conversationId") or ""
    if not cid:
        print(f"建会话失败：{r.status_code} {(r.text or '')[:200]}")
        return
    print(f"会话：{cid}")

    r = s.get(f"{ORIGIN}/console/as/conversations/{cid}/session", timeout=TIMEOUT)
    detail = r.json()
    with open("/tmp/wbspy_session_detail.json", "w", encoding="utf-8") as f:
        json.dump(detail, f, ensure_ascii=False, indent=2)
    print("会话详情完整 JSON → /tmp/wbspy_session_detail.json（回贴用这个）")

    def walk(obj, keys, out):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if any(kw in k.lower() for kw in keys):
                    out.append((k, str(v)[:120]))
                walk(v, keys, out)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, keys, out)

    fields = []
    walk(detail, ("e2b", "sandbox", "worker", "runtime", "token", "endpoint", "url"), fields)
    print("── 运行时相关字段 ──")
    for k, v in fields[:20]:
        print(f"   {k} = {v}")

    urls = [v for k, v in fields if v.startswith("http")]
    for base in urls[:3]:
        print(f"── 直连 {base[:70]} ──")
        for path in E2B_PROBES:
            for hdr in ("bearer", "x-token", "none"):
                h = {"Authorization": f"Bearer {tok}"} if hdr == "bearer" else (
                    {"X-Access-Token": tok} if hdr == "x-token" else {})
                try:
                    rr = requests.get(base.rstrip("/") + path, headers=h,
                                      timeout=8)
                    print(f"   GET {path} [{hdr}] → {rr.status_code} "
                          f"{(rr.text or '')[:100].replace(chr(10), ' ')}")
                    if rr.status_code == 200:
                        break
                except Exception as exc:
                    print(f"   GET {path} [{hdr}] → 异常 {type(exc).__name__}")
                    break

    s.post(f"{ORIGIN}/console/as/conversations/{cid}/delete", json={},
           timeout=TIMEOUT)
    print("探针会话已删除")


if __name__ == "__main__":
    main()
