"""76 家厂商注册表：渠道路由的模型/凭据元数据（数据源自 dsh-xdpool）。

这里只保留 ``load_providers``——aggregate（渠道路由）与 context_budget
（模型上下文预算）依赖它。原「免费可调用 API」展示页已按需求移除，
注册表本身仍是聚合渠道接入的底座。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).parent / "data" / "providers-registry.json"


# （load_providers 定义在文件尾部：内置注册表 + 自定义端点合并视图）

# ---------------------------------------------------------------------------
# 自定义 OpenAI 兼容端点（用户在面板里加的任意厂商，热生效）
# ---------------------------------------------------------------------------

CUSTOM_PATH = Path.home() / ".wbspy" / "custom-providers.json"
import re as _re

_SLUG = _re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")


def load_custom() -> list[dict]:
    if CUSTOM_PATH.exists():
        try:
            data = json.loads(CUSTOM_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, OSError):
            return []
    return []


def _save_custom(entries: list[dict]) -> None:
    CUSTOM_PATH.parent.mkdir(parents=True, exist_ok=True)
    CUSTOM_PATH.write_text(json.dumps(entries, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    try:
        import os
        os.chmod(CUSTOM_PATH, 0o600)
    except OSError:
        pass


class CustomProviderError(ValueError):
    """自定义端点参数校验失败（webui 转 400）。"""


def add_custom(name: str, base_url: str, models, pid: str = "",
               website: str = "") -> dict:
    """新增一个 OpenAI 兼容自定义端点。Key 走 aggregate.save_key 另存。

    models 可传 ``[{"id": ...}]`` 列表或逗号分隔字符串；返回规范化后的条目。
    """
    pid = (pid or "").strip().lower()
    if not pid:
        # 未指定 ID 时从名称/域名生成稳定 slug
        seed = (name or base_url).lower()
        seed = _re.sub(r"https?://", "", seed).split("/")[0]
        pid = _re.sub(r"[^a-z0-9]+", "-", seed).strip("-")[:32] or "custom"
    if not _SLUG.match(pid):
        raise CustomProviderError(
            f"渠道 ID「{pid}」不合法：仅允许小写字母/数字/-/_，3-40 字符")
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise CustomProviderError(f"baseUrl 必须以 http(s):// 开头：{base_url}")
    if "{" in base_url:
        raise CustomProviderError("baseUrl 暂不支持 {account_id} 占位符")
    if isinstance(models, str):
        models = [m.strip() for m in models.replace("，", ",").split(",") if m.strip()]
    models = [{"id": str(m.get("id") if isinstance(m, dict) else m),
               "name": (m.get("name") if isinstance(m, dict) else None)
                       or str(m.get("id") if isinstance(m, dict) else m),
               "contextWindow": (m.get("contextWindow") if isinstance(m, dict) else None)}
              for m in (models or [])]
    models = [m for m in models if m["id"]]
    if not models:
        raise CustomProviderError("至少填写一个模型 ID（逗号分隔）")

    registry_ids = {p.get("id") for p in _registry_only()}
    if pid in registry_ids:
        raise CustomProviderError(
            f"渠道 ID「{pid}」与内置注册表冲突，换一个（如 {pid}-custom）")

    entries = load_custom()
    entries = [e for e in entries if e.get("id") != pid]
    entry = {"id": pid, "name": (name or pid).strip(),
             "category": "apikey", "format": "openai-chat",
             "baseUrl": base_url, "website": website,
             "auth": {"kind": "apiKey"},
             "models": models, "custom": True}
    entries.append(entry)
    _save_custom(entries)
    invalidate()
    return entry


def remove_custom(pid: str) -> bool:
    entries = load_custom()
    kept = [e for e in entries if e.get("id") != pid]
    if len(kept) == len(entries):
        return False
    _save_custom(kept)
    invalidate()
    return True


def _registry_only() -> list[dict]:
    with open(DATA_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def invalidate() -> None:
    """注册表变更后清缓存（add/remove 已自动调用；直接改文件后需手动调）。

    同时清 aggregate 的模型索引——网关目录即时刷新的关键。
    """
    if hasattr(load_providers, "cache_clear"):
        load_providers.cache_clear()
    try:
        from . import aggregate
        aggregate._INDEX = None
    except Exception:
        pass


@lru_cache(maxsize=1)
def load_providers() -> list[dict]:
    """内置 76 家注册表 + 用户自定义端点（custom-providers.json）合并视图。

    自定义条目带 ``custom: True`` 标记；与内置 ID 冲突的自定义条目会被
    add_custom 拒绝，历史文件里的冲突条目此处跳过。
    """
    registry = _registry_only()
    known = {p.get("id") for p in registry}
    custom = [e for e in load_custom()
              if e.get("id") and e["id"] not in known]
    return registry + custom
