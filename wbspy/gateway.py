"""本机 OpenAI 兼容网关（FastAPI）。

统一端点，三类模型同池路由：

* ``workbuddy:*``               — WorkBuddy 账号池（多账号轮换容错）
* ``<provider>/<model>``         — 76 家聚合渠道（按 key 路由，OpenAI 兼容透传）
* 纯模型名（无前缀）              — 兼容写法，等价 ``workbuddy:<model>``
* 兼容旧 id：``cn:*`` / ``global:*`` 仍按账号池路由（旧客户端配置不断）

端点：

* ``GET  /healthz``          健康检查 + 账号池状态
* ``GET  /v1/models``        聚合模型目录（账号池 + 聚合渠道，含配置状态）
* ``POST /v1/chat/completions``  对话（流式 SSE，自动换号/路由）
* ``POST /v1/embeddings``    向量（bge-m3 / hunyuan-embedding）

安全：默认只绑 127.0.0.1；可在配置里设 ``api_key`` 启用 Bearer 校验。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Iterator

from fastapi import (FastAPI, Header, HTTPException, Request,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import aggregate, convert
from .context_budget import trim as trim_context
from .pool import AccountPool
from .store import load_config
from .usage import LEDGER, estimate_tokens
from .upstream import EMBEDDING_MODELS, UpstreamError

MODEL_TTL_SEC = 300


def _key_ok(presented: str, key: str) -> bool:
    """网关密钥比对（HTTP 中间件与 WebSocket 握手共用同一套逻辑）。

    ``key`` 为空表示未启用鉴权（--allow-insecure），一律放行。接受
    ``Bearer <key>`` 与裸 key 两种写法，比较前去掉首尾空白。
    """
    if not key:
        return True
    return (presented or "").strip() in (f"Bearer {key}", key)


def _presented_key(raw: str) -> str:
    """从 ``Authorization`` / ``X-Wbspy-Key`` 的值里剥掉 Bearer 前缀。"""
    raw = (raw or "").strip()
    return raw[7:].strip() if raw[:7].lower() == "bearer " else raw

# ── 历史缓存（进程内）─────────────────────────────────────────────────
# 冷加载要 60~100 秒（云端重放整个 session/load），客户端进会话等不起。
# 首次仍是异步任务；跑完后把结果放进进程内缓存，300 秒内再进直接 200 秒开。
HIST_TTL_SEC = 300          # 缓存有效期
# 历史缓存落盘目录：内存里的缓存同时写一份到 tmp/，进程重启即清空。
# 目的：网关重启后不必从头拉云端（冷加载 60~100s），同一次「会话期」内
# 内存被 LRU 淘汰的条目也能从磁盘捞回来。跨重启一律不保留——缓存的是
# 可能已变的会话内容，陈旧数据比没有更危险。
HIST_TMP_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "tmp", "hist")
HIST_MAX_ENTRIES = 20       # 最多缓存多少个会话（LRU 淘汰最旧）
HIST_MAX_BYTES = 5 * 1024 * 1024   # 单条超过 5MB 不缓存（内存保护）


def _fb_groups() -> list:
    """容灾组配置（config gateway.fallback_groups，热读）：[{name, keyword}]。

    用户按关键词（如 deepseek）圈一组互为备胎的模型；调用组内模型整体
    挂掉时自动降级组内其他可用模型（见 chat 端点 _try_fallback）。
    """
    try:
        v = (load_config().get("gateway") or {}).get("fallback_groups")
    except Exception:
        return []
    return v if isinstance(v, list) else []


def _payload_has_image(payload: dict) -> bool:
    """消息里是否携带图片 part（判定逻辑与 strip_images 同源）。"""
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return False
    for m in msgs:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and (p.get("type") in ("image_url", "image")
                                            or isinstance(p.get("image_url"), (str, dict))):
                    return True
    return False


def capability_guard(rows: list | None, model_id: str, raw: dict) -> None:
    """池泳道请求前的能力闸（语义对齐 dsh-xdpool 的 ChannelRequestError）。

    目录**明说**做不了的事就明 400——带图打纯文本模型、发不支持的推理
    档位，都直接给客户端人话错误，而不是把请求原样扔给上游收 11128 /
    11133 谜语（xdpool：「502 读起来像上游宕机，真正被拒的是用户发的图」）。
    目录没数据（行不存在 / 字段缺省）一律放行——未知不编造。
    """
    row = None
    for r in rows or []:
        if isinstance(r, dict) and r.get("id") == model_id:
            row = r
            break
    if row is None:
        return
    effort = raw.get("reasoning_effort")
    efforts = row.get("supported_efforts")
    if (isinstance(effort, str) and effort
            and isinstance(efforts, list) and efforts
            and effort not in efforts):
        raise UpstreamError(
            400, "effort_unsupported",
            f"模型 {model_id.split(':', 1)[-1]} 声明支持的推理强度为 "
            f"{'、'.join(efforts)}，收到 reasoning_effort: {effort}。请换档或不传该参数。")
    if row.get("supports_images") is False and _payload_has_image(raw):
        raise UpstreamError(
            400, "model_vision_unsupported",
            f"模型 {model_id.split(':', 1)[-1]} 不支持图片输入，但请求携带了图片。"
            "请改用视觉模型或不传图。")


def strip_images(payload: dict) -> tuple[dict, int]:
    """视觉透传关闭时剥掉消息里的图片 part，换文字占位（对齐原版
    `[image unavailable]` 思路——宁可明说图没了，不发假占位骗模型）。

    返回 (新 payload, 剥掉的图数)；content 为字符串或无图的消息零改动。
    """
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return payload, 0
    out: list = []
    dropped = 0
    for m in msgs:
        c = m.get("content") if isinstance(m, dict) else None
        if not isinstance(c, list):
            out.append(m)
            continue
        parts: list = []
        changed = False
        for p in c:
            if isinstance(p, dict) and (p.get("type") in ("image_url", "image")
                                        or isinstance(p.get("image_url"), (str, dict))):
                dropped += 1
                changed = True
                parts.append({"type": "text", "text": "（图片已省略：网关视觉透传已关闭）"})
            else:
                parts.append(p)
        out.append({**m, "content": parts} if changed else m)
    return ({**payload, "messages": out}, dropped) if dropped else (payload, 0)


_MODEL_FIELD_RE = re.compile(rb'"model"\s*:\s*"(?:[^"\\]|\\.)*"')


def _sse_stream(resp, show_model: str) -> Iterator[bytes]:
    """流式透传，但把每个 SSE 块 JSON 的 model 字段改写为客户端请求的模型名。

    上游会对模型做别名/改名（如 deepseek-v4.1-flash → …-latest 后缀），容灾
    降级也会换模型——客户端一旦看到响应 model 与自己配置的不一致，就会判定
    「模型已切换」并中断整个会话（Trae 等客户端实测行为）。因此流块里的
    model 一律改写为客户端视图；实际执行的模型以 X-Wbspy-Fallback /
    X-Wbspy-Account 响应头、网关日志与用量账本为准。

    按行对原始字节做正则改写（不做 json 往返，省 CPU 且不动其余字段）；
    JSON 字符串值内的引号恒为转义形态，正则只会命中真正的 "model": 键。
    """
    want = b'"model":"' + show_model.encode("utf-8") + b'"'
    for raw in resp.iter_lines():
        if not raw:
            continue
        line = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
        if line.startswith(b"data:") and b'"model"' in line:
            line = _MODEL_FIELD_RE.sub(lambda _: want, line, count=1)
        yield line + b"\n\n"


def _sse_aggregate(resp, route_model: str) -> dict:
    """上游强制流式 → 聚合 SSE 块为完整 chat.completion（对齐参考实现）。"""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    usage: dict | None = None
    finish = ""
    model = route_model
    cid = ""
    for raw_line in resp.iter_lines(decode_unicode=True):
        if not raw_line or not str(raw_line).startswith("data:"):
            continue
        data = str(raw_line)[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        cid = chunk.get("id") or cid
        model = chunk.get("model") or model
        if chunk.get("usage"):
            usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or ch.get("message") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    message: dict = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    body = {"id": cid or "wbspy-agg", "model": model, "object": "chat.completion",
            "created": int(time.time()),
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish or "stop"}],
            "usage": usage or {}}
    return body


def create_app(pool: AccountPool, api_key: str = "") -> FastAPI:
    app = FastAPI(title="wbspy gateway", docs_url=None, redoc_url=None)

    # 浏览器插件（DSH Web / 本地页面）跨域直连网关需要 CORS。
    # 只放行常见的本地与局域网来源，凭据走 Authorization 头而非 cookie。
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["X-Agent-Conversation", "X-Wbspy-Account"],
        max_age=86400,
    )

    # ── FTP 桥接（只读）─────────────────────────────────────────────────
    # 把云端会话产出文件映射成 ftp://<网关>:2121/ftp共享/<标题 (会话ID)>/
    # 纯只读：能列目录、能下载，删除/改名/上传一律 550。
    # 由 WBSPY_FTP_PORT 控制（默认 2121，设 0 关闭）。随进程启停。
    from . import ftp_bridge as _ftp
    try:
        _ftp_port = int(os.environ.get("WBSPY_FTP_PORT", "2121"))
    except ValueError:
        _ftp_port = 2121
    _ftp.API_KEY = api_key
    app.state.ftp_server = _ftp.start(_ftp_port)

    # 历史缓存 tmp 目录：启动即清空，保证不跨重启复用陈旧缓存。
    # 这里内联实现（而非调用下方定义的 _hist_tmp_init），因为该函数定义在
    # create_app 更靠后的位置，此刻尚未绑定。
    try:
        import shutil as _sh
        if os.path.isdir(HIST_TMP_DIR):
            _sh.rmtree(HIST_TMP_DIR, ignore_errors=True)
        os.makedirs(HIST_TMP_DIR, exist_ok=True)
    except Exception as _exc:                            # noqa: BLE001
        _gw_log(f"[history] tmp 初始化失败（将仅用内存）：{_exc}")

    app.state.model_cache: list[dict] = []
    # 历史加载是冷任务（云端重放需 60~100s），浏览器等不住：
    # 首次请求异步启动并返回 202 + 任务id，前端轮询。
    app.state.hist_jobs: dict = {}
    # 历史缓存：conv_id -> {"data", "at", "size"}，OrderedDict 做 LRU
    # （命中/写入都 move_to_end，超 HIST_MAX_ENTRIES 从最旧端淘汰）。
    # 另配一把锁：后台 worker 线程写、请求线程读，避免并发改字典。
    app.state.hist_cache: "OrderedDict[str, dict]" = OrderedDict()
    app.state.hist_cache_lock = threading.Lock()
    app.state.hist_stats = {"hits": 0, "misses": 0, "evictions": 0,
                           "skipped_too_big": 0, "invalidated": 0,
                           "tmp_hits": 0}
    # 驱动层 -> 网关缓存的回调：AcpAgent.invalidate_history(conv_id) 走这里。
    # 在 create_app 里注册（此时 _hist_cache_invalidate 尚未定义，用闭包延迟解析）。
    from . import acp_agent as _acpmod

    def _hist_hook(conv_id: str | None = None) -> Any:
        if conv_id:
            return _hist_cache_invalidate(conv_id)
        return _hist_invalidate_all()

    _acpmod.AcpAgent.history_invalidator = staticmethod(_hist_hook)
    app.state.hist_invalidator = _hist_hook
    app.state.model_cached_at = 0.0
    app.state.gw_key = api_key                    # 网页设置端点热更新直接改这里
    # 对外网关开关（config gateway.enabled，网页端点热更新直接改这里）：
    # 关闭后 /v1/* 一律 404，/api/* 管理界面与 /healthz 不受影响
    app.state.gw_enabled = bool(
        (load_config().get("gateway") or {}).get("enabled", True))
    # 聚合渠道模型注入开关（config gateway.aggregate，网页端点热更新直接改这里）：
    # 关闭后 /v1/models 只暴露账号池模型，目录清爽
    app.state.gw_aggregate = bool(
        (load_config().get("gateway") or {}).get("aggregate", True))
    # 视觉透传开关（config gateway.vision，默认开）：开启时 /v1/models 目录行
    # 带视觉能力声明（input: ["text","image"]，对齐原版 channel-pack 网关出站
    # 约定，客户端据此放行传图），消息里的图片 part 原样透传上游；关闭时
    # 目录不声明、图片 part 剥成文字占位（上游零图片流量）。
    app.state.gw_vision = bool(
        (load_config().get("gateway") or {}).get("vision", True))
    # 记忆注入开关（config gateway.memory_inject，默认开）：workbuddy 泳道对话
    # 在选号后拉该账号的服务端记忆（foryou_prompt，见 memory.py），插入 system
    # 消息——手机端让 AI「记住」的事跨端生效。失败静默不阻塞对话。
    app.state.gw_memory = bool(
        (load_config().get("gateway") or {}).get("memory_inject", True))
    # 网关运行日志（与自动化共用网页日志抽屉 /api/logs）
    app.state.auto_log: list[str] = []
    app.state.auto_total = 0

    def _gw_log(msg: str) -> None:
        app.state.auto_log.append(f"{time.strftime('%H:%M:%S')}  {msg}")
        del app.state.auto_log[:-200]
        app.state.auto_total += 1
    app.state.gw_log = _gw_log

    # -- 客户端调试日志：每个 /v1/* 请求的来龙去脉（环形缓冲 300 条）----------
    app.state.req_log: list[dict] = []
    app.state.gw_debug = bool((load_config().get("gateway") or {}).get("debug", True))

    def _dbg(entry: dict) -> None:
        """调试模式关闭时只记 4xx/5xx（排障底线），打开时全量记录。"""
        if not app.state.gw_debug and entry.get("status", 0) < 400:
            return
        entry = {"t": time.strftime("%H:%M:%S"), **entry}
        app.state.req_log.append(entry)
        del app.state.req_log[:-300]
    app.state.gw_dbg = _dbg

    def _client_ip(request) -> str:
        return (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "?"))

    def _mask(presented: str) -> str:
        """密钥脱敏：只留前 8 后 4，中间打码（能认出是哪个 key，又不泄密）。"""
        s = (presented or "").strip()
        if not s:
            return "（未带密钥）"
        if len(s) <= 14:
            return s[:4] + "****"
        return s[:8] + "****" + s[-4:]

    async def _body_digest(request) -> str:
        """请求体摘要（不存全文）：model、消息条数、最后一条消息预览、字节数。"""
        try:
            raw = await request.body()
        except Exception:
            return "（body 读取失败）"
        if not raw:
            return "（无 body）"
        try:
            j = json.loads(raw)
        except ValueError:
            return f"非 JSON：{raw[:120]!r}（{len(raw)}B）"
        if not isinstance(j, dict):
            return f"JSON {type(j).__name__}（{len(raw)}B）"
        msgs = j.get("messages")
        n = len(msgs) if isinstance(msgs, list) else 0
        last = ""
        if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict):
            last = str(msgs[-1].get("content"))[:140]
        return (f"model={j.get('model')} messages={n} stream={j.get('stream')} "
                f"last={last!r}（{len(raw)}B）")

    # 调试日志管理端点（本机管理界面，同 /api/* 不设网关密钥）
    @app.get("/api/debug-logs")
    def debug_logs() -> dict:
        return {"ok": True, "data": {"on": app.state.gw_debug,
                                     "logs": list(reversed(app.state.req_log[-300:]))}}

    @app.post("/api/debug-logs")
    async def debug_logs_toggle(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "请求须为 JSON 对象。")
        on = bool(body.get("on"))
        app.state.gw_debug = on
        from .store import save_config
        cfg = load_config()
        cfg.setdefault("gateway", {})["debug"] = on
        cfg["gateway"]["mobile_log_full"] = on   # 统一调试开关：手机侧同开
        save_config(cfg)
        _gw_log(f"调试日志已{'开启' if on else '关闭'}（配置已落盘）")
        return {"ok": True, "data": {"on": on}}

    @app.delete("/api/debug-logs")
    def debug_logs_clear() -> dict:
        app.state.req_log.clear()
        return {"ok": True}

    # 统一鉴权中间件：只保护 /v1/*（对外 OpenAI 服务）；/api/* 是本机管理
    # 界面，不被网关密钥锁死（公网防护由 _public_guard / 反向代理负责）。
    # 接受 Authorization: Bearer <key> 或 X-Wbspy-Key。
    @app.middleware("http")
    async def auth_middleware(request, call_next):
        path = request.url.path
        if not app.state.gw_enabled and path.startswith("/v1"):
            _dbg({"ip": _client_ip(request), "method": request.method, "path": path,
                  "status": 404, "auth": "（未带密钥）", "note": "网关已关闭（gateway_disabled）"})
            return JSONResponse(status_code=404,
                                content={"error": {"message": "网关已关闭（「网关」页可重新开启）。",
                                                   "type": "gateway_disabled"}})
        key = app.state.gw_key
        if key and path.startswith("/v1"):
            presented = request.headers.get("authorization", "") or \
                        request.headers.get("x-wbspy-key", "")
            if presented not in (f"Bearer {key}", key):
                _dbg({"ip": _client_ip(request), "method": request.method, "path": path,
                      "status": 401, "auth": _mask(presented),
                      "ua": request.headers.get("user-agent", "")[:120],
                      "body": await _body_digest(request),
                      "note": "✗ 密钥无效：客户端发的密钥与网关设置的不一致"
                              f"（本网关密钥长度 {len(key)}，对方发来长度 {len(presented.strip())}）"})
                # 运行日志同步记一条：调试开关关着时用户也能在网页看到原因
                _gw_log(f"✗ 客户端密钥校验失败（{_mask(presented) or '（空）'}，"
                        f"长度 {len(presented.strip())} vs 网关密钥长度 {len(key)}）"
                        f"——请到「网关」页复制完整访问密钥填入客户端。")
                # 响应体也必须人话：多数客户端只显示 error.message，401 一律
                # 渲染成「API 密钥无效」，message 里不写清楚用户就没处看真相。
                if not presented.strip():
                    msg = ("客户端没有发送访问密钥。请打开 wbspy 网页「网关」页复制"
                           "完整访问密钥，填入客户端的 API Key 配置。")
                else:
                    msg = ("客户端发送的访问密钥与网关设置的不一致。请打开 wbspy 网页"
                           "「网关」页复制完整访问密钥重新填入（注意 Bearer 前缀与"
                           "密钥全文，不要多空格）。")
                return JSONResponse(status_code=401,
                                    content={"error": {
                                        "message": msg,
                                        "type": "invalid_api_key",
                                        "gateway_key_len": len(key),
                                        "presented_key_len": len(presented.strip())}})
            # 密钥正确 → 记录请求与响应全貌（调试模式关闭则只记账不落盘）。
            # body 摘要必须在 call_next 之前取：流会被下游消费掉。
            digest = await _body_digest(request)
            t0 = time.time()
            try:
                response = await call_next(request)
            except Exception as exc:
                # 路由内未捕获异常：调试日志必须留痕（否则 500 无从排查）
                note = f"✗ 网关内部异常：{type(exc).__name__}: {exc}"[:200]
                _dbg({"ip": _client_ip(request), "method": request.method, "path": path,
                      "status": 500, "ms": int((time.time() - t0) * 1000),
                      "auth": _mask(presented),
                      "ua": request.headers.get("user-agent", "")[:120],
                      "body": digest, "note": note})
                _gw_log(f"网关内部异常 {path}：{note}")
                return JSONResponse(status_code=500,
                                    content={"error": {"message": "网关内部错误，详情见网页日志。",
                                                       "type": "internal_error"}})
            _dbg({"ip": _client_ip(request), "method": request.method, "path": path,
                  "status": response.status_code,
                  "ms": int((time.time() - t0) * 1000),
                  "auth": _mask(presented),
                  "ua": request.headers.get("user-agent", "")[:120],
                  "body": digest})
            return response
        try:
            return await call_next(request)
        except Exception as exc:                          # 未设密钥的 /v1 与 /api/* 同样兜底
            note = f"✗ 网关内部异常：{type(exc).__name__}: {exc}"[:200]
            _dbg({"ip": _client_ip(request), "method": request.method, "path": path,
                  "status": 500, "auth": "（未带密钥）", "note": note})
            _gw_log(f"网关内部异常 {path}：{note}")
            return JSONResponse(status_code=500,
                                content={"error": {"message": "网关内部错误，详情见网页日志。",
                                                   "type": "internal_error"}})

    # 鉴权统一由上方 auth_middleware 处理（Bearer 或 X-Wbspy-Key）。

    def _error(exc: UpstreamError) -> JSONResponse:
        # 上游账号凭据失效类错误绝不以 401/「密钥/凭据」字样透传——那是账号池
        # 内部的问题（自动换号已失败），客户端只会误以为自己的中转密钥坏了。
        if exc.kind == "auth":
            exc = UpstreamError(503, "upstream_account_unavailable",
                                "上游账号暂不可用（已自动换号与续期仍未成功）。"
                                "请到 wbspy 账号页检查各账号状态——红点即需重新网页授权。",
                                retry_after=60)
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"message": exc.message, "type": exc.code,
                               "code": exc.code,
                               **({"retry_after": exc.retry_after} if exc.retry_after else {})}},
            headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None,
        )

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "accounts": pool.status()}

    # ── 项目（Genie 项目）────────────────────────────────────────────────
    # 白盒逆向见 docs/protocols/projects-api.md。项目只是分组容器，
    # 真正干活仍由 ACP 驱动（/v1/chat/completions 的 model=agent:<会话id>）。
    def _project_client():
        from .acp_agent import pick_agent_doc
        from .projects import ProjectClient, ProjectError
        doc = pick_agent_doc(list(pool.documents.values()))
        if doc is None:
            raise ProjectError("auth", "账号池没有云端授权账号（consoleToken）", 428)
        tok = ((getattr(doc, "raw", {}) or {}).get("auth") or {}).get("consoleToken")
        return ProjectClient(tok), doc

    def _proj_err(exc: Exception) -> JSONResponse:
        from .projects import ProjectError
        status = getattr(exc, "status", 502) if isinstance(exc, ProjectError) else 502
        return JSONResponse({"error": {"message": str(exc),
                                       "type": "project_api"}}, status_code=status)

    @app.get("/v1/projects")
    def list_projects(page: int = 1, size: int = 50) -> Any:
        """项目列表。"""
        try:
            client, doc = _project_client()
            data = client.list(page=page, size=size)
            return JSONResponse({**data, "account": doc.uid[:12]})
        except Exception as exc:                         # noqa: BLE001
            return _proj_err(exc)

    @app.get("/v1/projects/{project_id}/conversations")
    def project_conversations(project_id: str, page: int = 1, size: int = 20,
                              order: str = "desc",
                              orderBy: str = "updatedAt") -> Any:  # noqa: N803
        """项目下的会话列表（子资源路径，字段已归一化 id/name）。"""
        try:
            client, _ = _project_client()
            return JSONResponse(client.conversations(project_id, page=page,
                                                     size=size, order=order,
                                                     order_by=orderBy))
        except Exception as exc:                         # noqa: BLE001
            return _proj_err(exc)

    @app.post("/v1/projects/{project_id}/conversations")
    async def create_project_conversation(project_id: str,
                                          request: Request) -> Any:
        """在项目下建会话（参数用 project_id 下划线，否则被静默忽略）。"""
        try:
            body = await request.json()
        except Exception:                                # noqa: BLE001
            body = {}
        prompt = str(body.get("prompt") or body.get("title") or "")
        try:
            client, _ = _project_client()
            data = client.create_conversation(
                project_id, prompt or "新会话",
                model=body.get("model") or "deepseek-r1")
            cid = data.get("id") or (data.get("session") or {}).get("sessionId")
            return JSONResponse({"conversation_id": cid,
                                 "session_id": (data.get("session") or {}).get("sessionId"),
                                 "link": data.get("link")
                                 or (data.get("session") or {}).get("link"),
                                 "project_id": project_id,
                                 "raw": {k: data.get(k) for k in
                                         ("id", "name", "status", "createdAt")}})
        except Exception as exc:                         # noqa: BLE001
            return _proj_err(exc)

    @app.get("/v1/projects/embed-token")
    def project_embed_token() -> Any:
        """取 Genie 短期嵌入票（不含长期凭据）。"""
        try:
            client, _ = _project_client()
            return JSONResponse(client.embed_token())
        except Exception as exc:                         # noqa: BLE001
            return _proj_err(exc)

    # ── 历史 / 文件 / 成员 ────────────────────────────────────────────────
    # 协议见 docs/protocols/collab-files-history.md
    def _agent_for() -> Any:
        from .acp_agent import pick_agent_doc
        doc = pick_agent_doc(list(pool.documents.values()))
        if doc is None:
            raise RuntimeError("账号池没有云端授权账号（consoleToken）")
        from .acp_agent import AcpAgent
        return AcpAgent(doc)

    def _agent_for_doc() -> Any:
        """取带 consoleToken 的账号（没有则 None，由调用方给 428）。"""
        from .acp_agent import pick_agent_doc
        return pick_agent_doc(list(pool.documents.values()))

    def _agent_err(exc: Exception) -> JSONResponse:
        status = getattr(exc, "status", 502) or 502
        return JSONResponse({"error": {"message": str(exc),
                                       "type": "agent_api"}}, status_code=status)

    # ── 历史缓存实现 ────────────────────────────────────────────────────
    # ── tmp 落盘层 ──
    def _hist_tmp_path(conv_id: str) -> str:
        safe = "".join(c if c.isalnum() or c in "-_" else "_"
                       for c in str(conv_id))[:80]
        return os.path.join(HIST_TMP_DIR, safe + ".json")

    def _hist_tmp_write(conv_id: str, data: dict, at: float) -> None:
        """把缓存条目原子写入磁盘（先写临时文件再 rename）。"""
        try:
            os.makedirs(HIST_TMP_DIR, exist_ok=True)
            payload = json.dumps({"at": at, "data": data},
                                 ensure_ascii=False, default=str)
            tmp = _hist_tmp_path(conv_id) + ".part"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, _hist_tmp_path(conv_id))
        except Exception as exc:                         # noqa: BLE001
            _gw_log(f"[history] tmp 写入失败 {str(conv_id)[:8]}…：{exc}")

    def _hist_tmp_read(conv_id: str) -> dict | None:
        """从磁盘捞缓存；不存在 / 损坏 / 过期都返回 None。"""
        path = _hist_tmp_path(conv_id)
        try:
            if not os.path.isfile(path):
                return None
            with open(path, encoding="utf-8") as fh:
                blob = json.load(fh)
            at = float(blob.get("at") or 0)
            if time.time() - at > HIST_TTL_SEC:
                try:
                    os.remove(path)
                except OSError:
                    pass
                return None
            data = blob.get("data")
            if not isinstance(data, dict):
                return None
            return {"data": data, "at": at,
                    "size": os.path.getsize(path)}
        except Exception:                                # noqa: BLE001
            return None

    def _hist_tmp_remove(conv_id: str) -> None:
        try:
            p = _hist_tmp_path(conv_id)
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass

    def _hist_cache_get(conv_id: str) -> dict | None:
        """读缓存并判 TTL；过期即删。命中会刷新 LRU 位置。"""
        now = time.time()
        with app.state.hist_cache_lock:
            ent = app.state.hist_cache.get(conv_id)
            if ent is not None:
                if now - ent["at"] > HIST_TTL_SEC:
                    app.state.hist_cache.pop(conv_id, None)
                    app.state.hist_stats["misses"] += 1
                    return None
                app.state.hist_cache.move_to_end(conv_id)  # LRU：最近用过的排后
                app.state.hist_stats["hits"] += 1
                return ent
        # 内存没有：回落磁盘（进程内被 LRU 淘汰过，但还在 TTL 内）
        disk = _hist_tmp_read(conv_id)
        if disk is not None:
            with app.state.hist_cache_lock:
                app.state.hist_cache[conv_id] = disk
                app.state.hist_cache.move_to_end(conv_id)
                while len(app.state.hist_cache) > HIST_MAX_ENTRIES:
                    victim, _ = app.state.hist_cache.popitem(last=False)
                    app.state.hist_stats["evictions"] += 1
                app.state.hist_stats["hits"] += 1
                app.state.hist_stats["tmp_hits"] = \
                    app.state.hist_stats.get("tmp_hits", 0) + 1
            return disk
        with app.state.hist_cache_lock:
            app.state.hist_stats["misses"] += 1
        return None

    def _hist_cache_put(conv_id: str, data: dict) -> bool:
        """写缓存（带体积与容量保护）。超过 HIST_MAX_BYTES 不缓存。"""
        try:
            size = len(json.dumps(data, ensure_ascii=False, default=str)
                       .encode("utf-8"))
        except Exception:                                # noqa: BLE001
            return False
        if size > HIST_MAX_BYTES:
            with app.state.hist_cache_lock:
                app.state.hist_stats["skipped_too_big"] += 1
            _gw_log(f"[history] {conv_id[:8]}… 结果 {size // 1024}KB 超 "
                    f"{HIST_MAX_BYTES // 1024 // 1024}MB，跳过缓存")
            return False
        now = time.time()
        with app.state.hist_cache_lock:
            app.state.hist_cache[conv_id] = {"data": data, "at": now,
                                             "size": size}
            app.state.hist_cache.move_to_end(conv_id)
            while len(app.state.hist_cache) > HIST_MAX_ENTRIES:
                victim, _ = app.state.hist_cache.popitem(last=False)
                app.state.hist_stats["evictions"] += 1
                _gw_log(f"[history] 缓存满 {HIST_MAX_ENTRIES} 条，淘汰 "
                        f"{victim[:8]}…")
                _hist_tmp_remove(victim)      # 内存被淘汰，磁盘也清掉
        # 落盘（在锁外做 IO，避免拖住其他请求）
        _hist_tmp_write(conv_id, data, now)
        return True

    def _hist_cache_invalidate(conv_id: str) -> bool:
        """清掉某会话历史缓存（发消息后调用，保证下次拉的是新的）。"""
        with app.state.hist_cache_lock:
            hit = app.state.hist_cache.pop(conv_id, None)
            if hit:
                app.state.hist_stats["invalidated"] += 1
            app.state.hist_jobs.pop(conv_id, None)   # 旧任务也一并作废
        _hist_tmp_remove(conv_id)                    # 磁盘也删，防止读回旧的
        return bool(hit)

    # 给 target 层（插件/发消息链路）用的统一入口：AcpAgent 实例方法
    def _hist_invalidate_all() -> int:
        with app.state.hist_cache_lock:
            n = len(app.state.hist_cache)
            app.state.hist_cache.clear()
        return n

    def _start_hist_job(conv_id: str, wait: float) -> dict:
        """后台线程跑 history，结果写进 app.state.hist_jobs。"""
        jobs = app.state.hist_jobs
        job = jobs.get(conv_id)
        if job and job.get("state") == "running":
            return job

        job = {"state": "running", "started": time.time(), "data": None,
               "error": None}
        jobs[conv_id] = job

        def worker():
            try:
                agent = _agent_for()
                data = agent.history(conv_id, max_wait=wait)
                data["conversation_id"] = conv_id
                job["data"] = data
                job["state"] = "done"
                # 冷加载成功后落缓存，300 秒内再进会话直接秒开
                _hist_cache_put(conv_id, data)
            except Exception as exc:                     # noqa: BLE001
                job["error"] = str(exc)
                job["state"] = "error"
            job["finished"] = time.time()

        threading.Thread(target=worker, daemon=True,
                         name=f"hist-{conv_id[:8]}").start()
        return job

    @app.get("/v1/conversations/{conv_id}/history")
    async def conversation_history(conv_id: str, wait: float = 90.0,
                                   blocking: int = 0,
                                   refresh: int = 0) -> Any:
        """历史消息（session/load 聚合），带进程内缓存。

        默认异步：返回 202 + {"state":"running"}，前端用 /history/status 轮询。
        命中缓存时**不走 202**，直接 200 + 完整数据，并带 cached=true 与
        cachedAt（服务端写入缓存的时间戳）。
        refresh=1 强制绕过缓存重新拉（先作废旧缓存再启动任务）。
        blocking=1 时才同步等到结果（curl/脚本调试用）。
        """
        if refresh:
            _hist_cache_invalidate(conv_id)
        else:
            ent = _hist_cache_get(conv_id)
            if ent is not None:
                body = dict(ent["data"])
                body["state"] = "done"
                body["cached"] = True
                body["cachedAt"] = ent["at"]
                body["age"] = round(time.time() - ent["at"], 1)
                # blocking 与否都立即返回——缓存命中没有等待理由
                return JSONResponse(body, headers={
                    "X-Wbspy-History-Cache": "hit",
                    "X-Wbspy-History-Age": f"{body['age']:.1f}"})
        job = _start_hist_job(conv_id, min(wait, 150.0))
        if not blocking:
            if job["state"] == "running":
                return JSONResponse({"state": "running", "job": "history",
                                     "conversation_id": conv_id}, status_code=202)
            body = dict(job.get("data") or {})
            body["state"] = job["state"]
            body["cached"] = False
            if job.get("error"):
                body["error"] = {"message": job["error"], "type": "history"}
            return JSONResponse(body)
        # blocking 模式：最多等 wait 秒
        deadline = time.time() + min(wait, 150.0)
        while time.time() < deadline and job["state"] == "running":
            await asyncio.sleep(0.5)
        if job["state"] == "running":
            return JSONResponse({"state": "running", "conversation_id": conv_id},
                                status_code=202)
        body = dict(job.get("data") or {})
        body["state"] = job["state"]
        if job.get("error"):
            body["error"] = {"message": job["error"], "type": "history"}
        return JSONResponse(body)

    @app.get("/v1/conversations/{conv_id}/history/status")
    def conversation_history_status(conv_id: str) -> Any:
        """轮询历史加载进度。"""
        job = app.state.hist_jobs.get(conv_id)
        if not job:
            return JSONResponse({"state": "none", "conversation_id": conv_id})
        if job["state"] == "running":
            return JSONResponse({"state": "running",
                                 "elapsed": round(time.time() - job["started"], 1)})
        if job["state"] == "error":
            return JSONResponse({"state": "error",
                                 "error": {"message": job.get("error") or ""}},
                                status_code=502)
        body = dict(job.get("data") or {})
        body["state"] = "done"
        body["cached"] = False            # 刚从冷任务跑完，不是缓存命中
        return JSONResponse(body)

    @app.api_route("/v1/conversations/{conv_id}/history/cache",
                   methods=["DELETE", "POST"])
    def conversation_history_cache_clear(conv_id: str) -> Any:
        """手动清掉某会话的历史缓存（下次 GET /history 重新冷拉）。

        DELETE 语义为主；同时接受 POST，方便只发 JSON 的客户端。
        """
        hit = _hist_cache_invalidate(conv_id)
        return JSONResponse({"ok": True, "conversation_id": conv_id,
                             "cleared": hit,
                             "remaining": len(app.state.hist_cache)})

    @app.get("/v1/conversations/history/cache/stats")
    def conversation_history_cache_stats() -> Any:
        """缓存状态（条目数 / 命中率 / 淘汰与跳过计数）。"""
        st = dict(app.state.hist_stats)
        total = st["hits"] + st["misses"]
        now = time.time()
        with app.state.hist_cache_lock:
            entries = [{"conversation_id": k, "age": round(now - v["at"], 1),
                        "size": v["size"]}
                       for k, v in app.state.hist_cache.items()]
        return JSONResponse({
            "ttl": HIST_TTL_SEC, "max_entries": HIST_MAX_ENTRIES,
            "max_bytes": HIST_MAX_BYTES, "entries": entries,
            "count": len(entries),
            "stats": dict(st, hit_rate=round(st["hits"] / total, 3)
                          if total else 0.0)})

    @app.get("/v1/conversations/{conv_id}/files")
    async def conversation_files(conv_id: str, path: str = "/workspace",
                                 depth: int = 2) -> Any:
        """列沙箱目录。"""
        from .acp_agent import AcpError
        try:
            agent = _agent_for()
            entries = await run_in_threadpool(agent.list_files, conv_id, path,
                                              min(max(depth, 1), 4))
            return JSONResponse({"path": path, "count": len(entries),
                                 "entries": entries})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "files"}},
                                502)

    @app.get("/v1/conversations/{conv_id}/file")
    async def conversation_file(conv_id: str, path: str = "") -> Any:
        """读沙箱单个文件，流式返回原始字节。"""
        from .acp_agent import AcpError
        if not path:
            return JSONResponse({"error": {"message": "缺少 path 参数"}},
                                status_code=400)
        try:
            agent = _agent_for()
            content, ctype = await run_in_threadpool(agent.read_file, conv_id, path)
            return Response(content=content, media_type=ctype)
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "file"}},
                                502)

    @app.get("/v1/projects/{project_id}/members")
    async def project_members(project_id: str) -> Any:
        """项目成员与加入方式。"""
        from .acp_agent import AcpError
        try:
            agent = _agent_for()
            members = await run_in_threadpool(agent.project_members, project_id)
            try:
                entry = await run_in_threadpool(agent.project_join_entry, project_id)
            except Exception:                            # noqa: BLE001
                entry = {}
            return JSONResponse({**members, "join": entry})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "members"}},
                                502)

    # ── 任务协作（会话成员 = APP 里的「加号」）──────────────────────────────
    @app.get("/v1/conversations/{conv_id}/members")
    async def task_members(conv_id: str) -> Any:
        """任务成员列表（task.owner / task.collaborator）。"""
        from .acp_agent import AcpError
        try:
            agent = _agent_for()
            data = await run_in_threadpool(agent.task_members, conv_id)
            return JSONResponse({**data, "conversation_id": conv_id})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "members"}},
                                502)

    @app.post("/v1/conversations/{conv_id}/members")
    async def task_invite(conv_id: str, request: Request) -> Any:
        """把人加进任务（点加号）。body: {projectId, inviteeUid}。

        仅任务 owner 能加，否则 403。对已在任务里的人是幂等的。
        """
        from .acp_agent import AcpError
        try:
            body = await request.json()
        except Exception:                                # noqa: BLE001
            body = {}
        pid = str(body.get("projectId") or body.get("project_id") or "")
        uid = str(body.get("inviteeUid") or body.get("invitee_uid")
                  or body.get("userId") or "")
        if not pid or not uid:
            return JSONResponse({"error": {"message": "需要 projectId 与 inviteeUid"}},
                                status_code=400)
        try:
            agent = _agent_for()
            data = await run_in_threadpool(agent.task_invite, conv_id, pid, uid)
            return JSONResponse({"ok": True, "member": data,
                                 "conversation_id": conv_id})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "invite"}},
                                502)

    @app.delete("/v1/conversations/{conv_id}/members/{user_id}")
    async def task_remove_member(conv_id: str, user_id: str) -> Any:
        """把成员移出任务（仅 owner）。"""
        from .acp_agent import AcpError
        try:
            agent = _agent_for()
            data = await run_in_threadpool(agent.task_remove_member, conv_id, user_id)
            return JSONResponse({"ok": True, "data": data,
                                 "conversation_id": conv_id})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "remove"}},
                                502)

    @app.post("/v1/conversations/{conv_id}/invite-link")
    async def task_invite_link(conv_id: str, request: Request) -> Any:
        """生成任务邀请链接（可选 body.expiresIn 秒）。"""
        from .acp_agent import AcpError
        try:
            body = await request.json()
        except Exception:                                # noqa: BLE001
            body = {}
        exp = body.get("expiresIn")
        try:
            agent = _agent_for()
            data = await run_in_threadpool(
                agent.task_invite_link, conv_id,
                int(exp) if exp else None)
            return JSONResponse({**data, "conversation_id": conv_id})
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc), "type": "invite_link"}},
                                502)

    @app.get("/v1/agent/models")
    async def agent_models(refresh: int = 0, authorization: str = Header("")) -> Any:
        """**本地 ACP agent 可用模型清单**（不是上游模型目录）。

        注意与 ``GET /v1/models`` 区分：那个是账号池 + 聚合渠道的上游
        模型目录（路由键 ``workbuddy:*`` / ``<provider>/<model>``）；本端点
        列的是「官方智能体（ACP 驱动）自身可选的模型」，数据来自
        ``session/new`` 回包里的 ``result.models``，按账号缓存 600 秒。

        参数 ``refresh=1`` 绕过缓存强制重新探测。
        """
        doc = _agent_for_doc()
        if doc is None:
            return JSONResponse({"error": {
                "message": "账号池没有云端授权账号（consoleToken），"
                           "先在面板做短信授权。",
                "type": "agent_no_account"}}, status_code=428)
        from .acp_agent import AcpAgent, AcpError
        try:
            agent = AcpAgent(doc)
            data = await run_in_threadpool(agent.list_models, bool(refresh))
        except AcpError as exc:
            return _agent_err(exc)
        except Exception as exc:                         # noqa: BLE001
            return JSONResponse({"error": {"message": str(exc),
                                           "type": "agent_models"}},
                                status_code=502)
        # 精简字段给客户端（完整对象保留在 models_full 里，含 token 上限等）
        brief = [{"id": m.get("id"), "name": m.get("name"),
                  "vendor": m.get("vendor"),
                  "descriptionZh": m.get("descriptionZh"),
                  "supportsReasoning": m.get("supportsReasoning"),
                  "supportsToolCall": m.get("supportsToolCall")}
                 for m in data["models"]]
        return JSONResponse({
            "object": "list",
            "source": "local-agent",
            "note": "本地 ACP agent 可用模型（session/new 实测清单）；"
                    "上游模型目录见 GET /v1/models",
            "account": str(getattr(doc, "uid", ""))[:12],
            "cached": data.get("cached", False),
            "cachedAt": data.get("cachedAt"),
            "age": data.get("age"),
            "ttl": __import__("wbspy.acp_agent", fromlist=["MODEL_TTL_SEC"])
                     .MODEL_TTL_SEC,
            "currentModelId": data.get("currentModelId"),
            "count": data.get("count", len(brief)),
            "data": brief,
            "models_full": data["models"],
        })

    @app.get("/v1/wb/conversations")
    def wb_conversations(request: Request) -> JSONResponse:
        """只读：各账号在 WorkBuddy 的云端对话列表（console 面）。

        每个有 consoleToken 的账号各拉一页；?uid=<账号uid前缀或全量> 过滤
        单个账号，?size=N 每账号条数（默认 20）。只 GET 不写——发起对话
        以后再说。单账号失败不影响其余账号（errors 里留痕）。
        """
        from .acp_agent import AcpAgent, pick_agent_doc
        uid_filter = (request.query_params.get("uid") or "").lower()
        try:
            size = max(1, min(int(request.query_params.get("size") or 20), 100))
        except ValueError:
            size = 20
        out, errors = [], []
        for doc in list(pool.documents.values()):
            raw = getattr(doc, "raw", {}) or {}
            uid = str(getattr(doc, "uid", "") or
                      ((raw.get("account") or {}).get("uid") or ""))
            if uid_filter and uid_filter not in uid.lower():
                continue
            if not ((raw.get("auth") or {}).get("consoleToken")):
                errors.append({"uid": uid[:12], "error": "无 consoleToken（未短信授权）"})
                continue
            try:
                convs = AcpAgent(doc).list_conversations(size)
            except Exception as exc:                  # noqa: BLE001
                errors.append({"uid": uid[:12], "error": repr(exc)})
                continue
            out.append({
                "uid": uid,
                "nickname": (raw.get("account") or {}).get("nickname") or "",
                "conversations": [{
                    "id": c.get("id"),
                    "title": c.get("title") or c.get("name"),
                    "updated_at": c.get("updatedAt") or c.get("updated_at"),
                    "agent": bool(c.get("link")),   # 有 link 即 ACP 智能体会话
                } for c in convs],
            })
        return JSONResponse({"object": "list", "count": len(out),
                             "accounts": out,
                             "errors": errors or None})
    @app.get("/v1/models")
    def models(authorization: str = Header("")) -> dict:
        now = time.time()
        if now - app.state.model_cached_at > MODEL_TTL_SEC:
            # 账号池模型：id 是路由键保持不动；官方计费倍率直接拼进显示名
            # （如「快速 0.15x」「Hy4（限时免费）」），任何客户端都可见；
            # 排序按倍率升序，限时免费最前
            def _with_rate(m: dict) -> str:
                base = m.get("name") or m["id"].split(":", 1)[-1]
                cm = m.get("credit_multiplier")
                if isinstance(cm, (int, float)) and not isinstance(cm, bool) and cm == 0:
                    return f"{base}（限时免费）"
                if isinstance(cm, (int, float)) and not isinstance(cm, bool):
                    return f"{base} {cm:.2f}x"
                return base

            def _cm_field(m: dict) -> dict:
                """倍率字段只认数值：上游给的脏字符串不进目录（防客户端再被坑）。"""
                v = m.get("credit_multiplier")
                return {"credit_multiplier": v} \
                    if isinstance(v, (int, float)) and not isinstance(v, bool) else {}

            def _vision_field(m: dict) -> dict:
                """视觉声明只给 WorkBuddy 系行；Cline/Qoder 行模型混杂不越权
                代言。字段名对齐原版网关出站（input: ["text","image"]）。
                逐模型判断（对齐 dsh-xdpool）：目录明说 supports_images=False
                （含 disabledMultimodal 否定拼法）就不声明——上游上了纯文本
                模型时客户端不会误传图；目录没带该字段维持原版实测结论
                「全表支持」，不凭空把现有模型变纯文本。"""
                if not getattr(app.state, "gw_vision", True):
                    return {}
                mid = str(m.get("id") or "")
                if mid.startswith(("cline:", "qoder:", "qodercn:")):
                    return {}
                if m.get("supports_images") is False:
                    return {}
                return {"input": ["text", "image"]}

            def _cap_fields(m: dict) -> dict:
                """能力字段白名单透传：目录明说了才带，未知不编造。"""
                out: dict = {}
                eff = m.get("supported_efforts")
                if (isinstance(eff, list) and eff
                        and all(isinstance(x, str) for x in eff)):
                    out["supported_efforts"] = eff
                si = m.get("supports_images")
                if isinstance(si, bool):
                    out["supports_images"] = si
                return out

            try:
                pool_rows = [{"id": m["id"], "object": "model", "owned_by": "wbspy",
                              **m.get("wbspy", {}),
                              "name": _with_rate(m),
                              "region": m.get("region"),
                              **_cm_field(m), **_vision_field(m), **_cap_fields(m)}
                             for m in pool.models()]
            except Exception as exc:
                # 目录拉取失败不该 500 卡死客户端启动：用旧缓存顶上，没有则空目录
                _gw_log(f"模型目录刷新失败（沿用缓存）：{type(exc).__name__}: {exc}")
                pool_rows = None
            if pool_rows is not None:
                # 排序 key 只认数值：万一上游把倍率给成字符串，也不能 500 全池
                def _cm(r: dict):
                    v = r.get("credit_multiplier")
                    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

                pool_rows.sort(key=lambda r: (_cm(r) is None, _cm(r) or 0))
                rows = pool_rows
                # 聚合渠道只暴露「当前真的可调用」的：未配置 key 的厂商不进目录；
                # 可在网页设置里整体关掉（目录只留账号池模型）
                if app.state.gw_aggregate:
                    try:
                        rows += [{"id": m["id"], "object": "model", "owned_by": m["owned_by"],
                                  **m["wbspy"]}
                                 for m in aggregate.models() if m["wbspy"].get("configured")]
                    except Exception as exc:
                        _gw_log(f"聚合渠道目录刷新失败（忽略）：{type(exc).__name__}: {exc}")
                app.state.model_cache = rows
                app.state.model_cached_at = now
        # ACP 智能体驱动伪模型（DSH subagent 入口）：有无可用账号决定显隐
        if any(((getattr(d, "raw", {}) or {}).get("auth") or {}).get("consoleToken")
               for d in pool.documents.values()):
            app.state.model_cache.append({
                "id": "agent", "object": "model", "created": int(now),
                "owned_by": "wbspy-acp",
                "name": "WorkBuddy 智能体（ACP subagent）",
                "input": ["text"]})
        return {"object": "list", "data": app.state.model_cache}

    def _aggregate_chat(raw: dict) -> Any:
        """``<provider>/<model>`` 路由：透传到厂商上游（含协议转换与 failover）。"""
        route_model = raw["model"]
        row = aggregate.resolve(route_model)
        raw, trimmed = trim_context(raw)
        if trimmed:
            raw = {**raw, "messages": [
                {"role": "system", "content": f"[系统提示：较早的 {trimmed} 条上下文已按窗口预算截断]"},
                *raw["messages"]]}

        # anthropic-messages 厂商：协议转换后直连（无跨厂商 failover）
        if row["format"] == "anthropic-messages":
            return _anthropic_chat(row, raw, route_model)

        try:
            used_row, resp = aggregate.forward_with_failover(route_model, raw)
        except aggregate.AggregateError as exc:
            LEDGER.record(model=route_model, provider=row["provider_id"], error=exc.code)
            if _errors_as_reply_enabled():
                from .edge_sync import _friendly_upstream_reason
                return _error_reply(route_model,
                                    f"抱歉，这条消息没能送达——"
                                    f"{_friendly_upstream_reason(exc)}。"
                                    "请稍等片刻再发一次；如果连续失败，"
                                    "可以到 wbspy 面板的账号页看看账号状态。",
                                    exc.code, bool(raw.get("stream")))
            return _agg_error(exc)
        failover = used_row["provider_id"] != row["provider_id"]
        if raw.get("stream"):
            def sse() -> Iterator[bytes]:
                pt = estimate_tokens(raw.get("messages", []))
                try:
                    for chunk in resp.iter_content(chunk_size=None):
                        if chunk:
                            yield chunk
                finally:
                    resp.close()
                    LEDGER.record(model=route_model, provider=used_row["provider_id"],
                                  prompt_tokens=pt, failover=failover)
            return StreamingResponse(sse(), media_type="text/event-stream",
                                     headers={"X-Wbspy-Provider": used_row["provider_id"]})
        try:
            ctype = resp.headers.get("content-type", "")
            if "text/event-stream" in ctype:
                # 上游强制流式（对齐 WorkBuddy-Switch：payload 恒 stream:true），
                # 非流式请求在此聚合为完整 chat.completion 对象。
                body = _sse_aggregate(resp, route_model)
            else:
                body = resp.json()
        finally:
            resp.close()
        LEDGER.record(model=route_model, provider=used_row["provider_id"],
                      prompt_tokens=estimate_tokens(raw.get("messages", [])),
                      completion_tokens=len(str(body.get("choices", [{}])[0]
                                               .get("message", {}).get("content") or "")) // 3,
                      failover=failover)
        return JSONResponse(body)

    def _anthropic_chat(row: dict, raw: dict, route_model: str) -> Any:
        import requests as _rq
        body = convert.to_anthropic_request(raw)
        entry = aggregate.load_keys().get(row["provider_id"], {})
        api_key = entry.get("api_key", "")
        if row["auth_kind"] == "apiKey" and not api_key:
            return _agg_error(aggregate.AggregateError(
                401, "key_required", f"厂商 {row['provider']} 尚未配置 API Key。"))
        base = row["base_url"].rstrip("/")
        url = base + ("/messages" if base.endswith("/v1") else "/v1/messages")
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
        try:
            resp = _rq.post(url, headers=headers, json=body, timeout=(15, 600), stream=True)
        except _rq.RequestException as exc:
            LEDGER.record(model=route_model, provider=row["provider_id"], error="transport")
            return _agg_error(aggregate.AggregateError(502, "upstream_transport_error", str(exc)))
        if not resp.ok:
            detail = resp.text[:400]; status = resp.status_code; resp.close()
            LEDGER.record(model=route_model, provider=row["provider_id"], error="upstream")
            return _agg_error(aggregate.AggregateError(
                502 if status >= 500 else status, "upstream_error",
                f"厂商 {row['provider']} 返回 HTTP {status}：{detail}"))
        if body.get("stream"):
            def sse() -> Iterator[bytes]:
                try:
                    yield from convert.anthropic_sse_to_openai(
                        resp.iter_content(chunk_size=None), route_model)
                finally:
                    resp.close()
                    LEDGER.record(model=route_model, provider=row["provider_id"],
                                  prompt_tokens=estimate_tokens(raw.get("messages", [])))
            return StreamingResponse(sse(), media_type="text/event-stream")
        try:
            out = convert.from_anthropic_response(resp.json(), route_model)
        finally:
            resp.close()
        LEDGER.record(model=route_model, provider=row["provider_id"],
                      prompt_tokens=estimate_tokens(raw.get("messages", [])))
        return JSONResponse(out)

    def _agg_error(exc: aggregate.AggregateError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"message": exc.message, "type": exc.code, "code": exc.code}})

    def _errors_as_reply_enabled() -> bool:
        return bool((load_config().get("gateway") or {}).get("errors_as_reply", True))

    def _error_reply(model: str, text: str, code: str,
                     stream: bool) -> Any:
        """上游报错转 AI 回复（统一口径）：200 + assistant 消息（SSE 请求回 SSE）。"""
        _gw_log(f"上游错误已转 AI 回复发给客户端：{model} {code}")
        cid = f"chatcmpl-err-{int(time.time())}"
        if stream:
            import json as _json

            def sse():
                chunk = {"id": cid, "object": "chat.completion.chunk",
                         "model": model,
                         "choices": [{"index": 0, "delta":
                                      {"role": "assistant", "content": text},
                                      "finish_reason": None}]}
                yield f"data: {_json.dumps(chunk, ensure_ascii=False)}\n\n"
                yield ("data: {\"id\": \"%s\", \"object\": "
                       "\"chat.completion.chunk\", \"choices\": "
                       "[{\"index\": 0, \"delta\": {}, "
                       "\"finish_reason\": \"stop\"}]}\n\n" % cid)
                yield "data: [DONE]\n\n"
            return StreamingResponse(sse(), media_type="text/event-stream")
        return JSONResponse({
            "id": cid, "object": "chat.completion", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message":
                         {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "wbspy": {"upstream_error": code},
        })

    async def _agent_chat(raw: dict, model: str, request: Request) -> Any:
        """ACP 智能体驱动路由：把官方智能体包成 OpenAI 兼容响应（非流式）。

        model="agent" 自动建新会话；model="agent:<会话id>" 复用指定会话；
        头 X-Agent-Conversation 优先级最高。任务 = messages 最后一条 user
        内容；可选头 X-Agent-Timeout 覆盖等待上限（秒，默认 240）。
        可选 body agent.model 或头 X-Agent-Model 指定云端模型（未实测字段）。
        """
        from .acp_agent import AcpAgent, AcpError, pick_agent_doc
        msgs = raw.get("messages") or []
        prompt = ""
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                prompt = str(m.get("content") or "")
                break
        if not prompt:
            return JSONResponse({"error": {"message": "agent 路由需要至少一条 "
                                           "user 消息作为任务。", "type": "invalid_request"}},
                                status_code=400)
        doc = pick_agent_doc(list(pool.documents.values()))
        if doc is None:
            return JSONResponse({"error": {"message":
                "账号池没有云端授权账号（consoleToken），先在面板做短信授权。",
                "type": "agent_no_account"}}, status_code=428)
        conv = (request.headers.get("x-agent-conversation")
                or (model.split(":", 1)[1] if ":" in model else "")) or None
        try:
            max_wait = float(request.headers.get("x-agent-timeout") or 240)
        except ValueError:
            max_wait = 240.0
        model_choice = (raw.get("agent") or {}).get("model") \
            or request.headers.get("x-agent-model") or None
        _gw_log(f"[agent] DSH 派任务：{prompt[:60]}…（会话 {conv or '新'}，"
                f"账号 {doc.uid[:8]}…"
                + (f"，模型 {model_choice}" if model_choice else "") + "）")
        agent = AcpAgent(doc)
        try:
            result = await run_in_threadpool(
                functools.partial(agent.run, prompt, conv, max_wait,
                                  model=model_choice))
        except AcpError as exc:
            LEDGER.record(model=model, error="agent_drive", account=doc.uid[:12])
            return JSONResponse({"error": {"message": f"ACP 驱动失败：{exc}",
                                           "type": "agent_drive"}},
                                status_code=exc.status
                                if 400 <= exc.status < 600 else 502)
        LEDGER.record(model=model, account=doc.uid[:12],
                      prompt_tokens=estimate_tokens(msgs),
                      completion_tokens=len(result["reply"]) // 3)
        _gw_log(f"[agent] 任务完成（{len(result['tools'])} 次工具调用，"
                f"回复 {len(result['reply'])} 字）")
        # 发消息成功 → 该会话历史已变，清掉缓存（下次拉历史是新的）。
        # 同时支持驱动层统一入口 target.invalidate_history(conv_id)。
        new_cid = result.get("conversation_id") or ""
        for c in {new_cid, conv or ""}:
            if c:
                _hist_cache_invalidate(c)
        if new_cid:
            try:
                agent.invalidate_history(new_cid)
            except Exception:                            # noqa: BLE001
                pass
                # 钩子已清过，这里只是兜底（重复清是幂等的）
        body = {
            "id": f"chatcmpl-agent-{result['session_id'][:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": result["reply"]}}],
            "usage": {"prompt_tokens": estimate_tokens(msgs),
                      "completion_tokens": len(result["reply"]) // 3,
                      "total_tokens": estimate_tokens(msgs)
                      + len(result["reply"]) // 3},
            # wbspy 扩展：DSH 可读这些字段拿到会话/过程信息
            "agent": {"conversation_id": result["conversation_id"],
                      "session_id": result["session_id"],
                      "tools": result["tools"][:50],
                      "thought": result["thought"][:2000]},
        }
        return JSONResponse(body, headers={
            "X-Agent-Conversation": result["conversation_id"],
            "X-Wbspy-Account": doc.uid[:12]})

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, authorization: str = Header("")) -> Any:
        try:
            raw: dict[str, Any] = await request.json()
        except ValueError:
            raise HTTPException(400, "请求须为 JSON 对象。")
        if not isinstance(raw.get("model"), str) or not raw.get("model"):
            raise HTTPException(400, "model 不能为空。")
        model = raw["model"]

        # 会话键：客户端可显式传 x-wbspy-session；缺省用「system+首条消息」
        # 指纹——同一段对话续发时前缀稳定，粘住同一账号保护上游 prompt 缓存
        session = request.headers.get("x-wbspy-session") or None
        if not session:
            msgs = raw.get("messages")
            if isinstance(msgs, list) and msgs:
                import hashlib
                seed = json.dumps(msgs[:2], ensure_ascii=False, default=str)[:2000]
                session = "auto:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]

        # ── 路由零：ACP 智能体驱动（model=agent / agent:<会话id>）──────────
        # DSH subagent 用法：OpenAI 格式 chat/completions，model="agent"；
        # 头 X-Agent-Conversation 可复用会话；取最后一条 user 消息当任务。
        if model == "agent" or model.startswith("agent:"):
            return await _agent_chat(raw, model, request)

        # ── 路由一：聚合渠道 <provider>/<model> ─────────────────────────────
        if "/" in model and not model.startswith(("workbuddy:", "cn:", "global:")):
            try:
                return _aggregate_chat(raw)
            except aggregate.AggregateError as exc:
                # 客户端自带 provider/model 命名（如 cline-deepseek/deepseek-v4.1-flash）
                # 而该厂商未配置/未收录时，resolve 会抛 AggregateError——此前直接
                # 穿透成「网关内部错误 500」（实测日志：AggregateError: 未找到模型）。
                # 现在：若最后一段恰是账号池里的模型 → 按池泳道兜底执行（无感继续）；
                # 否则按聚合错误的明码状态返回（404），绝不 500。
                LEDGER.record(model=model, error=exc.code)
                tail = model.rsplit("/", 1)[-1]
                head = model.split("/", 1)[0]
                fb_lane = head if head in ("cline", "qoder", "qodercn", "zcode") \
                    else "workbuddy"
                try:
                    doc2, resp2 = pool.chat_failover({**raw, "model": tail},
                                                     session=session, lane=fb_lane)
                except UpstreamError as pool_exc:
                    _gw_log(f"聚合目录未收录 {model}（{exc.code}），账号池 "
                            f"{fb_lane}:{tail} 也不可用：{pool_exc.code}")
                    return _agg_error(exc)
                _gw_log(f"聚合目录未收录 {model} → 按账号池 {fb_lane}:{tail} 兜底执行")
                hdrs2 = {"X-Wbspy-Account": doc2.uid[:12],
                         "X-Wbspy-Fallback": f"{model} -> {fb_lane}:{tail}"}
                if raw.get("stream"):
                    def sse2() -> Iterator[bytes]:
                        try:
                            yield from _sse_stream(resp2, model)
                        finally:
                            resp2.close()
                            LEDGER.record(model=tail, provider=fb_lane,
                                          account=doc2.uid[:12],
                                          prompt_tokens=estimate_tokens(
                                              raw.get("messages", [])))
                    return StreamingResponse(sse2(), media_type="text/event-stream",
                                             headers=hdrs2)
                body2 = _sse_aggregate(resp2, tail)
                body2["model"] = model
                resp2.close()
                LEDGER.record(model=tail, provider=fb_lane, account=doc2.uid[:12],
                              prompt_tokens=estimate_tokens(raw.get("messages", [])),
                              completion_tokens=len(str(body2.get("choices", [{}])[0]
                                                        .get("message", {}).get("content")
                                                        or "")) // 3)
                return JSONResponse(body2, headers=hdrs2)

        # ── 路由二：登录账号池（WorkBuddy 系 / Cline / Qoder，按前缀选泳道）──
        # 泳道内多账号轮换容错；纯模型名等价 workbuddy:<model>
        lane = "workbuddy"
        head, sep, rest = model.partition(":")
        if sep and head in ("cline", "qoder", "qodercn", "zcode"):
            lane = head
            raw = {**raw, "model": rest}
        elif sep and head in ("workbuddy", "cn", "global"):
            raw = {**raw, "model": rest}
        # 视觉透传关闭 → 剥图（占位文字替代，上游零图片流量）
        if not getattr(app.state, "gw_vision", True):
            raw, _dropped = strip_images(raw)

        # 能力闸（池泳道）：目录明说做不了就明 400，不扔给上游收谜语错误
        if lane == "workbuddy":
            try:
                capability_guard(app.state.model_cache,
                                 "workbuddy:" + str(raw["model"]), raw)
            except UpstreamError as exc:
                _gw_log(f"能力闸拒绝：{model} → {exc.code}：{exc.message[:120]}")
                return _error(exc)

        raw, _trimmed = trim_context(raw)

        try:
            inject_cb = None
            mem_hit: list = []

            def mem_hdr() -> str:          # 注入摘要：主号版本 + 注入账号数
                if not mem_hit:
                    return "off"
                v = mem_hit[0][1].get("version")
                return ("v%s" % (v if v is not None else "?")) \
                    + "·%dacc" % len(mem_hit)

            if lane == "workbuddy" and getattr(app.state, "gw_memory", True):
                from . import memory as _memory

                def inject_cb(d, payload):     # noqa: E306 — 选号后合并注入全池记忆
                    # 其余 WorkBuddy 账号的记忆也一并注入（选中号排最前）：
                    # 调出哪个号都能用上别的号记住的事
                    peers = [x for x in pool.documents.values()
                             if getattr(x, "channel_id", None)
                             not in ("cline", "qoder", "qodercn", "zcode")]
                    entries = _memory.collect_entries(d, peers=peers)
                    if not entries:
                        return payload
                    msgs = payload.get("messages")
                    if not isinstance(msgs, list):
                        return payload
                    mem_hit.extend(entries)
                    return {**payload,
                            "messages": _memory.inject_messages(msgs, entries)}

            def _finish_chat(doc, resp, actual_model: str,
                             extra_hdr: dict | None = None,
                             client_model: str | None = None):
                """成功响应包装（原路径与容灾降级路径共用）。

                client_model：客户端请求的模型名——流块/响应体的 model 字段一律
                改写成它（防客户端因 model 变化中断会话，见 _sse_stream）；
                None 时等于 actual_model。账本与日志仍记 actual_model（真实执行的）。
                """
                show_model = client_model or actual_model
                hdr_note = (f"（记忆 {mem_hdr()} 已注入）" if mem_hit else "")
                _gw_log(f"对话：{actual_model}"
                        + (f"（客户端视图 {show_model}）" if show_model != actual_model else "")
                        + f" ← 「{doc.label()}」{hdr_note}")

                hdrs = {"X-Wbspy-Account": doc.uid[:12],
                        "X-Wbspy-Memory": mem_hdr()}
                if extra_hdr:
                    hdrs.update(extra_hdr)
                if raw.get("stream"):
                    def sse() -> Iterator[bytes]:
                        try:
                            yield from _sse_stream(resp, show_model)
                        finally:
                            resp.close()
                            LEDGER.record(model=actual_model, provider=lane,
                                          account=doc.uid[:12],
                                          prompt_tokens=estimate_tokens(raw.get("messages", [])))
                    return StreamingResponse(sse(), media_type="text/event-stream",
                                             headers=hdrs)
                body = _sse_aggregate(resp, actual_model)
                body["model"] = show_model
                resp.close()
                LEDGER.record(model=actual_model, provider=lane, account=doc.uid[:12],
                              prompt_tokens=estimate_tokens(raw.get("messages", [])),
                              completion_tokens=len(str(body.get("choices", [{}])[0]
                                                       .get("message", {}).get("content") or "")) // 3)
                return JSONResponse(body, headers=hdrs)

            def _try_fallback() -> Any | None:
                """模型级容灾（v0.2.55）：调用的模型整体挂掉时按「容灾组」自动降级。

                配置 gateway.fallback_groups = [{name, keyword}]——用户按关键词
                （如 deepseek）圈出一组互为备胎的模型。请求模型失败（封控/额度尽/
                全冷却/泳道无账号）时：
                  1. 同泳道组内备胎（名字相似度降序）；
                  2. 跨泳道备胎（cline/qoder/zcode 挂了用 workbuddy 顶，反之不然）；
                  3. 聚合渠道兜底（已配置 API Key 的厂商中按关键词找）。
                最多试 3 个备胎；响应头 X-Wbspy-Fallback 如实标注
                「请求模型 → 实际模型」，body 的 model 为上游实际执行的模型。
                """
                import difflib
                groups = _fb_groups()
                if not groups:
                    return None
                m = str(model).casefold()
                grp = next((g for g in groups
                            if isinstance(g, dict)
                            and str(g.get("keyword") or "").strip()
                            and str(g["keyword"]).strip().casefold() in m), None)
                if grp is None:
                    return None
                kw = str(grp["keyword"]).strip().casefold()
                LANES = ("cline", "qoder", "qodercn", "zcode")
                cands: list[tuple[int, float, str]] = []
                for r in app.state.model_cache or []:
                    rid = str(r.get("id") or "")
                    if not rid or rid == model or kw not in rid.casefold():
                        continue
                    pref = rid.split(":", 1)[0] if ":" in rid else ""
                    pref = pref if pref in LANES + ("workbuddy",) else "workbuddy"
                    # 同泳道优先 → 名字相似度降序
                    sim = difflib.SequenceMatcher(None, m, rid.casefold()).ratio()
                    cands.append((0 if pref == lane else 1, -sim, rid))
                cands.sort()
                tried = 0
                for _p, _s, rid in cands:
                    if tried >= 3:
                        break
                    head, _, mname = rid.partition(":")
                    fb_lane = head if head in LANES else "workbuddy"
                    try:
                        fdoc, fresp = pool.chat_failover(
                            {**raw, "model": mname}, session=session,
                            lane=fb_lane, inject=inject_cb)
                    except UpstreamError:
                        tried += 1
                        continue
                    _gw_log(f"容灾降级：{model} 不可用 → 自动改用 {rid}"
                            f"（容灾组「{grp.get('name') or kw}」）")
                    return _finish_chat(fdoc, fresp, mname,
                                        {"X-Wbspy-Fallback": f"{model} -> {rid}"},
                                        client_model=model)
                # 第三层：聚合渠道兜底（仅已配置 API Key 的厂商）
                try:
                    agg_rows = aggregate.models()
                except Exception as exc:
                    _gw_log(f"容灾第三层聚合目录读取失败（跳过）："
                            f"{type(exc).__name__}: {exc}")
                    agg_rows = []
                for mrow in agg_rows:
                    rid_a = str(mrow.get("id") or "")
                    if kw not in rid_a.casefold():
                        continue
                    if not ((mrow.get("wbspy") or {}).get("configured")):
                        continue
                    try:
                        agg_resp = _aggregate_chat({**raw, "model": rid_a})
                    except Exception:
                        continue
                    if getattr(agg_resp, "status_code", 200) < 400:
                        _gw_log(f"容灾降级：{model} 不可用 → 聚合渠道 {rid_a}"
                                f"（容灾组「{grp.get('name') or kw}」）")
                        return agg_resp
                return None

            doc, resp = pool.chat_failover(raw, session=session, lane=lane,
                                           inject=inject_cb)
        except UpstreamError as exc:
            # 11128 注解（annotate_denial）的价值全在尾部：留存路径、建议、
            # 「换账号无效」真相——[:160] 曾把它们全砍掉，日志只见前半句
            # 像话说一半。[:800] 保完整注解，又防上游异常巨消息刷爆日志。
            _gw_log(f"对话失败：{model} → HTTP {exc.status} {exc.code}：{exc.message[:800]}")
            # 失败请求也要入账：封控/限流/失效不进统计的话，健康横幅
            # 就看不见「最近正在报错」，7 日错误率与实时可用率全失真
            LEDGER.record(model=model, provider=lane, error=exc.code)
            try:
                fb = _try_fallback()
            except Exception as fb_exc:
                # 容灾本身绝不能把请求变成 500：任何内部异常都按原错误返回
                _gw_log(f"容灾降级内部异常（按原错误返回）："
                        f"{type(fb_exc).__name__}: {fb_exc}")
                fb = None
            if fb is not None:
                return fb
            # 上游报错拦截转 AI 回复（用户口径：「不想看见一片红」）：容灾也
            # 失败时不再返回错误 JSON，而是 200 + 一条 assistant 消息说明原因
            # （config gateway.errors_as_reply，默认开；SSE 请求回 SSE 块）。
            # 服务端日志与统计照常留痕（上面 _gw_log / LEDGER 已落）。
            if _errors_as_reply_enabled():
                from .edge_sync import _friendly_upstream_reason
                return _error_reply(model,
                                    f"抱歉，这条消息没能送达——"
                                    f"{_friendly_upstream_reason(exc)}。"
                                    "请稍等片刻再发一次；如果连续失败，"
                                    "可以到 wbspy 面板的账号页看看账号状态。",
                                    exc.code, bool(raw.get("stream")))
            return _error(exc)
        return _finish_chat(doc, resp, model)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request, authorization: str = Header("")) -> Any:
        try:
            raw = await request.json()
        except ValueError:
            raise HTTPException(400, "请求须为 JSON 对象。")
        model = raw.get("model", "")
        if isinstance(model, str) and model.split(":", 1)[0] == "global" and ":" in model:
            raise HTTPException(400, "unsupported_region",
                                "向量模型目前仅国内版可用，不接受 global: 前缀。")
        if isinstance(model, str) and model.split(":", 1)[0] in ("workbuddy", "cn") \
                and ":" in model:
            raw = {**raw, "model": model.split(":", 1)[1]}   # 剥命名前缀再路由
        inputs = raw.get("input", [])
        inputs = [inputs] if isinstance(inputs, str) else list(inputs)
        doc = pool.pick(model)
        if doc is None:
            raise HTTPException(503, "账号池中没有可用账号。")
        try:
            return pool.client(doc).embeddings(model, [str(i) for i in inputs])
        except UpstreamError as exc:
            LEDGER.record(model=model, provider="workbuddy", error=exc.code)
            return _error(exc)

    @app.get("/v1/embedding-models")
    def embedding_models(authorization: str = Header("")) -> dict:
        return {"data": list(EMBEDDING_MODELS)}

    # -- 浏览器扩展中继：无缝调试端口，扩展用 WebSocket 主动连上门 ----------
    # 受管机器不需要开放 9222 / --remote-debugging-port 之类入站端口；网关
    # 只做转发（指令 -> 扩展，结果 <- 扩展），动作语义在扩展侧实现。
    # 鉴权沿用 app.state.gw_key：WS 用 ?key=，HTTP 沿用 auth_middleware。
    from .browser_relay import (
        BrowserRelay, RelayError, describe_actions as _describe_actions,
        resolve_timeout as _resolve_timeout,
    )

    app.state.browser_relay = BrowserRelay(log=lambda m: _gw_log(f"[browser] {m}"))

    def _relay() -> BrowserRelay:
        return app.state.browser_relay

    def _ws_key_ok(websocket: WebSocket) -> tuple:
        """WS 握手鉴权：?key= / X-Wbspy-Key / Authorization 任一即可。

        ``?key=`` 既可以是完整密钥，也可以带 ``Bearer `` 前缀（与 HTTP 头
        完全等价）。读 app.state.gw_key，所以「网关」页改密钥后对新连接立即
        生效（已建立的连接不受影响）。
        """
        key = str(app.state.gw_key or "")
        presented = (websocket.query_params.get("key")
                     or websocket.headers.get("x-wbspy-key")
                     or websocket.headers.get("authorization")
                     or "")
        return _key_ok(_presented_key(presented), key)

    @app.websocket("/v1/browser/ws")
    async def browser_ws(websocket: WebSocket) -> None:
        """浏览器扩展连接入口。

        握手：扩展连上后先发

            {"type":"hello","clientId":"...","info":{"ua":"..."}}

        网关回 ``{"type":"welcome","clientId":"..."}``，此后双向收发：网关
        下发 ``{id, action, params}``，扩展回 ``{id, ok, result|error}``。
        鉴权：``?key=<网关密钥>``（或 X-Wbspy-Key / Authorization 头）。
        """
        if not _ws_key_ok(websocket):
            # 握手前就拒：关闭码 4401，扩展侧据此提示「密钥不对」
            await websocket.close(code=4401, reason="invalid gateway key")
            _gw_log("[browser] ✗ 扩展 WS 鉴权失败（密钥与网关设置不一致）")
            return
        await websocket.accept()
        try:
            await _relay().serve(websocket)
        except WebSocketDisconnect:
            pass
        except Exception as exc:                          # noqa: BLE001
            _gw_log(f"[browser] 扩展连接异常：{type(exc).__name__}: {exc}")

    @app.get("/v1/browser/clients")
    def browser_clients(authorization: str = Header("")) -> dict:
        """列出当前在线的浏览器扩展。"""
        rows = _relay().clients()
        return {"ok": True, "connected": len(rows), "clients": rows}

    @app.get("/v1/browser/status")
    def browser_status(authorization: str = Header("")) -> dict:
        """简版状态：在线数 + 客户端列表 + 动作目录（网关自我描述）。"""
        rows = _relay().clients()
        return {"ok": True, "connected": len(rows), "clients": rows,
                "actions": _describe_actions()}

    @app.post("/v1/browser/exec")
    def browser_exec(body: dict, authorization: str = Header("")) -> dict:
        """下发指令给浏览器扩展。

        请求体 ``{clientId?, action, params?, timeout?}``。不指定 clientId 时
        广播给所有在线扩展、取最先成功的回包。成功返回扩展原始回包内容；
        中继层失败统一 ``{ok:false, error, code}``，HTTP 码 400/503/504/502。
        """
        if not isinstance(body, dict):
            raise HTTPException(400, "请求体须为 JSON 对象。")
        action = str(body.get("action") or "").strip()
        if not action:
            raise HTTPException(400, "缺少 action（截图用 'screenshot'、读页面用 "
                                     "'read_dom'，完整清单见 /v1/browser/status）。")
        params = body.get("params")
        if params is not None and not isinstance(params, dict):
            raise HTTPException(400, "params 须为 JSON 对象。")
        client_id = str(body.get("clientId") or "").strip()
        timeout = body.get("timeout")
        used = _resolve_timeout(action, timeout)
        t0 = time.time()
        try:
            res = _relay().execute(action, params or {}, client_id, timeout)
        except RelayError as exc:
            _gw_log(f"[browser] {action} → {client_id or '广播'} 失败："
                    f"{exc.code} {str(exc.message)[:120]}")
            return JSONResponse(status_code=exc.status,
                                content={"ok": False, "error": exc.message,
                                         "code": exc.code, "action": action,
                                         "clientId": client_id or None,
                                         "timeout": used})
        out = res if isinstance(res, dict) else {"ok": True, "result": res}
        _gw_log(f"[browser] {action} → {client_id or '广播'} 完成"
                f"（{int((time.time() - t0) * 1000)}ms）")
        return {"ok": bool(out.get("ok", True)), "result": out.get("result"),
                "error": out.get("error"), "id": out.get("id"),
                "action": action, "clientId": client_id or None,
                "ms": int((time.time() - t0) * 1000)}

    return app


def run_gateway(pool: AccountPool, host: str = "127.0.0.1", port: int = 8178,
                api_key: str = "") -> None:
    import uvicorn
    uvicorn.run(create_app(pool, api_key), host=host, port=port, log_level="warning")
