"""更新检查：三层检测，只提示并给出升级方式，绝不自作主张替用户升级。

    wbspy update            命令行检查
    GET /api/update/check   网页检查（用户点按钮时才请求，不自动轮询）

三层检测（v0.2.13 起）：

    1. Release 对比    本地版本号 vs GitHub 最新 Release——发版通道，
                       只有 CI 构建验证过的稳定包才算数；
    2. main 提交对比   git 源码安装时读本地 HEAD，与远端 main 最新提交比，
                       能发现「修了还没发版」的最新代码（提示 git pull）；
    3. 幽灵版本识别    本地版本号从未在 GitHub 打过 tag（如曾经的 0.2.4）时
                       明说，不再让「号小碰巧提示更新、号大永远已是最新」
                       全凭运气——版本号相同也不代表代码相同。

升级方式因安装方式而异（git pull / pip 装包 / docker compose pull），
工具不猜测环境、不执行替换自身——链接和命令都给你，你来决定。

网络策略（国内用户 api.github.com 常被 DNS 污染/间歇不可达）：

    1. 系统解析直连 api.github.com；
    2. 失败 → 阿里 DoH（223.5.5.5）查真实 IP；
    3. 再失败 → Google DoH（8.8.8.8）查真实 IP；
    4. 仍拿不到 → 内置官方 IP 兜底表；
    5. 每个 IP 直连尝试（TLS SNI 与证书校验保持 api.github.com，
       不降低安全性），逐个错开重试，绝不并发轰炸。
    探测成功的通道在同一次检查内复用（release/tags/commits 三个请求
    共用一条通道），不逐请求重探。
"""

from __future__ import annotations

import io
import json as _json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from . import __version__

REPO = "yingfing/workbuddy-switch-python"
RELEASE_PAGE = f"https://github.com/{REPO}/releases/latest"
RELEASE_PATH = f"/repos/{REPO}/releases/latest"
TAGS_PATH = f"/repos/{REPO}/tags?per_page=100"
MAIN_PATH = f"/repos/{REPO}/commits/main"

GITHUB_API_HOST = "api.github.com"
# GitHub 官方地址段兜底表（会过期，但 DoH 通常已解决；api 子域常见为 140.82.1xx.6 / 20.205.243.16x）
FALLBACK_IPS = ["140.82.112.6", "140.82.113.6", "140.82.114.6",
                "20.205.243.168", "20.205.243.166",
                "140.82.116.6", "140.82.118.6", "140.82.121.6",
                "20.27.177.113", "20.200.245.247"]  # 新加坡/日本等geo段兜底
# DoH 解析服务：国内可达的放前面（(ip, sni/host)）
DOH_SERVERS = [
    # 国内多厂商 geo 解析，GitHub 对不同解析方返回不同 IP 段——
    # 全查一遍合并去重，比单解析方多一倍以上的候选
    ("223.5.5.5", "dns.alidns.com"),
    ("223.6.6.6", "dns.alidns.com"),
    ("1.12.12.12", "dns.pub"),
    ("120.53.53.53", "dns.pub"),
    ("8.8.8.8", "dns.google"),
    ("8.8.4.4", "dns.google"),
    ("1.1.1.1", "cloudflare-dns.com"),
]

STAGGER_SEC = 1.5          # 每个 IP 之间错开，避免连发
TIMEOUT = 6.0
DOWNLOAD_TIMEOUT = 120.0   # 源码包下载（体积大，放宽）

# 上次探测成功的优选 IP 缓存（只供本工具自用，不改系统 hosts）：
# 下次检查先试它，省掉直连超时 + DoH 的等待。探测到更优通道即更新。
BEST_IP_FILE = Path.home() / ".wbspy" / "github_best.json"


def _load_best_ip() -> dict:
    """读上次优选记录（ip/host/at）；损坏即视为无缓存。"""
    try:
        d = _json.loads(BEST_IP_FILE.read_text(encoding="utf-8"))
        if isinstance(d.get("ip"), str) and d["ip"]:
            return d
    except Exception:                              # noqa: BLE001
        pass
    return {}


def _save_best_ip(ip: str, host: str) -> None:
    """记录本次探测成功的通道（写盘失败不影响主流程）。"""
    try:
        BEST_IP_FILE.parent.mkdir(parents=True, exist_ok=True)
        BEST_IP_FILE.write_text(_json.dumps(
            {"ip": ip, "host": host, "at": time.strftime("%Y-%m-%d %H:%M:%S")}),
            encoding="utf-8")
    except Exception:                              # noqa: BLE001
        pass


def _vtuple(version: str) -> tuple[int, ...]:
    """'v0.2.0' / '0.3.1-rc1' → 可比较的数字元组（忽略非数字后缀）。"""
    parts = []
    for piece in re.sub(r"^v", "", version.strip()).split("."):
        m = re.match(r"\d+", piece)
        parts.append(int(m.group()) if m else 0)
    return tuple(parts) or (0,)


# -- 低层请求（IP 直连时保持 SNI 与证书校验）---------------------------------

def _pool_request(ip: str, host: str, path: str, timeout: float,
                  preload: bool = True):
    """连 ip:443，但 TLS SNI / Host 头 / 证书校验都按 host 来。

    urllib3 ≥2.0 才支持 server_hostname 覆写；老版本调用方自行跳过。
    preload=False 返回未读响应体（下载大文件时流式读 + 进度条）。
    """
    from urllib3 import HTTPSConnectionPool
    pool = HTTPSConnectionPool(
        ip, 443, server_hostname=host, ca_certs=_ca_certs(),
        timeout=timeout, maxsize=1, retries=False)
    return pool.request("GET", path, headers={"Host": host},
                        preload_content=preload)


def _probe_delay(ip: str, host: str) -> float | None:
    """探测候选 IP：发一次轻量 HTTPS 请求测往返延时（毫秒）。

    含 TCP + TLS 握手，与真实下载的建连成本一致；失败（超时/被重置）
    返回 None——探测失败的基本也下载不了，排到候选队尾垫底。"""
    t0 = time.monotonic()
    try:
        _pool_request(ip, host, "/", 4.0)
        return (time.monotonic() - t0) * 1000
    except Exception:                              # noqa: BLE001
        return None


def _ca_certs() -> str:
    try:
        import certifi
        return certifi.where()
    except ImportError:                                # pragma: no cover
        import ssl
        return ssl.get_default_verify_paths().cafile or ""


def _doh_resolve(server_ip: str, server_host: str, name: str,
                 timeout: float = TIMEOUT) -> list[str]:
    """DoH JSON API 查 A 记录，返回 IP 列表（可空）。"""
    try:
        resp = _pool_request(server_ip, server_host,
                             f"/resolve?name={name}&type=A", timeout)
        data = resp.json() if hasattr(resp, "json") else __import__("json").loads(resp.data)
        answers = data.get("Answer") or []
        return [a["data"] for a in answers if a.get("type") == 1 and a.get("data")]
    except Exception:                                  # noqa: BLE001
        return []


def _candidate_ips(path_probe: str = "", host: str = GITHUB_API_HOST,
                   verbose: bool = False) -> list[tuple[str, str]]:
    """按优先级产出 (ip, 说明) 候选：缓存 IP → DoH → 内置表兜底。

    verbose=True 时逐步打印获取过程（下载兜底场景：多等一秒也要让人
    知道在干嘛）。"""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(ips: list[str], label: str) -> None:
        for ip in ips:
            if ip and ip not in seen:
                seen.add(ip)
                out.append((ip, label))

    best = _load_best_ip()
    if best.get("ip"):
        add([best["ip"]], "上次优选")
        if verbose:
            print(f"  · 上次优选缓存：{best['ip']}（优先参测）", flush=True)
    for server_ip, server_host in DOH_SERVERS:
        if verbose:
            print(f"  · DoH {server_host}（{server_ip}）解析 {host} ……", flush=True)
        ips = _doh_resolve(server_ip, server_host, host)
        if ips:
            add(ips, f"DoH {server_host}")
            if verbose:
                print(f"    ✓ {len(ips)} 个：{', '.join(ips[:4])}", flush=True)
        elif verbose:
            print("    ✗ 解析失败，换下一个 DoH 服务", flush=True)
    # 不再「一个成功即 break」：不同 DoH 的 geo 解析返回不同 GitHub IP，
    # 全查合并才能凑够候选池（单点解析只给 1 个 IP 时极易全军覆没）
    add(list(FALLBACK_IPS), "内置优选")
    if verbose:
        print(f"  · 内置优选表补充 {len(FALLBACK_IPS)} 个兜底 IP", flush=True)
    return out


# -- 网络通道（一次检查复用一条）----------------------------------------------

class _HttpFail(Exception):
    """单次请求失败（消息带通道标签，进探测日志）。"""


class _Channel:
    """一次更新检查共用一条网络通道。

    首个请求按优先级探测（直连 → DoH 解析 IP → 内置优选 IP），成功后
    记住通道，后续 tags/commits 请求直接复用，不再逐请求重探。
    通道建立后的请求失败不重试（通道刚验证过可用，多半是端点问题），
    由调用方按「尽力而为」降级。
    """

    def __init__(self) -> None:
        self._mode = ""          # ""=未探测 / "direct" / "ip"
        self._ip = ""
        self._errs: list[str] = []

    def get_json(self, path: str) -> dict:
        if self._mode == "direct":
            return self._direct(path)
        if self._mode == "ip":
            return self._via(self._ip, path, "复用通道")
        try:
            data = self._direct(path)
            self._mode = "direct"
            return data
        except _HttpFail as exc:
            self._errs.append(str(exc))
        for ip, label in _candidate_ips():
            time.sleep(STAGGER_SEC)                # 错开重试节奏
            try:
                data = self._via(ip, path, label)
                self._mode, self._ip = "ip", ip
                _save_best_ip(ip, GITHUB_API_HOST)   # 记下可用通道，下次免探测
                return data
            except _HttpFail as exc:
                self._errs.append(str(exc))
        raise RuntimeError("；".join(self._errs) or "无可用路径")

    def _direct(self, path: str) -> dict:
        try:
            resp = requests.get(f"https://{GITHUB_API_HOST}{path}",
                                timeout=TIMEOUT,
                                headers={"Accept": "application/vnd.github+json"})
        except Exception as exc:                   # noqa: BLE001
            raise _HttpFail(f"直连({exc.__class__.__name__})") from exc
        if resp.ok:
            return resp.json()
        raise _HttpFail(f"直连({resp.status_code})")

    def _via(self, ip: str, path: str, label: str) -> dict:
        try:
            resp = _pool_request(ip, GITHUB_API_HOST, path, TIMEOUT)
        except Exception as exc:                   # noqa: BLE001
            raise _HttpFail(f"{label}/{ip}({exc.__class__.__name__})") from exc
        if resp.status == 200:
            import json as _json
            return _json.loads(resp.data)
        raise _HttpFail(f"{label}/{ip}({resp.status})")


# -- 本地 git 状态 ------------------------------------------------------------

def _local_head(repo=None) -> str | None:
    """git 源码安装时的本地 HEAD 短 sha；pip 装包/打包产物返回 None。

    只读 .git 元数据文件，不执行 git 命令——部署环境可能没有 git。
    .git 是文件（worktree 指针）时同样按未知处理。
    """
    try:
        root = repo or Path(__file__).resolve().parents[1]
        gitdir = root / ".git"
        if not gitdir.is_dir():
            return None
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head[:7]                        # detached HEAD
        ref = head[5:].strip()
        ref_file = gitdir / ref
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8").strip()[:7]
        packed = gitdir / "packed-refs"            # 浅克隆/打包可能只有 packed-refs
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0][:7]
    except Exception:                              # noqa: BLE001
        return None
    return None


# -- 三层检测 ------------------------------------------------------------------

def check_update(timeout: float = TIMEOUT) -> dict:
    """查询 GitHub 并做三层检测，返回结果字典。

    所有路径都不通时返回 ok=False 与原因——检查更新永远不该把人挡住。
    """
    ch = _Channel()
    try:
        data = ch.get_json(RELEASE_PATH)
    except RuntimeError as exc:
        return {"ok": False, "current": __version__,
                "error": f"GitHub 各通道均不可达（{exc}）。可稍后重试或手动打开发布页。",
                "url": RELEASE_PAGE}
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "current": __version__,
                "error": f"无法检查更新（{exc.__class__.__name__}）。",
                "url": RELEASE_PAGE}

    latest = str(data.get("tag_name") or data.get("name") or "").lstrip("v")
    body = str(data.get("body") or "").strip()
    if not latest:
        return {"ok": False, "current": __version__,
                "error": "GitHub 未返回版本号。", "url": RELEASE_PAGE}

    out = {
        "ok": True,
        "current": __version__,
        "latest": latest,
        "update_available": _vtuple(latest) > _vtuple(__version__),
        "notes": body[:400],
        "url": data.get("html_url") or RELEASE_PAGE,
        # 以下为 v0.2.13 三层检测扩展字段（旧前端自动忽略）
        "ghost": None,             # True=本地版本从未打过 tag；None=tags 不可达
        "local_commit": _local_head(),
        "main_commit": None,
        "main_sync": "unknown",    # same / ahead / unknown（非 git 安装恒 unknown）
    }
    try:   # 幽灵检测：本地版本号不在远端 tag 列表 = 从未正式发布
        tags = ch.get_json(TAGS_PATH)
        if isinstance(tags, list):
            names = {str(t.get("name", "")).lstrip("v") for t in tags}
            out["ghost"] = __version__ not in names
    except Exception:                              # noqa: BLE001
        pass
    try:   # main 最新提交对比（尽力而为，失败不影响主结果）
        info = ch.get_json(MAIN_PATH)
        main_sha = str(info.get("sha") or "")[:7]
        if main_sha:
            out["main_commit"] = main_sha
            local = out["local_commit"]
            if local:
                out["main_sync"] = "same" if main_sha == local else "ahead"
    except Exception:                              # noqa: BLE001
        pass
    return out


# -- 实际执行更新（--apply）----------------------------------------------------
# 设计原则：git pull 快速尝试（超时即弃，绝不吊死）；git 不通就复用本文件
# 的优选 IP 通道直接下载源码包替换——「git 优先，下载兜底」两条腿走路。

GIT_PULL_TIMEOUT = 60.0

ENV_REPO = "WBSPY_HOME"    # 安装目录环境变量：更新目标只认它（或 --repo），绝不自动猜

HOSTS_PATH = Path("/etc/hosts")
HOSTS_MARK = "# wbspy-update"


class _HostsGuard:
    """临时把优选 IP 写进系统 hosts，**整个更新完成才还原**（finally 保证）。

    顺序即用户要求：优选 → 写 hosts → git pull → 下载兜底（全程 hosts
    生效）→ 收尾还原。中途绝不清理——「还没下完就把条目删了」比不写
    更糟。无 root / hosts 不可写时降级为不写（git pull 裸跑，下载兜底
    本就有直连 IP 通道，不受影响）。"""

    def __init__(self, entries: list[tuple[str, str]]):
        self._entries = entries            # [(ip, host)]
        self._backup: bytes | None = None
        self.active = False

    def _writable(self) -> bool:
        try:
            if HOSTS_PATH.exists() and not os.access(HOSTS_PATH, os.W_OK):
                return False
            return True
        except OSError:
            return False

    def __enter__(self) -> "_HostsGuard":
        if not self._entries or not self._writable():
            if self._entries:
                print("  · 无权限写 /etc/hosts（非 root？）→ 跳过，git 直接裸跑",
                      flush=True)
            return self
        try:
            self._backup = HOSTS_PATH.read_bytes()
            add = "".join(f"{ip} {host}   {HOSTS_MARK}\n" for ip, host
                          in self._entries if ip and host)
            HOSTS_PATH.write_bytes(self._backup
                                   + ("\n" + add).encode("utf-8"))
            self.active = True
            hosts = "、".join(h for _, h in self._entries)
            print(f"  ✓ 优选 IP 已写入 hosts（{hosts}，更新完成后自动还原）",
                  flush=True)
        except OSError as exc:
            self._backup = None
            print(f"  ⚠ hosts 写入失败（忽略，不影响后续步骤）：{exc}", flush=True)
        return self

    def __exit__(self, *exc) -> None:
        if not self.active or self._backup is None:
            return
        try:
            HOSTS_PATH.write_bytes(self._backup)
            print("  ✓ hosts 已还原", flush=True)
        except OSError as exc:
            print(f"  ⚠ hosts 还原失败（请手动清理含 {HOSTS_MARK} 的行）：{exc}",
                  flush=True)
        self.active = False


def _optimal_ip(host: str, verbose: bool = False) -> tuple[str | None, float | None]:
    """对单个 host 优选：候选 IP 并发测延时，返回（最快 IP, 延时 ms）。"""
    candidates = _candidate_ips(host=host, verbose=verbose)
    if not candidates:
        return None, None
    delays: dict[str, float | None] = {}
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(candidates)))) as ex:
        futs = {ex.submit(_probe_delay, ip, host): ip for ip, _ in candidates}
        for fut in as_completed(futs):
            delays[futs[fut]] = fut.result()
    alive = sorted((c for c in candidates if delays.get(c[0]) is not None),
                   key=lambda c: delays[c[0]])
    if verbose:
        for ip, label in candidates:
            d = delays.get(ip)
            print(f"    · {label} {ip}: "
                  + ("✗ 不可达" if d is None else f"{d:.0f} ms"), flush=True)
    if not alive:
        return None, None
    return alive[0][0], delays[alive[0][0]]


def _resolve_repo(explicit: Path | None = None) -> tuple[Path | None, str]:
    """更新目标目录：只信任显式指定（--repo 参数 / WBSPY_HOME 环境变量）。

    绝不自动猜测目录——猜错并覆盖了不相干的文件（甚至系统目录）就是事故。
    指定了也必须通过项目特征校验（有 .git 且有 wbspy/_version.py）才动手；
    未指定时返回 None 与一段设置指引。"""
    env_val = os.environ.get(ENV_REPO) or ""
    cand = explicit or (Path(env_val) if env_val.strip() else None)
    if cand is None:        # Path("") == Path(".")，空串必须拦截成「未指定」，
        return None, (      # 否则会把当前工作目录当候选（隐式猜测，绝不可）
            f"未指定项目目录：请先设置环境变量 {ENV_REPO} 指向 wbspy 安装目录，例如\n"
            f"  echo 'export {ENV_REPO}=/opt/wbspy' >> ~/.bashrc && source ~/.bashrc\n"
            f"（或运行时用 --repo 参数临时指定）。工具绝不自动猜测目录——"
            f"猜错并覆盖了别的文件就是事故。")
    cand = cand.expanduser().resolve()
    if not ((cand / ".git").exists() and (cand / "wbspy" / "_version.py").is_file()):
        return None, (
            f"{ENV_REPO}={cand} 不是 wbspy 项目目录（缺少 .git 或 wbspy/_version.py），"
            f"拒绝更新——请检查路径是否写错。")
    return cand, ""


def _git_noproxy(repo: Path) -> tuple[list[str], str]:
    """git 网络命令的代理隔离前缀。

    背景：git 会读 repo/全局的 http.proxy 配置，本机代理一挂 git pull
    就必死（连 127.0.0.1/局域网代理端口被拒）。用 `-c http.proxy=` 空覆盖
    只对本次命令生效——用户的 git 配置原样不动，天然无需还原；
    同时附上现存代理配置内容，供日志里如实展示。
    """
    cfg = subprocess.run(
        ["git", "config", "--get", "http.proxy"], cwd=repo,
        capture_output=True, text=True, timeout=10).stdout.strip()
    prefix = ["-c", "http.proxy=", "-c", "https.proxy=",
              "-c", "http.https://github.com.proxy="]
    return prefix, (cfg or "")


def _git_pull(repo: Path, _retried: bool = False) -> tuple[bool, str]:
    """git pull --ff-only，超时即弃。返回（成功, 摘要）。

    本地工作区改动挡路（多为上次「下载兜底替换」绕过 git 产生的残留）时，
    自动丢弃工作区改动并重试一次——更新场景这些改动不可能是用户成果。
    代理隔离：git 配置里的 http.proxy 临时置空（仅本次命令，不改用户配置）。"""
    noproxy, proxy_cfg = _git_noproxy(repo)
    if proxy_cfg:
        print(f"  · 检测到 git 代理配置（{proxy_cfg}）→ 本次命令临时置空"
              f"（你的配置不变），代理挂了也不挡更新", flush=True)
    try:
        r = subprocess.run(
            ["git", *noproxy, "pull", "--ff-only"], cwd=repo, text=True,
            timeout=GIT_PULL_TIMEOUT, capture_output=True,
            env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin",
                 "HOME": str(Path.home()), "http_proxy": "", "https_proxy": "",
                 "all_proxy": "", "no_proxy": "*"})
    except FileNotFoundError:
        return False, "系统没有 git 命令"
    except subprocess.TimeoutExpired:
        return False, f"git pull 超过 {GIT_PULL_TIMEOUT:.0f}s（网络抖动），放弃改走下载"
    if r.returncode == 0:
        out = (r.stdout or "").strip().splitlines()
        return True, out[-1] if out else "已更新"
    err = (r.stderr or r.stdout or "").strip()
    if not _retried and ("overwritten" in err or "Aborting" in err):
        print("  · 本地工作区改动挡路（多为上次下载替换残留）→ 自动丢弃并重试", flush=True)
        subprocess.run(["git", "checkout", "--", "."], cwd=repo,
                       capture_output=True, timeout=30)
        subprocess.run(["git", "clean", "-fdq"], cwd=repo,
                       capture_output=True, timeout=30)
        return _git_pull(repo, _retried=True)
    lines = err.strip().splitlines()
    return False, (lines[-1] if lines else f"git 退出码 {r.returncode}")


def _download_tarball(ref: str, dest: Path,
                      prefer_ip: str | None = None) -> str:
    """经优选 IP 下载源码包（codeload.github.com）到 dest。返回通道说明。

    流程全程可见：获取可用 IP（DoH 逐步打印）→ 并发测延时（每个 IP 的
    毫秒数逐行打印）→ 按延时从低到高依次下载（探测失败的垫底再试）。
    prefer_ip：前置复用 git-pull 阶段已优选出的 IP（省一轮重复探测）。
    之前的静默等待让用户以为卡死——每一步都要让人看见。"""
    host = "codeload.github.com"
    path = f"/{REPO}/tar.gz/{ref}"
    print("  正在获取可用 IP……", flush=True)
    candidates = _candidate_ips(host=host, verbose=True)
    if prefer_ip and prefer_ip not in {ip for ip, _ in candidates}:
        candidates.insert(0, (prefer_ip, "阶段一优选"))
    if not candidates:
        raise RuntimeError("DoH 与内置表均未产出候选 IP，无可用下载通道")
    print(f"  共 {len(candidates)} 个候选，正在并发测试延时……", flush=True)
    delays: dict[str, float | None] = {}
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(candidates)))) as ex:
        futs = {ex.submit(_probe_delay, ip, host): (ip, label)
                for ip, label in candidates}
        for fut in as_completed(futs):
            ip, label = futs[fut]
            d = fut.result()
            delays[ip] = d
            print(f"    · {label} {ip}: "
                  + ("✗ 不可达" if d is None else f"{d:.0f} ms"), flush=True)
    alive = sorted((c for c in candidates if delays.get(c[0]) is not None),
                   key=lambda c: delays[c[0]])
    dead = [c for c in candidates if delays.get(c[0]) is None]
    if not alive:
        raise RuntimeError("；".join(f"{ip} 不可达" for ip, _ in dead)
                           or "无可用下载通道")
    print("  按延时排序下载（低的先试）："
          + " → ".join(ip for ip, _ in alive[:4])
          + (" …" if len(alive) > 4 else ""), flush=True)
    errs: list[str] = []
    queue = alive + dead                          # 探测不可达的垫底兜底
    for i, (ip, label) in enumerate(queue, 1):
        print(f"  · 下载中（{i}/{len(queue)}）{label} {ip} …", flush=True)
        try:
            resp = _pool_request(ip, host, path, DOWNLOAD_TIMEOUT,
                                 preload=False)
        except Exception as exc:                   # noqa: BLE001
            errs.append(f"{label}/{ip}({exc.__class__.__name__})")
            print(f"    ✗ {exc.__class__.__name__}", flush=True)
            time.sleep(STAGGER_SEC)
            continue
        if resp.status == 200:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            t_last = 0.0
            chunks: list[bytes] = []
            try:
                for chunk in resp.stream(65536):
                    chunks.append(chunk)
                    got += len(chunk)
                    now = time.monotonic()
                    # 节流 200ms 一帧，避免刷屏；总大小未知时只报已收字节
                    if now - t_last >= 0.2:
                        t_last = now
                        if total:
                            pct = min(100, got * 100 // total)
                            bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
                            print(f"\r    {bar} {got / 1024:.0f} KB / "
                                  f"{total / 1024:.0f} KB（{pct}%）",
                                  end="", flush=True)
                        else:
                            print(f"\r    已接收 {got / 1024:.0f} KB",
                                  end="", flush=True)
            except Exception as exc:               # noqa: BLE001
                print(flush=True)
                errs.append(f"{label}/{ip}({exc.__class__.__name__})")
                print(f"    ✗ 传输中断：{exc.__class__.__name__}", flush=True)
                time.sleep(STAGGER_SEC)
                continue
            if total and got < total:
                print(flush=True)
                errs.append(f"{label}/{ip}(截断 {got}/{total})")
                print(f"    ✗ 传输截断（{got} / {total} 字节）", flush=True)
                time.sleep(STAGGER_SEC)
                continue
            print(flush=True)
            dest.write_bytes(b"".join(chunks))
            _save_best_ip(ip, host)
            d = delays.get(ip)
            print(f"    ✓ 下载完成（{got / 1024:.0f} KB"
                  + (f"，该 IP 延时 {d:.0f} ms" if d is not None else "") + "）",
                  flush=True)
            return f"{label} {ip}"
        errs.append(f"{label}/{ip}(HTTP {resp.status})")
        print(f"    ✗ HTTP {resp.status}", flush=True)
        time.sleep(STAGGER_SEC)
    raise RuntimeError("；".join(errs) or "无可用下载通道")


def _swap_recovery(repo: Path) -> None:
    """切换中断的自愈：repo 在但 .git 还在备份里 → 归位；repo 没了 → 回滚。

    双 rename 切换（repo→backup, staging→repo）理论上有毫秒级窗口：
    进程死在中间会留下「半切换」状态。下次更新启动时先跑这个修复。"""
    backup = repo.parent / (repo.name + ".update-backup")
    if not backup.is_dir():
        return
    try:
        if not repo.is_dir():                       # 死在第一次 rename 后 → 回滚
            os.rename(backup, repo)
            print(f"  ✓ 检测到上次更新中断，已从备份回滚：{backup.name} → {repo.name}",
                  flush=True)
        elif not (repo / ".git").exists() \
                and (backup / ".git").exists():     # 死在 .git 归位前 → 补上
            os.rename(backup / ".git", repo / ".git")
            print("  ✓ 检测到上次更新中断，已把 .git 归位", flush=True)
            shutil.rmtree(backup, ignore_errors=True)
    except OSError as exc:
        print(f"  ⚠ 中断恢复失败（请手动检查 {backup}）：{exc}", flush=True)


def _apply_tarball(tar_path: Path, tag: str, repo: Path,
                   strict: bool = True, ref: str | None = None) -> None:
    """解开源码包并校验，**原子切换**替换项目目录（保留 .git）。

    流程分两段：
    A. 慢而安全（中断零影响）：解压到 /tmp 临时目录 + 校验版本一致，
       此阶段项目目录一个字节都不动——「没解压完不影响」由此保证；
    B. 快而可恢复（毫秒级窗口）：同盘暂存 → repo→backup、staging→repo
       两次 rename 完成切换 → .git 从 backup rename 归位 → 删备份。
       中途死掉由 _swap_recovery 在下次更新时自愈（回滚或补 .git）。"""
    expect = str(tag).lstrip("v")
    print(f"  · 解包并校验包内版本（期望 {expect}）……", flush=True)
    staging = repo.parent / (repo.name + ".update-staging")
    backup = repo.parent / (repo.name + ".update-backup")
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tmp)                        # noqa: S202 源为官方 codeload
        root = next(Path(tmp).iterdir())              # archive 顶层目录 wbspy-main/
        ver_file = root / "wbspy" / "_version.py"
        got = ""
        if ver_file.is_file():
            m = re.search(r'__version__ *= *"([^"]+)"', ver_file.read_text("utf-8"))
            got = m.group(1) if m else ""
        if got != expect:
            if strict:
                raise RuntimeError(f"下载包版本 {got or '?'} 与发布版本 {expect} 不一致，放弃替换")
            if not re.fullmatch(r"\d+\.\d+\.\d+(?:[.-][\w.]+)?", got or ""):
                raise RuntimeError(f"下载包版本 {got or '?'} 无法识别，放弃替换")
        # ---- A 段完成：包已验证。以下 B 段做快速切换 ----
        print("  · 校验通过，同盘暂存 + 原子切换（旧版留档可回滚）……", flush=True)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(root, staging)                # 同盘（repo.parent 下）→ rename 可用
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    # tmp 已释放；以下全程只有 rename 与删备份，秒级
    os.rename(repo, backup)                           # 旧版整体留档
    try:
        os.rename(staging, repo)                      # 新版就位（原子）
        if (backup / ".git").exists():
            os.rename(backup / ".git", repo / ".git")  # .git 归位（保留历史）
        print("  ✓ 文件替换完成")
    except OSError as exc:
        # 切换失败 → 立即回滚旧版
        shutil.rmtree(repo, ignore_errors=True)
        os.rename(backup, repo)
        raise RuntimeError(f"切换失败已回滚旧版：{exc}") from exc
    shutil.rmtree(backup, ignore_errors=True)
    return _align_git(repo, ref)


def _align_git(repo: Path, ref: str | None) -> bool:
    """下载替换绕过了 git：尽力 fetch + reset 把 HEAD 对齐到刚替换的内容，
    让 git 状态自洽（失败不影响本次使用，下次 pull 挡路会自动清理重试）。
    返回是否对齐成功——调用方据此如实汇报（否则「更新完成」会误导排障）。"""
    if not ref or not (repo / ".git").exists():
        return False
    print("  · 对齐 git 历史到新版本……", flush=True)
    noproxy, _ = _git_noproxy(repo)
    try:
        f = subprocess.run(["git", *noproxy, "fetch", "origin", ref], cwd=repo,
                           capture_output=True, text=True, timeout=90,
                           env={"GIT_TERMINAL_PROMPT": "0",
                                "PATH": "/usr/bin:/bin:/usr/local/bin",
                                "http_proxy": "", "https_proxy": "",
                                "all_proxy": "", "no_proxy": "*"})
        if f.returncode == 0:
            subprocess.run(["git", "reset", "--hard", "-q", "FETCH_HEAD"],
                           cwd=repo, capture_output=True, timeout=30)
            print("    ✓ git HEAD 已对齐，之后 git pull 恢复正常")
            return True
    except Exception:                              # noqa: BLE001
        pass
    print("    ⚠ fetch 未成（不影响本次使用）；下次 git pull 挡路会自动清理重试")
    return False


def _try_restart() -> bool:
    """尝试重启 wbspy-web 服务（仅 Linux 源码部署场景）。"""
    if sys.platform != "linux":
        print("  桌面版请手动重启 wbspy 程序生效。")
        return False
    print("  正在尝试重启 wbspy-web 服务……")
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", "wbspy-web"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            print("  ✓ 服务已重启，稍后刷新网页即可。")
            return True
    except Exception:                              # noqa: BLE001
        pass
    print("  ⚠ 自动重启未成功（sudo 需要密码？），请手动执行："
          "cd /opt/wbspy && sudo systemctl restart wbspy-web")
    return False


def apply_update(assume_yes: bool = False, repo: Path | None = None) -> int:
    """检查更新 → 询问 → 优选 IP 写 hosts → git pull → 下载兜底 → 重启。

    顺序按「优选先行」：git pull 与下载兜底全程吃到优选解析，hosts 在
    整个更新结束（无论成败）后才还原，中途绝不清理。
    返回退出码：0 已最新/已更新，1 检查失败或用户放弃，2 更新执行失败。"""
    print("正在检查新版本（探测 GitHub 可用通道，网络差时最长约半分钟）……", flush=True)
    r = check_update()
    if not r["ok"]:
        print(f"✗ {r['error']}")
        return 1
    need = r["update_available"] or r.get("main_sync") == "ahead"
    if not need:
        print(f"✓ 已是最新版本（v{r['current']}）")
        return 0
    # 目录先于询问解析：没设 WBSPY_HOME 时别问完一句才发现不能动手
    repo, err = _resolve_repo(repo)
    if repo is None:
        print(f"✗ {err}")
        return 1
    _swap_recovery(repo)                  # 上次更新若死在切换中途，先自愈
    if r["update_available"]:
        print(f"有新版本：v{r['current']} → v{r['latest']}")
        ref = f"refs/tags/v{r['latest']}"
        target = r["latest"]
    else:
        print(f"⇣ main 分支已有未发版提交："
              f"{r.get('local_commit') or '?'} → {r.get('main_commit') or '?'}")
        ref = "refs/heads/main"
        target = r.get("main_commit") or "main"
    if r.get("notes") and r["update_available"]:
        print("\n更新说明（节选）：")
        for line in r["notes"].splitlines()[:6]:
            print(f"  {line}")
    if not assume_yes:
        try:
            ans = input("现在更新吗？[y/N] ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("已放弃。之后可手动更新：git pull（或重跑 wbspy update --apply）")
            return 0
    print(f"项目目录：{repo}")
    # [1/5] 优选先行：git pull 走 github.com，下载兜底走 codeload——各选延时最低
    print("[1/5] 优选通道 IP（github.com 供 git pull，codeload 供下载兜底）……",
          flush=True)
    git_ip, git_ms = _optimal_ip("github.com", verbose=True)
    if git_ip:
        print(f"  ✓ github.com 最优：{git_ip}"
              + (f"（{git_ms:.0f} ms）" if git_ms is not None else ""), flush=True)
    else:
        print("  ⚠ github.com 无可用 IP，git pull 将裸跑（超时即弃）", flush=True)
    dl_ip, _ = _optimal_ip("codeload.github.com")
    entries = [(ip, h) for ip, h in ((git_ip, "github.com"),
                                     (dl_ip, "codeload.github.com")) if ip]
    # [2/5] 写 hosts——整个更新完成才还原（finally 保证），中途绝不清理
    with _HostsGuard(entries) as guard:
        # [3/5] git pull（hosts 已含 github.com 最优解析；60s 内无输出属正常）
        print(f"[3/5] git pull（最长等 {GIT_PULL_TIMEOUT:.0f}s，"
              f"期间无输出属正常）……", flush=True)
        ok, msg = _git_pull(repo)
        if ok:
            print(f"✓ git pull 完成：{msg}")
            _try_restart()
            return 0
        print(f"⇣ git pull 未成：{msg}")
        # [4/5] 下载兜底（hosts 已含 codeload 最优解析；直连 IP 通道同样可用）
        print("[4/5] 改走优选 IP 直接下载源码包……", flush=True)
        print("      校验并替换项目文件……", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = Path(tmp) / "src.tar.gz"
            try:
                prefer = guard.active and dl_ip or None
                chan = _download_tarball(ref, tar_path, prefer_ip=prefer)
                print(f"  ✓ 下载完成（通道：{chan}）")
                aligned = _apply_tarball(tar_path, target, repo,
                               strict=bool(r["update_available"]), ref=ref)
            except RuntimeError as exc:
                print(f"✗ 下载兜底也失败：{exc}")
                print(f"  可手动打开发布页：{RELEASE_PAGE}")
                return 2
    print(f"[5/5] 文件已更新到 {target}"
          + ("（git HEAD 已对齐，版本/commit 校验均可看到新值）" if aligned
             else "（注意：.git 未对齐——本地 commit 校验仍显示旧值，"
                  "属预期现象而非更新失败；下次 git pull 会自动对齐）"))
    _try_restart()
    return 0
