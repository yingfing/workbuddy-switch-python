#!/usr/bin/env python3
"""ACP 智能体驱动探针 —— 完整链路验证。

链路：
  ① GET /console/as/conversations/{id}/session  (Bearer consoleToken) → token + link
  ② GET {link} 建 SSE 长连接（acp-connection-id 客户端自生成）
  ③ POST {link}: initialize → session/new → session/prompt，结果经 SSE 推回

用法：
  python3 tools/probe_acp_drive.py              # 自动取本账号第一个会话
  python3 tools/probe_acp_drive.py <会话id>     # 指定会话
  python3 tools/probe_acp_drive.py <id> "问题"  # 指定会话 + 提问

注意：会真实调用智能体、消耗该账号额度。默认 prompt 极短。
"""
import json
import queue
import sys
import threading
import time
import uuid

import requests

BASE = "https://www.workbuddy.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
ORIGINS = ("agents,workbuddy-mp,workbuddy-app,openapi,workbuddy-deploy")


def pick_account():
    sys.path.insert(0, ".")
    from wbspy.store import load_accounts
    for d in load_accounts():
        auth = (getattr(d, "raw", {}) or {}).get("auth") or {}
        if auth.get("consoleToken"):
            return d
    raise SystemExit("账号池里没有带 consoleToken 的账号，先做短信授权")


def http_headers(ctok):
    return {"Authorization": f"Bearer {ctok}", "User-Agent": UA,
            "Accept": "application/json"}


def list_conversations(ctok, size=20):
    r = requests.get(
        f"{BASE}/console/as/conversations/?type=cloud&page=1&size={size}"
        f"&conversationOrigin={ORIGINS}",
        headers=http_headers(ctok), timeout=30)
    r.raise_for_status()
    return (r.json().get("data") or {}).get("conversations") or []


def get_session_info(ctok, sid):
    r = requests.get(f"{BASE}/console/as/conversations/{sid}/session",
                     headers=http_headers(ctok), timeout=30)
    if r.status_code != 200:
        raise SystemExit(f"/session {r.status_code}: {r.text[:200]}")
    return r.json().get("data") or {}


def acp_headers(stok, cid):
    return {
        "Authorization": f"Bearer {stok}",
        "acp-connection-id": cid,
        "x-teams-mode": "true",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Origin": BASE,
        "Referer": BASE + "/",
        "User-Agent": UA,
    }


def main():
    args = sys.argv[1:]
    prompt_text = args[1] if len(args) > 1 else "只回复两个字：好的"

    doc = pick_account()
    ctok = (doc.raw["auth"])["consoleToken"]
    print(f"账号：{doc.label()}")

    # ① 选会话 + 拿 session JWT
    if args:
        sid = args[0]
    else:
        convs = list_conversations(ctok)
        if not convs:
            raise SystemExit("该账号没有会话，先建一个")
        sid = convs[0]["id"]
    print(f"会话：{sid}")

    info = get_session_info(ctok, sid)
    stok, link = info.get("token"), info.get("link")
    if not (stok and link):
        raise SystemExit("会话信息缺 token/link")
    print(f"ACP ：{link}")
    print(f"cwd ：{info.get('cwd')}")

    # ② 先建 SSE（必须先于 POST）
    cid = str(uuid.uuid4())
    evq = queue.Queue()
    hdr = acp_headers(stok, cid)

    def reader():
        try:
            resp = requests.get(link, headers=hdr, stream=True, timeout=(10, 300))
            evq.put(("http", resp.status_code))
            for line in resp.iter_lines(decode_unicode=True):
                if line and line.startswith("data:"):
                    evq.put(("data", line[5:].strip()))
        except Exception as exc:  # noqa: BLE001
            evq.put(("err", repr(exc)))

    threading.Thread(target=reader, daemon=True).start()
    time.sleep(3)

    def post(obj):
        h = dict(hdr)
        h["x-request-id"] = uuid.uuid4().hex
        return requests.post(link, headers=h, json=obj, timeout=90)

    # ③ initialize
    r = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": 1,
        "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
        "clientInfo": {"name": "wbspy-probe", "version": "0.1"}}})
    print(f"\ninitialize → {r.status_code}")
    time.sleep(2)
    while not evq.empty():
        kind, val = evq.get()
        if kind == "data":
            try:
                caps = (json.loads(val).get("result") or {}).get("agentCapabilities")
                if caps:
                    print("  能力:", json.dumps(caps, ensure_ascii=False)[:300])
            except Exception:  # noqa: BLE001
                pass
        elif kind == "http":
            print(f"  SSE HTTP {val}")
        else:
            print("  ", val)

    # ④ session/new
    sess_id = None
    post({"jsonrpc": "2.0", "id": 2, "method": "session/new",
          "params": {"cwd": info.get("cwd") or "/workspace", "mcpServers": []}})
    time.sleep(4)
    while not evq.empty():
        kind, val = evq.get()
        if kind != "data":
            continue
        try:
            j = json.loads(val)
        except Exception:  # noqa: BLE001
            continue
        p = j.get("params") or {}
        if p.get("sessionId"):
            sess_id = p["sessionId"]
        if j.get("id") == 2 and (j.get("result") or {}).get("sessionId"):
            sess_id = j["result"]["sessionId"]
    if not sess_id:
        raise SystemExit("没拿到 sessionId")
    print(f"sessionId → {sess_id}")

    # ⑤ session/prompt
    print(f"\nprompt: {prompt_text}")
    r = post({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {
        "sessionId": sess_id,
        "prompt": [{"type": "text", "text": prompt_text}]}})
    print(f"→ {r.status_code}\n")

    answer = []
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            kind, val = evq.get(timeout=1)
        except queue.Empty:
            continue
        if kind != "data":
            continue
        try:
            j = json.loads(val)
        except Exception:  # noqa: BLE001
            continue
        if j.get("id") == 3:
            print(f"  ★ 结束: {json.dumps(j.get('result'), ensure_ascii=False)[:200]}")
            break
        if j.get("method") == "session/update":
            u = (j.get("params") or {}).get("update") or {}
            su = u.get("sessionUpdate", "")
            if su == "agent_message_chunk":
                c = u.get("content") or {}
                txt = c.get("text", "") if isinstance(c, dict) else ""
                if txt:
                    answer.append(txt)
                    print(f"  [{su}] {txt[:200]}")
            elif su == "agent_thought_chunk":
                c = u.get("content") or {}
                txt = c.get("text", "") if isinstance(c, dict) else ""
                if txt:
                    print(f"  [thought] {txt[:120]}")
            elif su == "tool_call":
                print(f"  [tool] {u.get('title', '')[:80]}")

    print("\n=== 最终回答 ===")
    print("".join(answer) or "(空)")


if __name__ == "__main__":
    main()
