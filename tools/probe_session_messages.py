"""探针 4：App 真实消息通道试探（/api/session/* 家族 + 官方 UA/Referer）。

背景：/console/as/conversations/*/messages 全 404（路径猜错）；App strings
里有 /api/session/messages、/api/session/fork-query 从未试过。/v3/config
报错暴露官方校验 UA——三套头形态逐个试。

只读优先：先 GET 泄露参数名，再 POST 试发消息（内容「回复一个字：好」，
仅当之前建了探针会话时才发）。全程自建临时会话，结束删除。
先决条件：部署机仓库 >= 本提交；账号池有云端授权账号（consoleToken）。
用法：python3 tools/probe_session_messages.py
"""
import json
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 2)[0])

from wbspy.store import load_accounts          # noqa: E402
from wbspy.upstream import TIMEOUT             # noqa: E402

import requests                                # noqa: E402

ORIGIN = "https://www.workbuddy.cn"
OFFICIAL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) WorkBuddy/1.0 Chrome/120 Safari/537.36")

# （方法, 路径模板, body 生成器）；{cid}/{sid} 会话运行时替换
ENDPOINTS = [
    ("GET",  "/api/session/messages?conversationId={cid}", None),
    ("GET",  "/api/session/messages", None),
    ("POST", "/api/session/messages", lambda cid, sid: {"conversationId": cid, "content": "回复一个字：好"}),
    ("POST", "/api/session/messages", lambda cid, sid: {"messages": [{"role": "user", "content": "回复一个字：好"}]}),
    ("POST", "/api/session/fork-query", lambda cid, sid: {"conversationId": cid, "query": "回复一个字：好"}),
    ("GET",  "/api/session/{sid}/messages", None),
    ("POST", "/console/as/conversations/{cid}/messages",
     lambda cid, sid: {"content": "回复一个字：好", "sessionId": sid}),
]


def header_sets(tok):
    base = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/console"}
    return [
        ("官方UA", {**base, "User-Agent": OFFICIAL_UA, "Accept": "application/json"}),
        ("官方UA+SSE", {**base, "User-Agent": OFFICIAL_UA,
                        "Accept": "text/event-stream"}),
        ("裸token", {"Authorization": f"Bearer {tok}"}),
    ]


def main() -> None:
    doc = next((d for d in load_accounts()
                if (d.raw.get("auth") or {}).get("consoleToken")), None)
    if doc is None:
        print("先决条件不满足：无云端授权账号（consoleToken）。先短信授权。")
        return
    tok = doc.raw["auth"]["consoleToken"]
    print(f"账号：{doc.label()}  console token 前8位：{tok[:8]}…")
    s = requests.Session()

    r = s.post(f"{ORIGIN}/console/as/conversations/v2",
               json={"name": "wbspy-probe-msg"}, timeout=TIMEOUT,
               headers={"Authorization": f"Bearer {tok}"})
    data = r.json().get("data") or {}
    cid = data.get("id") or data.get("conversationId") or ""
    if not cid:
        print(f"建会话失败：{r.status_code} {(r.text or '')[:200]}")
        return
    print(f"会话：{cid}")

    sid = ""
    try:
        sess = s.get(f"{ORIGIN}/console/as/conversations/{cid}/session",
                     timeout=TIMEOUT,
                     headers={"Authorization": f"Bearer {tok}"}).json().get("data") or {}
        sid = sess.get("id") or sess.get("sessionId") or ""
        print(f"sessionId：{sid or '—'}")
    except Exception as exc:
        print(f"session 获取异常：{exc!r}")

    for method, tpl, body_fn in ENDPOINTS:
        path = tpl.replace("{cid}", cid).replace("{sid}", sid or "x")
        for hname, headers in header_sets(tok):
            try:
                kw = {"headers": headers, "timeout": 12}
                if body_fn is not None:
                    kw["json"] = body_fn(cid, sid)
                r = getattr(s, method.lower())(ORIGIN + path, **kw)
            except Exception as exc:
                print(f"{method} {path} [{hname}] → 异常 {type(exc).__name__}")
                continue
            print(f"{method} {path} [{hname}] → {r.status_code}  "
                  f"{(r.text or '')[:150].replace(chr(10), ' ')}")
            if r.status_code < 300 and body_fn is not None:
                print("✅ 发送成功！轮询会话详情等回复…")
                for _ in range(10):
                    time.sleep(5)
                    rr = s.get(f"{ORIGIN}/console/as/conversations/{cid}",
                               timeout=TIMEOUT,
                               headers={"Authorization": f"Bearer {tok}"})
                    try:
                        msgs = (rr.json().get("data") or {}).get("messages") or []
                        last = msgs[-1] if msgs else {}
                        role = last.get("role") or last.get("sender") or "?"
                        print(f"   {len(msgs)} 条消息，最后 [{role}] "
                              f"{str(last.get('content') or '')[:100]}")
                        if role not in ("user", "?"):
                            print("✅✅ 子智能体已回复——智能体驱动打通！")
                            break
                    except Exception as exc:
                        print(f"   轮询异常：{exc!r}")
                break

    s.post(f"{ORIGIN}/console/as/conversations/{cid}/delete", json={},
           timeout=TIMEOUT, headers={"Authorization": f"Bearer {tok}"})
    print("探针会话已删除")


if __name__ == "__main__":
    main()
