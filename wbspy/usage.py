"""用量账本：请求 / token / 换号救回 / 错误，按天持久化 + CSV 导出。

对应原版 WorkBuddy-Switch 的 usage.mjs / analytics.ts 的核心统计面。
线程安全；数据落 ~/.wbspy/usage.json（按天分桶，保留最近 90 天）。
"""

from __future__ import annotations

import csv
import io
import json
import threading
import time
from pathlib import Path

USAGE_PATH = Path.home() / ".wbspy" / "usage.json"
RETENTION_DAYS = 90
RECENT_WINDOW_S = 600            # 最近 10 分钟滑动窗口（瞬时封控/中断检测）


class UsageLedger:
    def __init__(self, path: Path = USAGE_PATH):
        import collections
        self.path = path
        self._lock = threading.Lock()
        self._today = time.strftime("%Y-%m-%d")
        self._data: dict = self._load()
        self._recent: collections.deque = collections.deque()  # (ts, 0|1)

    # -- 持久化 --------------------------------------------------------------

    def _load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {}

    def _save(self) -> None:
        import os
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)          # 原子替换，防写一半损坏丢统计
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _roll(self) -> dict:
        today = time.strftime("%Y-%m-%d")
        if today != self._today:
            self._today = today
            cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - RETENTION_DAYS * 86400))
            self._data = {k: v for k, v in self._data.items() if k >= cutoff}
        return self._data.setdefault(today, {
            "requests": 0, "errors": 0, "failover_saves": 0,
            "prompt_tokens": 0, "completion_tokens": 0,
            "by_model": {}, "by_provider": {},
        })

    # -- 记录 ------------------------------------------------------------------

    def record(self, *, model: str = "", provider: str = "", account: str = "",
               prompt_tokens: int = 0, completion_tokens: int = 0,
               failover: bool = False, error: str = "") -> None:
        with self._lock:
            day = self._roll()
            day["requests"] += 1
            if error:
                day["errors"] += 1
            if failover:
                day["failover_saves"] += 1
            day["prompt_tokens"] += prompt_tokens
            day["completion_tokens"] += completion_tokens
            if model:
                slot = day["by_model"].setdefault(model, {"requests": 0, "tokens": 0})
                slot["requests"] += 1
                slot["tokens"] += prompt_tokens + completion_tokens
            if provider or account:
                slot = day["by_provider"].setdefault(provider or account,
                                                     {"requests": 0, "tokens": 0})
                slot["requests"] += 1
                slot["tokens"] += prompt_tokens + completion_tokens
            self._recent.append((time.time(), 1 if error else 0, error or ""))
            self._save()

    def recent_stats(self, window_s: int = RECENT_WINDOW_S) -> dict:
        """最近 window_s 秒内的网关请求/错误（内存滑动窗口，重启清零）。

        用于概览页「最近几分钟可用率」：瞬时封控（上游 403）、服务中断
        这类「7 日均值看不见」的硬故障在此现形。errors_by_code 给诊断页
        错误分布（哪种错误码各几次）。
        """
        with self._lock:
            cutoff = time.time() - window_s
            while self._recent and self._recent[0][0] < cutoff:
                self._recent.popleft()
            by_code: dict[str, int] = {}
            for _, is_err, code in self._recent:
                if is_err:
                    by_code[code or "unknown"] = by_code.get(code or "unknown", 0) + 1
            total = len(self._recent)
            errors = sum(e for _, e, _c in self._recent)
        return {"requests": total, "errors": errors,
                "errors_by_code": by_code, "window_s": window_s}

    def availability(self, bucket_s: int = 300, buckets: int = 36) -> list[dict]:
        """DeepSeek 状态页风格的可用率分桶：最近 buckets 个 bucket_s 秒窗口。

        由内存滑动窗口推导（重启清零）；空窗桶 requests=0（前端画灰色）。
        每桶 {"t": 窗口起点 ts, "requests": N, "errors": M}，共 buckets 项
        （默认 36 × 300s = 近 3 小时）。
        """
        with self._lock:
            now = time.time()
            cutoff = now - bucket_s * buckets
            while self._recent and self._recent[0][0] < cutoff:
                self._recent.popleft()
            t0 = int(now // bucket_s) * bucket_s - (buckets - 1) * bucket_s
            out = [{"t": t0 + i * bucket_s, "requests": 0, "errors": 0}
                   for i in range(buckets)]
            for ts, is_err, _code in self._recent:
                i = (int(ts) - t0) // bucket_s
                if 0 <= i < buckets:
                    out[i]["requests"] += 1
                    if is_err:
                        out[i]["errors"] += 1
        return out

    def window_detail(self, t0: int, bucket_s: int = 300) -> dict:
        """单个 5 分钟窗口的统计（供故障窗口报告：红条点击时取数）。

        t0 为窗口起点（epoch 秒，需对齐 bucket_s 边界）；窗口已滑出内存
        时 requests/errors 均为 0，errors_by_code 含该窗口的错误码分布。
        """
        with self._lock:
            lo, hi = int(t0), int(t0) + bucket_s
            requests = errors = 0
            by_code: dict[str, int] = {}
            for ts, is_err, code in self._recent:
                if lo <= ts < hi:
                    requests += 1
                    if is_err:
                        errors += 1
                        by_code[code or "unknown"] = by_code.get(code or "unknown", 0) + 1
        return {"requests": requests, "errors": errors, "errors_by_code": by_code}

    # -- 读取 / 导出 ------------------------------------------------------------

    def summary(self, days: int = 7) -> dict:
        with self._lock:
            keys = sorted(self._data.keys())[-days:]
            return {k: self._data[k] for k in keys}

    def to_csv(self, days: int = 90) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["date", "requests", "errors", "failover_saves",
                         "prompt_tokens", "completion_tokens"])
        with self._lock:
            for key in sorted(self._data.keys())[-days:]:
                d = self._data[key]
                writer.writerow([key, d.get("requests", 0), d.get("errors", 0),
                                 d.get("failover_saves", 0), d.get("prompt_tokens", 0),
                                 d.get("completion_tokens", 0)])
        return buf.getvalue()


LEDGER = UsageLedger()


def estimate_tokens(messages: list) -> int:
    """粗估 prompt tokens（中英混合约 2.2 字符/ token）。

    tool_calls 的 arguments 必须计入：coding 会话里工具调用参数与
    工具结果常占大头（0.8MB 会话实测），漏算会让上下文预算误判
    「裁剪后已达标」，真实请求却超上游限制吃 11148。
    """
    total = 0
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(len(p.get("text", "")) for p in content if isinstance(p, dict))
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {} if isinstance(tc, dict) else {}
            total += len(str(fn.get("arguments") or "")) + len(str(fn.get("name") or ""))
    return int(total / 2.2)
