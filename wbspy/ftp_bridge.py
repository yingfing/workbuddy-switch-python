"""FTP 桥接层：把云端会话产出文件映射成只读 FTP。

设计目标
--------
在资源管理器里输入 ``ftp://<网关>:2121`` 即可浏览/下载会话产出文件::

    /
    └── ftp共享/
        ├── 会话标题 (会话ID)/
        │   └── workspace 下的文件，保持原有层级
        └── ...

约束
----
* **只读**：STOR/DELE/RMD/MKD/RNFR/RNTO 一律 550。
* 不引入 pyftpdlib：文件不在本地磁盘，需实时转调网关 HTTP 接口。
* 随网关进程启动/退出，不单独部署。

实现要点
--------
* 用标准库 ``socketserver.ThreadingTCPServer`` 实现最小 FTP 命令集。
* 目录/文件元数据来自 ``/v1/conversations/{cid}/files``。
* 文件内容来自 ``/v1/conversations/{cid}/files/content``。
* 路径越界（``..``）一律拒绝，虚拟根锁定在 ``/ftp共享``。
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import socket
import socketserver
import threading
import time
import urllib.parse
import urllib.request

# ── 配置 ────────────────────────────────────────────────────────────────
FTP_ROOT_NAME = "ftp共享"
DEFAULT_PORT = int(os.environ.get("WBSPY_FTP_PORT", "2121"))
# 网关自身地址（FTP 线程内部回调用）
SELF_BASE = os.environ.get("WBSPY_SELF_BASE", "http://127.0.0.1:8080")
API_KEY = os.environ.get("WBSPY_FTP_KEY", "")
# 会话列表与文件列表的缓存时间（秒）。0 = 每次都查。
LIST_TTL = float(os.environ.get("WBSPY_FTP_TTL", "15"))
# 单次目录列举最多返回多少个会话（防止会话太多拖慢）
MAX_CONVS = int(os.environ.get("WBSPY_FTP_MAX_CONVS", "100"))

_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _log(msg: str) -> None:
    print(f"[ftp] {msg}", flush=True)


def _sanitize(name: str, limit: int = 80) -> str:
    """把会话标题变成安全的目录名。"""
    s = _ILLEGAL.sub("_", (name or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > limit:
        s = s[:limit].rstrip(" .")
    return s or "未命名"


def _api(path: str, timeout: float = 30.0) -> dict:
    """调网关自己的 HTTP 接口。"""
    url = SELF_BASE.rstrip("/") + path
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/json")
    if API_KEY:
        req.add_header("Authorization", "Bearer " + API_KEY)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


# ── 会话/文件索引（带短 TTL 缓存）─────────────────────────────────────────
class _Index:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._convs: list[dict] = []
        self._convs_at = 0.0
        self._files: dict[str, tuple[float, list[dict]]] = {}

    def conversations(self, force: bool = False) -> list[dict]:
        """返回 [{'id', 'title', 'dirname'}]，按更新时间倒序。"""
        now = time.time()
        with self._lock:
            if not force and self._convs and now - self._convs_at < LIST_TTL:
                return self._convs
        items: list[dict] = []
        # 会话挂在项目下：先列项目，再逐个项目拉会话。
        # 网关接口：GET /v1/projects → items[{projectId, name}]
        #           GET /v1/projects/{pid}/conversations → items[{conversationId, title}]
        try:
            projs = _api("/v1/projects?size=50", timeout=40)
            seen: set[str] = set()
            for proj in projs.get("items") or []:
                pid = proj.get("projectId") or proj.get("id")
                if not pid:
                    continue
                try:
                    # 上游 /conversations 的 size 硬上限是 100，超过一律 400
                    _size = min(MAX_CONVS, 100)
                    d = _api(
                        f"/v1/projects/{urllib.parse.quote(str(pid))}"
                        f"/conversations?size={_size}&order=desc",
                        timeout=60,
                    )
                except Exception as exc:  # noqa: BLE001
                    _log(f"列项目 {pid} 的会话失败：{exc}")
                    continue
                for c in d.get("items") or []:
                    cid = c.get("conversationId") or c.get("id")
                    if not cid or str(cid) in seen:
                        continue
                    seen.add(str(cid))
                    title = c.get("title") or c.get("name") or "未命名"
                    items.append(
                        {
                            "id": str(cid),
                            "title": title,
                            "dirname": f"{_sanitize(title)} ({cid})",
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            _log(f"取会话列表失败：{exc}")
        with self._lock:
            self._convs = items
            self._convs_at = time.time()
        return items

    def find_conv(self, dirname: str) -> dict | None:
        for c in self.conversations():
            if c["dirname"] == dirname:
                return c
        # 名字对不上就刷新一次再试
        for c in self.conversations(force=True):
            if c["dirname"] == dirname:
                return c
        return None

    def files(self, cid: str, path: str, force: bool = False) -> list[dict]:
        key = f"{cid}\x00{path}"
        now = time.time()
        with self._lock:
            hit = self._files.get(key)
            if hit and not force and now - hit[0] < LIST_TTL:
                return hit[1]
        entries: list[dict] = []
        try:
            q = urllib.parse.urlencode({"path": path, "depth": 1})
            d = _api(f"/v1/conversations/{urllib.parse.quote(cid)}/files?{q}",
                     timeout=60)
            entries = d.get("entries") or []
        except Exception as exc:  # noqa: BLE001
            _log(f"列目录失败 {cid}:{path} → {exc}")
        with self._lock:
            self._files[key] = (time.time(), entries)
        return entries


_INDEX = _Index()


# ── 虚拟路径解析 ────────────────────────────────────────────────────────
def resolve(vpath: str) -> dict:
    """把 FTP 虚拟路径解析成 {'kind': ..., ...}。

    虚拟路径形如：
        /                       根
        /ftp共享                 会话列表
        /ftp共享/<dirname>       会话根（= /workspace）
        /ftp共享/<dirname>/a/b   会话内路径
    """
    p = "/" + (vpath or "/").strip("/")
    p = posixpath.normpath(p)
    if p in ("/", "."):
        return {"kind": "root"}
    parts = [x for x in p.split("/") if x]
    if not parts:
        return {"kind": "root"}
    if parts[0] != FTP_ROOT_NAME:
        return {"kind": "missing"}
    if len(parts) == 1:
        return {"kind": "shared"}
    conv = _INDEX.find_conv(parts[1])
    if not conv:
        return {"kind": "missing"}
    inner = "/" + "/".join(parts[2:]) if len(parts) > 2 else "/"
    inner_abs = posixpath.normpath("/workspace" + inner)
    if not inner_abs.startswith("/workspace"):
        return {"kind": "missing"}
    return {"kind": "conv", "conv": conv, "inner": inner_abs,
            "depth": len(parts) - 2}


# ── FTP 会话处理 ────────────────────────────────────────────────────────
class FtpHandler(socketserver.StreamRequestHandler):
    timeout = 300

    def setup(self) -> None:
        super().setup()
        self.cwd = "/"
        self.authed = not bool(API_KEY)   # 没配密钥就直接放行
        self.pasv_sock: socket.socket | None = None
        self.transfer_type = "I"
        self.rest = 0

    # -- 输出 --
    def send(self, line: str) -> None:
        try:
            self.wfile.write((line + "\r\n").encode("utf-8", "replace"))
            self.wfile.flush()
        except Exception:  # noqa: BLE001
            pass

    # -- 数据连接 --
    def _open_data(self) -> socket.socket | None:
        if self.pasv_sock:
            try:
                conn, _ = self.pasv_sock.accept()
                return conn
            except Exception as exc:  # noqa: BLE001
                _log(f"PASV accept 失败：{exc}")
                return None
        return None

    def _close_pasv(self) -> None:
        if self.pasv_sock:
            try:
                self.pasv_sock.close()
            except Exception:  # noqa: BLE001
                pass
            self.pasv_sock = None

    # -- 主循环 --
    def handle(self) -> None:
        self.send("220 wbspy FTP bridge ready (read-only)")
        while True:
            try:
                raw = self.rfile.readline()
            except Exception:  # noqa: BLE001
                break
            if not raw:
                break
            try:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
            except Exception:  # noqa: BLE001
                continue
            if not line:
                continue
            cmd, _, arg = line.partition(" ")
            cmd = cmd.upper().strip()
            arg = arg.strip()
            if not self._dispatch(cmd, arg):
                break
        self._close_pasv()

    def _dispatch(self, cmd: str, arg: str) -> bool:
        # 未认证只允许 USER/PASS/QUIT/FEAT/SYST
        if not self.authed and cmd not in ("USER", "PASS", "QUIT", "FEAT", "SYST"):
            self.send("530 Please login")
            return True

        if cmd == "USER":
            self.send("331 Password required" if API_KEY else "230 Logged in")
            if not API_KEY:
                self.authed = True
            return True
        if cmd == "PASS":
            if not API_KEY or arg == API_KEY:
                self.authed = True
                self.send("230 Logged in")
            else:
                self.send("530 Wrong password")
            return True
        if cmd == "QUIT":
            self.send("221 Bye")
            return False
        if cmd == "SYST":
            self.send("215 UNIX Type: L8")
            return True
        if cmd == "FEAT":
            self.send("211-Features:")
            self.send(" UTF8")
            self.send(" SIZE")
            self.send(" MLSD")
            self.send("211 End")
            return True
        if cmd in ("NOOP", "OPTS"):
            self.send("200 OK")
            return True
        if cmd == "TYPE":
            self.transfer_type = "A" if arg.upper().startswith("A") else "I"
            self.send("200 Type set to " + self.transfer_type)
            return True
        if cmd == "PWD":
            self.send(f'257 "{self.cwd}" is current directory')
            return True
        if cmd == "CWD":
            return self._cmd_cwd(arg)
        if cmd == "CDUP":
            return self._cmd_cwd("..")
        if cmd == "PASV":
            return self._cmd_pasv()
        if cmd == "EPSV":
            return self._cmd_epsv()
        if cmd == "PORT":
            self.send("502 Active mode not supported, use PASV")
            return True
        if cmd in ("LIST", "NLST", "MLSD"):
            return self._cmd_list(cmd, arg)
        if cmd == "SIZE":
            return self._cmd_size(arg)
        if cmd == "RETR":
            return self._cmd_retr(arg)
        # 只读：写操作一律拒绝
        if cmd in ("STOR", "STOU", "APPE", "DELE", "RMD", "XRMD", "MKD", "XMKD",
                   "RNFR", "RNTO", "SITE"):
            self.send("550 Permission denied (read-only)")
            return True
        self.send("502 Command not implemented")
        return True

    # -- 具体命令 --
    def _cmd_cwd(self, arg: str) -> bool:
        target = arg
        if not target.startswith("/"):
            target = posixpath.join(self.cwd, target)
        r = resolve(target)
        if r["kind"] == "missing":
            self.send("550 No such directory")
            return True
        # 只允许停在 root/shared/conv 目录上
        self.cwd = "/" + posixpath.normpath(target).strip("/")
        if self.cwd == "/.":
            self.cwd = "/"
        self.send("250 OK")
        return True

    def _cmd_pasv(self) -> bool:
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", 0))
            s.listen(1)
            s.settimeout(30)
            self.pasv_sock = s
        except Exception as exc:  # noqa: BLE001
            self.send("425 Can't open passive port")
            _log(f"PASV 失败：{exc}")
            return True
        port = s.getsockname()[1]
        try:
            ip = self.connection.getsockname()[0]
        except Exception:  # noqa: BLE001
            ip = "127.0.0.1"
        if ip.startswith("127.") or ip == "0.0.0.0":
            ip = "127.0.0.1"
        p1, p2 = port // 256, port % 256
        self.send(f"227 Entering Passive Mode ({ip.replace('.', ',')},{p1},{p2})")
        return True

    def _cmd_epsv(self) -> bool:
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", 0))
            s.listen(1)
            s.settimeout(30)
            self.pasv_sock = s
            port = s.getsockname()[1]
            self.send(f"229 Entering Extended Passive Mode (|||{port}|)")
        except Exception:  # noqa: BLE001
            self.send("425 Can't open passive port")
        return True

    def _entries_of(self, vpath: str) -> tuple[list[dict], dict]:
        """返回 (文件条目列表, 解析结果)。"""
        r = resolve(vpath)
        kind = r["kind"]
        if kind == "root":
            return ([{"name": FTP_ROOT_NAME, "dir": True, "size": 0,
                      "mtime": time.time()}], r)
        if kind == "shared":
            out = []
            for c in _INDEX.conversations():
                out.append({"name": c["dirname"], "dir": True, "size": 0,
                            "mtime": time.time(), "cid": c["id"]})
            return out, r
        if kind == "conv":
            conv = r["conv"]
            inner = r["inner"]
            entries = _INDEX.files(conv["id"], inner)
            out = []
            for e in entries:
                name = e.get("name") or posixpath.basename(e.get("path") or "")
                if not name or name in (".", ".."):
                    continue
                out.append({
                    "name": name,
                    "dir": bool(e.get("dir")),
                    "size": int(e.get("size") or 0),
                    "mtime": _parse_mtime(e.get("modifiedTime")),
                })
            return out, r
        return [], r

    def _cmd_list(self, cmd: str, arg: str) -> bool:
        target = arg.split(" ")[-1] if arg else self.cwd
        if target in ("-a", "-al", "-l", "-la"):
            target = self.cwd
        if not target.startswith("/"):
            target = posixpath.join(self.cwd, target)
        entries, r = self._entries_of(target)
        if r["kind"] == "missing":
            self.send("550 No such directory")
            return True

        conn = self._open_data()
        if conn is None:
            self.send("425 Use PASV first")
            return True
        try:
            if cmd == "NLST":
                body = "".join(e["name"] + "\r\n" for e in entries)
            elif cmd == "MLSD":
                lines = []
                for e in entries:
                    typ = "dir" if e["dir"] else "file"
                    mt = time.strftime("%Y%m%d%H%M%S", time.gmtime(e["mtime"]))
                    lines.append(
                        f"type={typ};size={e['size']};modify={mt}; {e['name']}\r\n"
                    )
                body = "".join(lines)
            else:
                lines = []
                for e in entries:
                    mt = time.strftime("%b %d %H:%M", time.localtime(e["mtime"]))
                    perm = "drwxr-xr-x" if e["dir"] else "-rw-r--r--"
                    lines.append(
                        f"{perm} 1 ftp ftp {e['size']:>12} {mt} {e['name']}\r\n"
                    )
                body = "".join(lines)
            self.send("150 Opening data connection")
            conn.sendall(body.encode("utf-8", "replace"))
            conn.close()
            self.send("226 Transfer complete")
        except Exception as exc:  # noqa: BLE001
            _log(f"LIST 失败：{exc}")
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.send("426 Transfer aborted")
        finally:
            self._close_pasv()
        return True

    def _cmd_size(self, arg: str) -> bool:
        if not arg:
            self.send("501 Need path")
            return True
        target = arg if arg.startswith("/") else posixpath.join(self.cwd, arg)
        r = resolve(target)
        if r["kind"] != "conv":
            self.send("550 Not a file")
            return True
        parent = posixpath.dirname(target)
        name = posixpath.basename(target)
        entries, _ = self._entries_of(parent)
        for e in entries:
            if e["name"] == name and not e["dir"]:
                self.send(f"213 {e['size']}")
                return True
        self.send("550 No such file")
        return True

    def _cmd_retr(self, arg: str) -> bool:
        if not arg:
            self.send("501 Need path")
            return True
        target = arg if arg.startswith("/") else posixpath.join(self.cwd, arg)
        r = resolve(target)
        if r["kind"] != "conv":
            self.send("550 Not a file")
            return True
        conv, inner = r["conv"], r["inner"]
        # 先确认是文件
        parent = posixpath.dirname(target)
        name = posixpath.basename(target)
        entries, _ = self._entries_of(parent)
        meta = next((e for e in entries if e["name"] == name), None)
        if meta is None:
            self.send("550 No such file")
            return True
        if meta["dir"]:
            self.send("550 Is a directory")
            return True

        conn = self._open_data()
        if conn is None:
            self.send("425 Use PASV first")
            return True
        try:
            self.send("150 Opening binary mode data connection")
            q = urllib.parse.urlencode({"path": inner})
            url = (SELF_BASE.rstrip("/")
                   + f"/v1/conversations/{urllib.parse.quote(conv['id'])}"
                   + f"/file?{q}")
            req = urllib.request.Request(url)
            if API_KEY:
                req.add_header("Authorization", "Bearer " + API_KEY)
            total = 0
            with urllib.request.urlopen(req, timeout=180) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    conn.sendall(chunk)
                    total += len(chunk)
            conn.close()
            self.send(f"226 Transfer complete ({total} bytes)")
        except Exception as exc:  # noqa: BLE001
            _log(f"RETR 失败 {inner}：{exc}")
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.send("426 Transfer aborted")
        finally:
            self._close_pasv()
        return True


def _parse_mtime(s) -> float:
    if not s:
        return time.time()
    try:
        t = str(s).replace("Z", "+00:00")
        from datetime import datetime
        return datetime.fromisoformat(t).timestamp()
    except Exception:  # noqa: BLE001
        return time.time()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(port: int | None = None) -> _Server | None:
    """启动 FTP 服务（守护线程）。port=0 或负数则不启动。"""
    p = DEFAULT_PORT if port is None else port
    if not p or p <= 0:
        _log("已禁用（端口 <= 0）")
        return None
    try:
        srv = _Server(("0.0.0.0", p), FtpHandler)
    except OSError as exc:
        _log(f"端口 {p} 启动失败：{exc}")
        return None
    t = threading.Thread(target=srv.serve_forever, name="ftp-bridge", daemon=True)
    t.start()
    _log(f"已启动 ftp://<网关>:{p}/  （只读，根目录 /{FTP_ROOT_NAME}）")
    return srv
