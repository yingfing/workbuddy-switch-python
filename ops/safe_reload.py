#!/usr/bin/env python3
"""安全发布：改完代码先起子进程验证，通过了才换主进程。

流程：
  1. 语法检查（ast.parse 全部改动文件）
  2. 在 8082 起一个子进程（独立进程，独立端口）
  3. 等子进程 healthz/关键接口通过
  4. 通过 → 重启主进程（8080）；失败 → 杀掉子进程，主进程一动不动
  5. 输出子进程日志尾部，便于排查

用法：
  python3 ops/safe_reload.py                 # 完整流程
  python3 ops/safe_reload.py --probe-only    # 只起子进程试水，不碰主进程
  python3 ops/safe_reload.py --check "path"  # 子进程起来后额外验证某接口
"""
import argparse
import ast
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = "/opt/wbspy"
PY = "/opt/wbspy-venv/bin/python3"
WBPY = "/opt/wbspy-venv/bin/wbspy"
MAIN_PORT = 8080
CHILD_PORT = 8082
LOG = "/opt/wbspy/tmp/child-probe.log"

CHECK_FILES = ["wbspy/gateway.py", "wbspy/acp_agent.py"]


def log(msg):
    print(f"[safe_reload] {msg}", flush=True)


def syntax_check():
    bad = []
    for rel in CHECK_FILES:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                ast.parse(f.read())
        except SyntaxError as e:
            bad.append(f"{rel}: 第 {e.lineno} 行 {e.msg}")
        except Exception as e:  # noqa: BLE001
            bad.append(f"{rel}: {e}")
    # 整包 import 一次，抓运行时导入错误
    r = subprocess.run([PY, "-c", "import wbspy.gateway, wbspy.acp_agent"],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        bad.append("import 失败：\n" + (r.stderr or "")[-1500:])
    return bad


def port_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_http(url, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                if r.status == 200:
                    return True, None
        except Exception as e:  # noqa: BLE001
            last = str(e)
        time.sleep(1.5)
    return False, locals().get("last", "超时")


def start_child():
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    f = open(LOG, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [WBPY, "web", "--host", "127.0.0.1", "--port", str(CHILD_PORT),
         "--allow-insecure"],
        cwd=ROOT, stdout=f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, f


def stop_child(proc):
    if not proc:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe-only", action="store_true", help="只试水，不重启主进程")
    ap.add_argument("--check", action="append", default=[],
                    help="额外验证的接口路径，可多次给")
    args = ap.parse_args()

    log("1/4 语法与导入检查…")
    bad = syntax_check()
    if bad:
        log("✗ 检查未通过，主进程未改动：")
        for b in bad:
            print("   " + b)
        return 2
    log("✓ 语法与导入正常")

    if not port_free(CHILD_PORT):
        log(f"✗ 端口 {CHILD_PORT} 被占用，放弃（可能有上次残留子进程）")
        return 3

    log(f"2/4 在 {CHILD_PORT} 起子进程试水…")
    proc, _f = start_child()
    ok = False
    try:
        ok, err = wait_http(f"http://127.0.0.1:{CHILD_PORT}/healthz", timeout=45)
        if not ok:
            log(f"✗ 子进程起不来：{err}")
        else:
            log("✓ 子进程 healthz 200")
            for path in args.check:
                url = f"http://127.0.0.1:{CHILD_PORT}{path}"
                p_ok, p_err = wait_http(url, timeout=25)
                if p_ok:
                    log(f"✓ 子进程 {path} 200")
                else:
                    log(f"✗ 子进程 {path} 失败：{p_err}")
                    ok = False
    finally:
        if ok:
            log("3/4 试水通过，停止子进程…")
        stop_child(proc)

    with open(LOG, encoding="utf-8", errors="replace") as f:
        tail = f.read()[-1200:]
    if not ok:
        log("✗ 新代码有问题，主进程保持原样。子进程日志尾部：")
        print(tail)
        return 4

    if args.probe_only:
        log("✓ 试水通过（--probe-only，未重启主进程）")
        return 0

    log("4/4 重启主进程…")
    subprocess.run(["systemctl", "restart", "wbspy-web"], check=False)
    ok2, err2 = wait_http(f"http://127.0.0.1:{MAIN_PORT}/healthz", timeout=50)
    if ok2:
        log("✓ 主进程已就绪")
        return 0
    log(f"✗ 主进程重启后不健康：{err2}；日志：")
    subprocess.run(["journalctl", "-u", "wbspy-web", "-n", "25", "--no-pager"])
    return 5


if __name__ == "__main__":
    sys.exit(main())
