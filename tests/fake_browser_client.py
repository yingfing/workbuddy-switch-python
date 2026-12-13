#!/usr/bin/env python3
"""测试用假浏览器扩展：用 WebSocket 主动连上网关，按约定回包。

真实扩展（Chrome/Edge MV3）要做的事就是这里几步：连 WS → 发 hello →
收 ``{id, action, params}`` → 执行 → 回 ``{id, ok, result|error}``。
本脚本不碰真浏览器，动作全部用假数据回答，专供中继链路端到端自测。

用法：
  /opt/wbspy-venv/bin/python3 tests/fake_browser_client.py \
      --url ws://127.0.0.1:8080 --key workbuddy --client-id ext-fake-1

  # 只连 30 秒后自动断开（测断线清理）
  ... --client-id ext-fake-2 --duration 30

退出码：0 正常（含到期自动断开）；2 连不上 / 鉴权被拒。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time

try:
    import websockets
except ImportError:                                       # pragma: no cover
    sys.exit("需要 websockets：/opt/wbspy-venv/bin/pip install websockets")


def handle(action: str, params: dict) -> tuple[bool, object, str]:
    """假实现：网关只转发，动作语义在扩展侧——这里给出最小可用回应。"""
    if action == "ping":
        return True, "pong", ""
    if action == "screenshot":
        # 1x1 透明 PNG，够验证 base64 往返
        png = base64.b64encode(bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000a49444154789c6360000002000100" "05fe02fe"
            "dccc59e70000000049454e44ae426082")).decode()
        return True, {"format": params.get("format", "png"),
                      "quality": params.get("quality"),
                      "width": 1, "height": 1, "data": png,
                      "note": "fake client placeholder"}, ""
    if action == "read_dom":
        return True, {"url": "https://example.invalid/fake",
                      "title": "Fake Page",
                      "text": "这是假扩展返回的页面文本。" * 3,
                      "truncated": False}, ""
    if action == "click":
        if params.get("selector"):
            return True, {"clicked": True, "selector": params["selector"]}, ""
        if "x" in params and "y" in params:
            return True, {"clicked": True, "point": [params["x"], params["y"]]}, ""
        return False, None, "click 需要 selector 或 x/y"
    if action == "type":
        if "text" not in params:
            return False, None, "type 需要 text"
        return True, {"typed": len(str(params["text"]))}, ""
    if action == "scroll":
        return True, {"scrollX": params.get("deltaX", 0),
                      "scrollY": params.get("deltaY", 0)}, ""
    if action == "navigate":
        if not params.get("url"):
            return False, None, "navigate 需要 url"
        return True, {"tabId": 1, "url": params["url"]}, ""
    if action == "tabs.list":
        return True, {"tabs": [{"id": 1, "url": "https://example.invalid/",
                                "title": "Fake Page", "active": True}]}, ""
    if action == "tabs.new":
        return True, {"tabId": 2, "url": params.get("url")}, ""
    if action == "tabs.close":
        return True, {"closed": params.get("tabId", 1)}, ""
    if action == "tabs.activate":
        return True, {"active": params.get("tabId", 1)}, ""
    if action == "eval_js":
        return True, {"value": None, "code": params.get("code"),
                      "note": "fake client 不执行真实 JS"}, ""
    if action == "capture_auth":
        return True, {"origin": params.get("origin") or "https://www.workbuddy.cn",
                      "cookies": [{"name": "fake_session", "value": "abc123",
                                   "domain": "workbuddy.cn"}],
                      "localStorage": {"fake_token": "tok-0001"}}, ""
    if action == "boom":
        # 故意失败，测 ok:false 透传
        return False, None, "假扩展：boom 是故意失败的"
    if action == "slow":
        return True, {"slept": params.get("sec", 5)}, ""
    return False, None, f"假扩展不认识的 action：{action}"


async def run(args) -> int:
    headers = {"Authorization": f"Bearer {args.key}"} if args.key else {}
    if args.key:
        url = f"{args.url}?key={args.key}"
    else:
        url = args.url
    banner = f"[fake-ext] 连接 {url} (clientId={args.client_id})"
    print(banner, flush=True)
    try:
        async with websockets.connect(url, additional_headers=headers,
                                      open_timeout=15, ping_interval=None) as ws:
            await ws.send(json.dumps({
                "type": "hello", "clientId": args.client_id,
                "info": {"ua": f"fake-ext/1.0 websockets-{getattr(websockets, '__version__', '?')}",
                         "screen": "1280x720", "tabs": 1},
            }, ensure_ascii=False))
            deadline = time.time() + args.duration if args.duration > 0 else None
            while True:
                timeout = None
                if deadline is not None:
                    timeout = max(0.1, deadline - time.time())
                    if timeout <= 0.1:
                        print("[fake-ext] 到期，主动断开", flush=True)
                        await ws.close()
                        return 0
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                except asyncio.TimeoutError:
                    continue
                except websockets.ConnectionClosed:
                    print("[fake-ext] 服务端关闭了连接", flush=True)
                    return 0
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "welcome":
                    print(f"[fake-ext] 握手成功：{json.dumps(msg, ensure_ascii=False)}",
                          flush=True)
                    continue
                if mtype in ("pong", "ping"):
                    continue
                mid = msg.get("id")
                if not mid:
                    continue
                action = str(msg.get("action") or "")
                params = msg.get("params") or {}
                print(f"[fake-ext] ← 指令 id={mid} action={action} "
                      f"params={json.dumps(params, ensure_ascii=False)}", flush=True)
                if action == "slow":
                    await asyncio.sleep(float(params.get("sec", 5)))
                ok, result, error = handle(action, params)
                reply = {"id": mid, "ok": True, "result": result} if ok \
                    else {"id": mid, "ok": False, "error": error}
                await ws.send(json.dumps(reply, ensure_ascii=False))
                print(f"[fake-ext] → 回包 {json.dumps(reply, ensure_ascii=False)[:180]}",
                      flush=True)
    except Exception as exc:                              # noqa: BLE001
        print(f"[fake-ext] 连接失败：{type(exc).__name__}: {exc}", flush=True)
        return 2


def main() -> int:
    ap = argparse.ArgumentParser(description="测试用假浏览器扩展")
    ap.add_argument("--url", default="ws://127.0.0.1:8080/v1/browser/ws")
    ap.add_argument("--key", default="", help="网关密钥（自动拼 ?key= 并附 Bearer 头）")
    ap.add_argument("--client-id", default="ext-fake-1")
    ap.add_argument("--duration", type=float, default=0,
                    help="连多少秒后自动断开，0 = 一直连")
    return asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
