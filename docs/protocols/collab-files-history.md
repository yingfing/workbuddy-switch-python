# 历史 / 文件 / 协作 / 模型控制（白盒逆向）

本文件记录网关此前**未实现**的四块能力，全部经真实账号实测确认。

---

## 一、历史消息

### 入口

没有独立的历史接口。历史走 ACP 的 `session/load`，在 SSE 上把旧消息重放回来。

```
POST {link}  {"jsonrpc":"2.0","id":N,"method":"session/load",
              "params":{"sessionId":"<cid>","cwd":"/workspace","mcpServers":[]}}
```

`initialize` 的回执里 `agentCapabilities.loadSession` 为 `true` 表示支持。

### 实测事件构成（会话「制作 motion-showreel 视频」）

| 类型 | 条数 | 含义 |
| --- | --- | --- |
| `user_message_chunk` | 3 | 用户发言 |
| `agent_message_chunk` | 17 | agent 回复 |
| `agent_thought_chunk` | 33 | 思考过程 |
| `tool_call` / `tool_call_update` | 52 / 69 | 工具调用 |
| `_codebuddy.ai/artifact` | 911 | 产物文件 |
| `session_info_update` | 2 | 标题、状态快照 |
| `_codebuddy.ai/loadHeartbeat` | 1 | 加载心跳 |

### 拼装要点

1. **按 `_meta["codebuddy.ai/messageId"]` 分组**聚合 chunk，同属一轮的多个 chunk 拼成一条消息。
2. `conversationRequestId` 标识同一"问-答"轮次，可用于把 user / agent 配对。
3. **用户文本带前缀**：`<user_message uid="..."/>` 要剥掉。
4. `session_info_update.isSnapshot` 为 `true` 的是快照而非增量。
5. 加载期间服务端持续下发 `loadHeartbeat`，可作为"还在加载"的判据。

---

## 二、文件与产物

### 2.1 沙箱端点

`GET /console/as/conversations/{cid}/session` 返回：

| 字段 | 示例 |
| --- | --- |
| `e2bEndpoint` | `https://www.codebuddy.cn/v2/agentos/links/runtimes/{cid}` |
| `e2bDataEndpoint` | `https://49983-{cid}.workbuddy.agentos-worker.net` |
| `sandboxId` | `{cid}` |
| `token` | 沙箱专用 JWT |

数据端点缺失时可由 `e2bEndpoint` 推导：`.replace("/v2","/console")`，再补 `https://49983-{sandboxId}.{clusterDomainSuffix}`。

### 2.2 列目录（gRPC-Web / Connect）

```
POST {e2bDataEndpoint}/filesystem.Filesystem/ListDir
Headers: Connect-Protocol-Version: 1, X-Access-Token: <token>
Body: {"path":"/workspace","depth":2}
→ {"entries":[{"name","type","path","size","mode","permissions","owner"...}]}
```

`type` 取值：`FILE_TYPE_FILE` / `FILE_TYPE_DIRECTORY`。

### 2.3 读文件

```
GET {e2bDataEndpoint}/files?path=<urlencoded 绝对路径>
Headers: X-Access-Token: <token>
```

- 文本文档返回 `text/markdown; charset=utf-8` 等正确 MIME
- 目录会返回 **400** `path '...' is a directory`
- 实测读到 6250 字节中文 Markdown，内容完整

`agent:///workspace/x` 形式的 uri 去掉 `agent://` 前缀即得绝对路径。

### 2.4 写文件

multipart form-data POST 到同一个 `/files?path=...`，字段名 `file`。

### 2.5 重命名

```
POST {e2bDataEndpoint}/filesystem.Filesystem/Move
Body: {"source":"/workspace/a","destination":"/workspace/b"}
```

### 2.6 产物清单（另一接口）

```
GET {endpoint}/api/session/artifacts?sessionId=<sid>
Headers: Authorization: Bearer <token>
```

注意此接口用 `Authorization` 而非 `X-Access-Token`，且需沙箱 token；用 consoleToken 会 401。

### 2.7 ACP 层的 artifact 事件

`session/load` 或 `session/prompt` 期间会持续推：

```json
{"method":"_codebuddy.ai/artifact","params":{
  "sessionId":"...","event":"created|updated",
  "artifact":{"type":"media","uri":"agent:///workspace/...","name":"...","title":"..."}}}
```

911 条即此。**不需要下载全部内容，先收清单即可**，按需再拉。

---

## 三、协作（成员 / 邀请 / 加入）

全前缀 `https://www.workbuddy.cn/console/as`。

| 方法 | 路径 | 说明 | 实测 |
| --- | --- | --- | --- |
| GET | `/projects/{pid}/members` | 成员列表 | ✅ 200 |
| GET | `/projects/{pid}` | 项目详情（含 `memberCapacity`） | ✅ 200 |
| GET | `/projects/{pid}/join-entry` | 加入方式与容量 | ✅ 200 |
| POST | `/projects/{pid}/join-requests` | 申请加入 | 未测 |
| POST | `/projects/{pid}/direct-join` | 直接加入（`joinMode=direct_join` 时） | 未测 |
| POST | `/projects/{pid}/join-requests/{rid}/approve` | 批准 | 未测 |
| POST | `/projects/{pid}/join-requests/{rid}/reject` | 拒绝 | 未测 |
| GET | `/projects/{pid}/join-requests/my` | 我的申请 | 未测 |

### 实测数据（项目「q」）

```json
// /members
{"items":[
  {"nickname":"workbuddy专用","role":"admin","roleId":"project.owner","userId":"16524fce-..."},
  {"nickname":"莲","role":"member","roleId":"project.member","userId":"f04e5c4a-..."},
  {"nickname":"大乾","role":"member","roleId":"project.member","userId":"5c87ba06-..."}]}

// /join-entry
{"memberCount":3,"canApply":true,"joinMode":"direct_join",
 "memberLimit":5,"capacityFull":false,
 "approvers":[{"uid":"16524fce-...","name":"workbuddy专用"}],"myPendingRequestId":null}

// /projects/{pid} 里的容量
{"memberCapacity":{"ownerPlan":"personal","max":5,"used":3,"freeTrial":true,
                   "personalTier":"experience"}}
```

`joinMode: direct_join` 表示**无审核直接入组**；若为 `approval` 才需要 approver。

### 任务级协作

同上，路径换成 `/console/as/tasks/{tid}/...`，语义一致。

### ACP 层的在线事件

```
{"method":"_codebuddy.ai/teams",
 "params":{"role":"editor","type":"user_joined","userId":"..."}}
```

成员进入会话时会实时推送。网关目前在 prompt 阶段丢弃了这类事件。

---

## 四、模型控制

### 入口

```
POST {link} {"jsonrpc":"2.0","method":"session/set_model",
             "params":{"sessionId":"<cid>","modelId":"<modelId>"}}
→ HTTP 202（已接受）
```

同族：

| 方法 | 参数 | 用途 |
| --- | --- | --- |
| `session/set_model` | `sessionId`, `modelId` | 换模型 |
| `session/set_mode` | `sessionId`, `modeId` | 换模式 |
| `session/set_config_option` | `sessionId`, `configId`, `value` | 通用配置 |

**作用域是会话级**：谁持有该会话的 ACP 连接，谁就能改它的模型。

### 模型列表在哪

- `session/new` 的 **result 里带 `models`**（含 `currentModelId`），同时带 `modes`。
- `session/load` 不返回 models。
- `initialize` 不返回 models。
- `/console/as/models` → **403**；`/v3/config` → 需 IDE 版 UA，`check ua, get coding copilot version error`。

### 模型 id 形态

网页端 JS 中出现的 id：`hy3-preview-agent`（默认 craft）、`claude-opus-4.8`、`deepseek-v4-pro`、`gpt-5.3-codex` 等。

完整可选表由 boot 配置下发的 `productFeaturesConfig.ModelRateLimitCap.lines` 决定，条目形如：

```json
{"freeId":"...","paidId":"...","displayName":"..."}
```

`freeId`/`paidId` 才是真正可传给 `modelId` 的值。免费额度用尽时切 `paidId`。

---

## 五、尚未验证

- `POST /join-requests` 与 `direct-join` 的真实请求体（未敢在真项目上试）
- `session/set_model` 传真实 id 的效果（探测用的假 id 返回 202，说明**服务端不校验存在性**，需要真 id 才能看到效果）
- `/api/session/artifacts` 的正确鉴权组合
- 写文件（multipart）与 `Move` 的实际可用性
