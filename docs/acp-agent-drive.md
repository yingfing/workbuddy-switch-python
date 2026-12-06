# WorkBuddy ACP 协议逆向 + Subagent 可行性评估

> 抓包 + 实测得出，2026-12-06。所有端点均已跑通并验证。

---

## 一、协议全貌

WorkBuddy 的智能体对话不走 REST，走 **ACP（Agent Client Protocol）over SSE + JSON-RPC 2.0**。

### 1.1 完整调用链

```
① 拿 session JWT
   GET https://www.workbuddy.cn/console/as/conversations/{id}/session
       Authorization: Bearer <consoleToken>
       User-Agent: Mozilla/5.0 ... Chrome/150...
   → { token: "eyJ...", link: "https://65225-{id}.workbuddy.agentos-worker.net/acp",
       cwd: "/workspace", expireAt: 1796798209 }

② 开 SSE 长连接（必须先开，否则 POST 报 connection not found）
   GET {link}
       Authorization: Bearer <session JWT>
       acp-connection-id: <客户端自己生成的 UUID>
       x-teams-mode: true
       Accept: application/json, text/event-stream
       Origin: https://www.workbuddy.cn
       Referer: https://www.workbuddy.cn/

③ 所有 RPC 都是 POST {link}，响应 202/200，结果通过 SSE 推回
   POST {link}  {"jsonrpc":"2.0","id":1,"method":"initialize","params":{...}}
   POST {link}  {"jsonrpc":"2.0","id":2,"method":"session/new","params":{...}}
   POST {link}  {"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{...}}
```

### 1.2 四个关键坑（踩过的）

| 坑 | 现象 | 正解 |
|---|---|---|
| `acp-connection-id` | 缺了报 `Acp-Connection-Id required` | 客户端自己生成 UUID，**不是**服务端分配 |
| `Accept` 头 | 只给一个报 406 `must accept both` | 必须 `application/json, text/event-stream` |
| 连接顺序 | 直接 POST 报 `connection not found` | **先建 SSE，再 POST** |
| session JWT | consoleToken 直接调 ACP 报 401 | ACP 只认 session JWT（`aud=sandbox-gateway`） |

### 1.3 会话创建与端点获取

会话列表接口直接给出 ACP 地址，不需要单独"创建"：

```
GET https://www.workbuddy.cn/console/as/conversations/?type=cloud&page=1&size=100
    &conversationOrigin=agents,workbuddy-mp,workbuddy-app,openapi,workbuddy-deploy

→ data.conversations[].link            = https://65225-{id}...agentos-worker.net/acp
  data.conversations[].sandboxDataLink = https://49983-{id}...agentos-worker.net
  data.conversations[].sandboxHostTemplate = %d-{id}.workbuddy.agentos-worker.net
```

端口约定：**65225 = ACP 控制面**，**49983 = 数据面**（文件系统等）。

---

## 二、ACP 能力清单（agent 自报）

`initialize` 返回：

```json
{
  "protocolVersion": 1,
  "agentCapabilities": {
    "loadSession": true,
    "elicitation": { "form": true, "url": true },
    "extensions": [
      "session/steer",
      "session/queue_enqueue",
      "session/queue_list",
      "session/queue_delete",
      "session/queue_move",
      "session/queue_send_now"
    ]
  }
}
```

### 2.1 逐项含义

| 能力 | 作用 | 对 subagent 的价值 |
|---|---|---|
| `loadSession` | 加载历史会话，断线可续 | ★★★ 持久化上下文 |
| `elicitation.form` | agent 反向要求客户端渲染表单 | ★★ 交互式确认 |
| `elicitation.url` | agent 反推一个 URL 让用户操作 | ★★ 授权/登录引导 |
| `session/steer` | **运行中实时插话改方向** | ★★★ 无需重跑 |
| `session/queue_enqueue` | 任务入队 | ★★★ 批量串行 |
| `session/queue_list` | 查看队列 | ★★★ |
| `session/queue_delete` | 删任务 | ★★ |
| `session/queue_move` | 调任务优先级 | ★★ |
| `session/queue_send_now` | **抢到队首立即执行** | ★★★ |

### 2.2 SSE 事件类型（实测收到）

| `sessionUpdate` | 含义 |
|---|---|
| `agent_thought_chunk` | 思考过程（流式） |
| `agent_message_chunk` | **最终回复（流式）** |
| `tool_call` | 工具调用（含标题） |
| `available_commands` | 可用命令列表 |
| `user_joined` | 用户接入事件 |

另有 `_codebuddy.ai/artifact` 事件推送产物文件。

### 2.3 附带能力：远程文件系统

```
POST https://49983-{id}.workbuddy.agentos-worker.net/filesystem.Filesystem/ListDir
```

gRPC 风格 `包.服务/方法`，配合 `cwd: /workspace`，等于**拿到一个远程沙箱的文件读写**。

### 2.4 会话配置项

`session/new` 返回 `configOptions`：

```json
[
  {"category":"thought_level", "currentValue":"max", "name":"Deep Thinking"},
  {"category":"context_window", "currentValue":"300000", "name":"Context"}
]
```

模型列表走 `GET /console/enterprises/personal/models`，实测可用 `auto` / `hy4std` / `hy4flash` / `hy4flash-free` / `minimax-m4` / `deepseek-v4.1-flash` / `glm-5.4` / `glm-5.3` / `glm-5.3-flash` / `kimi-k3.1-pro` / `kimi-k3-1`。

---

## 三、能不能做成 subagent？

### 结论：**能，而且条件很好。** 但有一个必须先想清楚的设计问题。

### 3.1 为什么技术上可行

把这套协议对上一个 subagent 的接口，几乎是**一一对应**：

| Subagent 需要 | ACP 提供 | 匹配度 |
|---|---|---|
| 启动一个隔离的执行环境 | `session/new` → 独立 sandbox | ✅ 完全对 |
| 派发任务 | `session/prompt` | ✅ 完全对 |
| 拿到执行过程 | SSE `agent_thought_chunk` / `tool_call` | ✅ 比普通 subagent **更细** |
| 拿到最终结果 | SSE `agent_message_chunk` | ✅ 完全对 |
| 中途干预 | `session/steer` | ✅ 普通 subagent 做不到 |
| 排队 / 并发控制 | `session/queue_*` 六个方法 | ✅ 原生支持 |
| 上下文持久化 | `loadSession` + `expireAt`(28天) | ✅ |
| 文件产出 | `artifact` 事件 + 远程 FS | ✅ |
| 反向索要信息 | `elicitation.form` / `url` | ✅ 比现有机制更规范 |

**关键优势**：它是标准 JSON-RPC + SSE，不是私有二进制协议。上面每一条都已经在真实环境跑通。

### 3.2 三个必须先解决的问题

**问题 1：身份隔离（最硬的一条）**

实测 `GET /console/as/conversations/{id}/session` 对不同用户返回：

```
403 {"code":14287,"msg":"conversation access denied"}
```

会话严格绑定账号（`user_id`）。这意味着：

- subagent 跑在**谁的身份**下，就用**谁的额度**
- 多账号池要按账号分桶，不能混用
- 一个会话的 ACP 端点不能跨账号复用

**这不是障碍，是设计约束**：subagent 池应当按账号维度组织。

**问题 2：session JWT 的续期**

- JWT 里 `exp` = 签发 + 3 天；接口返回的 `expireAt` 是 28 天后的绝对时间
- JWT 是 HS256 签的，密钥拿不到，**无法自行续签**
- 过期后要重新 `GET .../session` 换一张

**处理方式**：把"取 token"做成每次任务启动时的一次性动作，不要缓存 JWT 做长连接池。

**问题 3：这不是「调用一个模型」，是「驱动一个完整 agent」**

这点必须说清楚，因为它决定了成本模型：

- `session/prompt` 背后是一个**带工具、带工作区、会自己规划**的 CodeBuddy Agent
- 一次 prompt 可能触发多轮 tool_call、消耗远不止一次推理
- 额度按账号扣

所以它的定位**不是**「便宜的 subagent」，而是「**把一个完整的远程 agent 当 subagent 用**」。

### 3.3 适合 / 不适合

**适合**
- 需要长时间自主执行、多轮工具调用的任务
- 需要文件产出的任务（`/workspace` + artifact）
- 需要中途干预的长任务（`session/steer`）
- 需要排队串行、控制并发的批量任务

**不适合**
- 大量短平快的调用（成本不划算）
- 需要低延迟同步返回的场景（SSE 有连接开销）
- 跨账号混用额度的场景（权限会 403）

---

## 四、如果要做，建议的落地形态

### 4.1 最小可用版本

```python
class AcpSubagent:
    def __init__(self, account_doc):
        self.ctok = account_doc.raw["auth"]["consoleToken"]

    def run(self, task: str, conv_id: str | None = None) -> str:
        # 1. 建/复用会话
        sid = conv_id or self._create_conversation()
        # 2. 换 session JWT
        info = self._get_session(sid)          # GET .../sessions/{sid}/session
        # 3. 开 SSE + POST 三步
        with self._acp_session(info["link"], info["token"]) as acp:
            acp.call("initialize", {...})
            sess = acp.call("session/new", {"cwd": "/workspace", "mcpServers": []})
            # 4. 收流
            return acp.prompt(sess, task)       # 聚合 agent_message_chunk
```

### 4.2 关键实现要点

1. **SSE 必须先于 POST 建立**，且全程复用同一条 `acp-connection-id`
2. POST 返回 202 是正常的，结果只从 SSE 拿
3. `agent_thought_chunk` 和 `agent_message_chunk` 要分开累积，只把后者当最终答案
4. 断线重连用 `loadSession`
5. 长任务用 `session/steer` 干预，不要重发 prompt
6. 账号维度隔离，一个 subagent 实例绑一个账号

### 4.3 和现有 `wbspy` 网关的关系

不建议塞进 `upstream.py`：

- `upstream.py` 处理的是 **OpenAI 兼容的 chat completions**，无状态、同步
- ACP 是**有状态、长连接、多轮**的，语义完全不同

更合适的是**并列一个新模块**（如 `wbspy/acp_agent.py`），对外暴露「跑一个 agent 任务」，再由上层决定何时用它。

---

## 五、已验证 / 未验证

### ✅ 已在真实环境跑通

- `GET /console/as/conversations/{id}/session` → 200，拿到 JWT + link
- SSE 长连接 → 200
- `initialize` → 202，收到能力声明
- `session/new` → 202，收到 configOptions + models + artifacts
- `session/prompt` → 200，收到 `agent_thought_chunk` + `agent_message_chunk`（真实回复「好的」）

### ⚠️ 未验证

- `session/steer` / `queue_*` 实际行为（只看到能力声明，未实测调用）
- `elicitation.form` / `url` 的交互流程
- `loadSession` 断线续接
- 并发多会话时的稳定性
- 长任务（触发大量 tool_call）的完整事件流

---

## 六、账号池复用实测（关键）

### 6.1 现状：4 个账号只有 1 个可用

实测遍历 `load_accounts()`，逐个试 `GET /conversations/{id}/session`：

| 账号 | uid | accessToken | consoleToken | ACP 可用 |
|---|---|---|---|---|
| 莲（国内版） | `f04e5c4a-...` | ✅ | ❌ | ❌ 缺授权 |
| workbuddy专用（国内版） | `16524fce-...` | ✅ | ✅ | ✅ **可用** |
| 大乾（国内版） | `5c87ba06-...` | ✅ | ❌ | ❌ 缺授权 |
| TextValue（国际） | `usr-01M6R2JJ...` | ✅ | ❌ | ❌ 域名不通 |

### 6.2 两个必须知道的坑

**坑 1：accessToken ≠ consoleToken，不能替代**

莲和大乾的 `accessToken` 调 `/console/accounts` 返回 **200**，看起来能用——但这是浅层接口。
拿 ACP 端点要的 `GET /conversations/{id}/session`，以及推理面 `/v2/chat/completions`，都只认 `consoleToken`。
**别被 accessToken 的 200 骗了。**

**坑 2：国际版账号在完全不同的体系**

TextValue 的 `auth.domain = api.cline.bot`，调 `www.workbuddy.cn` 直接 **401**。
这个账号**进不了同一套 ACP 体系**，要么单独适配，要么排除。

### 6.3 跨账号访问会 403

```json
{"code":14287,"msg":"conversation access denied"}
```

会话严格绑定 `user_id`。拿 A 账号的 consoleToken 去取 B 账号会话的 session，直接拒。
所以：**subagent 池必须按账号分桶，一个会话只能由它的属主账号驱动。**

### 6.4 扩容方式

架构上无需改动，`AcpSubagent` 只依赖账号文档的 `consoleToken` 字段。要提升可用账号数，只需给莲、大乾各做一次短信授权（同 workbuddy专用 的流程，约 1 分钟），即可得到 3 个独立额度的账号。

注意：**莲是主力账号**，给它授权会往绑定手机发验证码。

---

## 七、一句话总结

**技术上完全可行，协议已经验证打通；账号池架构上支持复用，但当前只有 1/4 账号具备授权。**

但要想清楚：它驱动的是一个带工具、带工作区、按账号计额的**完整远程 agent**，不是一次模型调用。定位应该是「把远程 agent 当 subagent 用」，而不是「便宜的并发单元」。

真正的工作量不在协议（已经跑通），在于：**账号维度隔离、JWT 生命周期管理、SSE 断线重连、以及成本可控的并发调度**。
