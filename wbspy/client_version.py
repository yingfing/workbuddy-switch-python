"""WorkBuddy 桌面客户端版本监测（改版提示）。

协议来源（2027-01-02 逆向自桌面端 5.11.8 UpdateService）：
- 更新 feed：GET https://copilot.tencent.com/v2/update?platform=<client>&version=<cur>
  客户端标识 `${prefix}-${platform}-${arch}`（prefix 固定 workbuddy，
  Squirrel/NSIS 渠道；windows/linux 渠道服务端未投放，用 darwin 渠道
  代表整体版本节奏——同一版本号全平台发布）。
- 响应：{version, productVersion, url, sha256hash, timestamp}。

网关语义：轮询最新版本号，与上次记录比对；变化则在 lite 页顶部
提示「客户端已改版（旧 → 新）」，提示读过（seen 落库）即不再打扰。
"""

from __future__ import annotations

import time

import requests

from .store import load_config, save_config

UPDATE_BASE = "https://copilot.tencent.com/v2/update"
UA = "WorkBuddy/5.11.8"
CHECK_INTERVAL_S = 6 * 3600          # 结果缓存 6 小时，避免每次开页都打官方接口
CFG_KEY = "client_version"


def fetch_latest_version(channel: str = "workbuddy-darwin-arm64",
                         timeout: float = 10.0) -> str | None:
    """拉官方更新 feed 的最新版本号；失败返回 None（不阻塞页面）。"""
    try:
        r = requests.get(UPDATE_BASE,
                         params={"platform": channel, "version": "0.0.0"},
                         headers={"User-Agent": UA}, timeout=timeout)
        doc = r.json()
        v = doc.get("productVersion") or doc.get("version")
        return str(v) if v else None
    except Exception:
        return None


def check(force: bool = False) -> dict:
    """检测改版并维护提示状态。

    返回 {"latest": str|None, "seen": str|None, "changed": bool}。
    changed=True 表示自上次确认后版本号变了，页面据此提示；
    调用方展示后调用 acknowledge() 落库，避免重复打扰。
    """
    cfg = dict(load_config().get(CFG_KEY) or {})
    now = time.time()
    cached = cfg.get("latest_cache")
    latest = None
    if not force and isinstance(cached, dict) and now - cached.get("at", 0) < CHECK_INTERVAL_S:
        latest = cached.get("version")
    else:
        latest = fetch_latest_version()
        if latest:
            cfg["latest_cache"] = {"version": latest, "at": now}
            _save(cfg)
    seen = cfg.get("seen_version")
    return {"latest": latest, "seen": seen, "changed": bool(latest and seen and latest != seen)}


def acknowledge(latest: str) -> None:
    """把当前已确认版本落库（用户看过提示后调用）。"""
    cfg = load_config().get(CFG_KEY) or {}
    _save(dict(cfg, seen_version=latest))


def _save(payload: dict) -> None:
    cfg = load_config()
    cfg[CFG_KEY] = payload
    save_config(cfg)
