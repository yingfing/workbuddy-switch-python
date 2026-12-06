"""探针：能否以用户身份驱动官方智能体（发消息 → 收回复）。

背景：用户目标 = 让官方 WorkBuddy 智能体干活（沙箱可有可无）。
cloud_sessions.py 已通会话 CRUD（azp=console），缺「发消息 + 收回复」。

流程：
  1. 取第一个有 consoleToken 的账号，建一个新会话
  2. GET session 打印沙箱信息（sandboxId / worker URL / token 前缀，
     顺带验证路线 A 直连 envd 的原料是否齐全）
  3. 对新会话试若干「发消息」变体（console/as 与 /v2/user/cloudagent 前缀）
  4. 发送成功后轮询 GET 会话详情，看子智能体是否回复

只读+自建会话，不碰既有会话；删除探针会话收尾。
用法：python3 tools/probe_agent_drive.py
"""
import json
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 2)[0])

from wbspy.store import load_accounts          # noqa: E402
from wbspy.upstream import TIMEOUT             # noqa: E402

import requests                                # noqa: E402

ORIGIN = "https://www.workbuddy.cn"


def pick_doc():
    for d in load_accounts():
        if ((d.raw.get("auth") or {}).get("consoleToken")):
            return d
    return None


def main() -> None:
    doc = pick_doc()
    if doc is None:
        print("没有做过云端授权（短信换 console token）的账号，先授权一个。")
        return
    auth = doc.raw.get("auth") or {}
    tok = auth.get("consoleToken")
    print(f"账号：{doc.label()}  console token 前8位：{(tok or '')[:8]}…")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}",
                      "User-Agent": "wbspy-probe/0.1"})

    def show(tag, r, n=220):
        print(f"── {tag} → {r.status_code}  {(r.text or '')[:n].replace(chr(10), ' ')}")
        try:
            return r.json()
        except ValueError:
            return None

    # 1) 建会话
    r = s.post(f"{ORIGIN}/console/as/conversations/v2",
               json={"name": "wbspy-probe-agent"}, timeout=TIMEOUT)
    data = show("创建会话", r, 300)
    cid = ""
    try:
        cid = ((data.get("data") or {}) if isinstance(data, dict) else {})
        cid = (data.get("data") or {}).get("id") or (data.get("data") or {}).get(
            "conversationId") or ""
    except Exception:
        pass
    if not cid:
        print("拿不到会话 id，中止。")
        return
    print(f"会话 id：{cid}")

    # 2) session 信息（沙箱原料）
    r = s.get(f"{ORIGIN}/console/as/conversations/{cid}/session", timeout=TIMEOUT)
    sess = show("session 详情", r, 400)
    if isinstance(sess, dict):
        d = sess.get("data") or {}
        print(f"   sandboxId={str(d.get('sandboxId') or d.get('sandbox_id') or '—')[:40]}"
              f"  worker={str(d.get('workerUrl') or d.get('worker_url') or '—')[:60]}")

    # 3) 发消息变体
    content = "回复一个字：好"
    variants = [
        ("POST", f"/console/as/conversations/{cid}/messages",
         {"content": content, "role": "user"}),
        ("POST", f"/console/as/conversations/{cid}/messages",
         {"messages": [{"role": "user", "content": content}]}),
        ("POST", f"/v2/user/cloudagent/conversations/{cid}/messages",
         {"content": content}),
        ("POST", f"/console/as/conversations/{cid}/send",
         {"content": content}),
    ]
    sent = False
    for method, path, body in variants:
        try:
            r = s.post(ORIGIN + path, json=body, timeout=TIMEOUT)
        except Exception as exc:
            print(f"── {path} → 异常 {exc!r}")
            continue
        show(path.split('/as/')[-1] if '/as/' in path else path, r)
        if r.status_code < 300:
            sent = True
            break

    # 4) 轮询回复（最多 60s）
    if sent:
        print("发送成功，轮询回复…")
        for _ in range(12):
            time.sleep(5)
            r = s.get(f"{ORIGIN}/console/as/conversations/{cid}", timeout=TIMEOUT)
            try:
                conv = (r.json().get("data") or {})
                msgs = conv.get("messages") or []
                last = msgs[-1] if msgs else {}
                role = last.get("role") or last.get("sender") or "?"
                text = str(last.get("content") or "")[:120]
                print(f"   轮询：{len(msgs)} 条消息，最后一条 [{role}] {text}")
                if role not in ("user", "?"):
                    print("✅ 子智能体回复成功——官方智能体可驱动")
                    break
            except Exception as exc:
                print(f"   轮询异常：{exc!r}")
    else:
        print("❌ 全部发送变体均未成功")

    # 5) 收尾：删探针会话
    r = s.post(f"{ORIGIN}/console/as/conversations/{cid}/delete",
               json={}, timeout=TIMEOUT)
    show("删除探针会话", r, 80)


if __name__ == "__main__":
    main()
