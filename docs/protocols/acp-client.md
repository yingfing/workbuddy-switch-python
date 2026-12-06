# ACP 客户端传输层（白盒）

> 来源：`main-CwOcVy9X.js`。该文件是 WorkBuddy 网页版主包，内含完整的
> `@agentclientprotocol/sdk` 客户端实现。以下为逐段摘读结果。

## 一、传输模型

ACP 走 **SSE（服务端→客户端）+ HTTP POST（客户端→服务端）** 的双通道，
两者用 `Acp-Connection-Id` 绑定。

```
客户端                          服务端
  │                                │
  ├── GET {link} ──────────────────►│  建立 SSE（长连接）
  │   Accept: text/event-stream     │
  │◄──── 200 + Acp-Connection-Id ───┤  ★ 服务端回传 ID
  │                                │
  ├── POST {link} ─────────────────►│  JSON-RPC 请求
  │   Acp-Connection-Id: <ID>       │
  │◄──── 202/200（无 body 结果）────┤  结果从 SSE 推回
  │◄──── data: {...}（SSE 帧）──────┤
  │                                │
  ├── DELETE {link} ───────────────►│  主动关闭
  │   Acp-Connection-Id: <ID>       │
```

## 二、SSE 建连（GET）

### 2.1 请求头

```js
at.Accept = "text/event-stream";
if (lastEventId) at["Last-Event-ID"] = lastEventId;   // 断线重连用
if (connectionId) at["Acp-Connection-Id"] = connectionId;
```

其余头由 `Ue()` 统一拼装（`Authorization` 等），源码中被内联混淆，
从 `acp-agent-drive.md` 的实测结果补齐：

```
Authorization: Bearer <session JWT>
x-teams-mode: true
Origin: https://www.workbuddy.cn
Referer: https://www.workbuddy.cn/
User-Agent: Mozilla/5.0 ... Chrome/150...
```

### 2.2 超时

```js
const Ye = Qe > 0 ? Qe : 3e4;          // 默认 30 秒
const Ke = new AbortController;
const Be = setTimeout(() => Ke.abort(), Ye);
```

30 秒是**建连超时**，不是整体读超时；建连成功后由 `reader` 持续读取。

### 2.3 服务端回传 Connection-Id（关键）

```js
const Je = tt.headers.get("Acp-Connection-Id");
if (!Je) {
  throw new Error("Server did not return Acp-Connection-Id header");
}
// 后续所有 POST 都用这个服务端给的值
M = Je; L = Je;
```

**这推翻了「客户端自生成 UUID」的理解**：客户端确实可先自生成一个（重连时复用），
但**服务端在 SSE 响应头里回传权威值**，客户端必须切换到该值。缺少此头即视为建连失败。

### 2.4 会话票续期（另一个响应头）

```js
O = tt.headers.get("acp-session-token")?.trim() || O;
```

服务端可通过 `acp-session-token` 响应头下发**新的 session JWT**，客户端静默替换。
这让长任务跨 JWT 过期不再断——现有实现每次任务重取 JWT，未利用此机制。

## 三、JSON-RPC 请求（POST）

```js
await i(t, { method: "GET", headers: ... })      // SSE
await i(t, { method: "POST", headers: ... })     // RPC
```

POST 头：

```js
Content-Type: application/json
Accept: application/json, text/event-stream
Acp-Connection-Id: <服务端回传的值>
```

按响应的 `Content-Type` 分派读取方式：

- `text/event-stream` → 走 SSE reader
- `application/json` → 直接解析 body（错误路径常见）

## 四、主动关闭（DELETE）

```js
Oe["Acp-Connection-Id"] = xe;
const et = await i(t, { method: "DELETE", headers: Oe,
                        signal: AbortSignal.timeout(5e3) });
_.emit("acp_transport.delete", { deleteConnectionId: xe, status: et.status });
```

5 秒超时，失败只记日志不阻塞。**现有实现仅 `stream.close()`，服务端连接靠超时回收**，
在频繁派任务的场景会攒下僵尸连接——补一个 DELETE 更干净。

## 五、重连语义

```js
De && De !== Je && c?.(De);   // 服务端换了 ID → 通知旧 ID 作废
```

- 重连时带 `Last-Event-ID`，服务端从断点续推
- 服务端可能**换发新 Connection-Id**，旧 ID 需清理
- 事件 `acp_transport.sse_open` 带 `isReconnect` / `previousConnectionId` 便于排障

## 六、RPC 方法表（客户端视角）

```js
async initialize(t)  → sendRequest(GLOBAL, "initialize", t)
async authenticate(t)→ sendRequest(GLOBAL, "authenticate", t)
async newSession(t)  → sendRequest(NEW, "newSession", t)
async loadSession(t) → sendRequest(t.sessionId, "loadSession", t)   // ★ 未实现
async prompt(t)      → sendRequest(t.sessionId, "prompt", t)
```

注意方法名是 **`newSession`**（camelCase），而 `acp-agent-drive.md` 实测用的是
`session/new`（斜杠式）。两者都能被接受，说明服务端做了别名兼容；建议沿用实测值以免
上游收紧。

## 七、错误码

| code | 含义 | 出现场景 |
|---|---|---|
| `-32098` | POST retry failed | POST 重试耗尽 |

## 八、与 `wbspy/acp_agent.py` 的差异

| 项 | 现有实现 | 网页版 | 建议 |
|---|---|---|---|
| Connection-Id 来源 | 客户端自生成 UUID | **服务端 SSE 响应头回传** | 采集响应头，有则用之 |
| 关闭连接 | `stream.close()` | `DELETE {link}` | 补 DELETE，带 5s 超时 |
| session JWT 续期 | 每任务重取 | 响应头 `acp-session-token` 静默替换 | 采纳，省一次 REST |
| 历史恢复 | 不支持 | `loadSession` | 按需补 |
| 方法名 | `session/new` | `newSession` | 保持实测值，勿改 |
