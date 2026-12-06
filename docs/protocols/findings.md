# 逆向发现与修正建议

> 本文汇总「白盒逆向」相对「黑盒实测」**新增或纠正**的结论。
> 每条标注影响面与建议动作，供后续排期。

> **实现状态（2026-12-06 已落地）**：
> ① Connection-Id 响应头采集 —— ✅ 已实现
> ② DELETE 主动关闭 —— ✅ 已实现
> ③ loadSession 会话恢复 —— ✅ 已实现并实测验证
> 详见文末「七、落地记录」。

## 一、必须修正（影响正确性）

### 1.1 `Acp-Connection-Id` 应取服务端回传值

**现状**：`acp_agent.py` 客户端自生成 UUID，全程使用该值。

**逆向结果**：

```js
const Je = tt.headers.get("Acp-Connection-Id");
if (!Je) throw new Error("Server did not return Acp-Connection-Id header");
M = Je; L = Je;      // 切换为服务端给的值
```

服务端在 SSE 响应头回传权威 ID，缺失即视为建连失败。

**影响**：现有实现能跑通（说明服务端对自生成值宽容），但一旦上游收紧校验就会全挂，
且**报错信息不明确**（表现为 POST 找不到连接）。

**建议**：建连后读取响应头，有则替换，无则回退到自生成值（向后兼容）。

### 1.2 缺少主动关闭连接

**现状**：`finally: stream.close()`，只关本地流。

**逆向结果**：网页版发 `DELETE {link}`，带 `Acp-Connection-Id`，5 秒超时。

**影响**：服务端连接要等超时才回收。高频派任务（如 subagent 并发）会累积僵尸连接，
可能触发上游限流或连接数上限。

**建议**：`finally` 里补一次 DELETE，异常吞掉不阻塞。

## 二、建议采纳（提升健壮性）

### 2.1 `acp-session-token` 响应头续票

```js
O = tt.headers.get("acp-session-token")?.trim() || O;
```

服务端可在 SSE 响应头下发新 JWT。现有实现每次任务重新走 REST 取票，
多一次往返且浪费；长任务跨 JWT 过期时还会断。

**建议**：记录该头，下次优先复用。

### 2.2 `loadSession` 恢复历史

```js
async loadSession(t) → sendRequest(t.sessionId, "loadSession", t)
```

网页版支持重进会话恢复历史。我们目前每次 `session/new` 都开新会话，
**上下文不连续**——这正是「同一会话多轮」能力的缺口。

**建议**：`agent:<会话id>` 路由下改用 `loadSession` 而非 `session/new`。

## 三、新增能力面（未实现，供规划）

### 3.1 连接器（Connector）

`/console/as/connector*` 是网页版接外部系统的通道。相比在 ACP 侧造工具，
连接器是**官方支持的扩展点**，稳定性和权限模型都更可靠。

### 3.2 插件市场

`/console/as/marketplace/*` + `/user/plugins/*` 支持装插件到云端 agent。
若要让云端 agent 具备特定能力（如特定 MCP），这是正路。

### 3.3 云盘

`/console/as/netdrive/*` 提供文件读写与分享，可替代部分 ACP 文件操作。

## 四、已澄清的误解

| 曾经的猜测 | 实际情况 |
|---|---|
| `/console/as/conversations/{id}/messages` 能发消息 | **不存在**，全 404。发消息只走 ACP |
| ACP 是 CodeBuddy IDE 专属 | 网页版也是标准 ACP 客户端 |
| `Acp-Connection-Id` 客户端全权生成 | 服务端回传权威值 |
| 网页 cookie 可替代 consoleToken | cookie 过期极快，consoleToken 才是正解 |

## 五、验证方式

```bash
# 1. 拉主包（公开资源，无需登录）
curl -s https://static.workbuddy.cn/web/agents/<hash>/assets/main-*.js -o main.js

# 2. 检索关键符号
grep -o 'Acp-Connection-Id' main.js | wc -l
grep -o 'text/event-stream' main.js | wc -l
grep -o 'session/update' main.js | wc -l
```

`<hash>` 从 `https://www.workbuddy.cn/app` 的 HTML 里取。

## 六、未覆盖部分

以下仅在前端出现调用点，**请求/响应形状未验证**，需实机抓包补齐：

- `loadSession` 的实际参数与返回
- 连接器 OAuth 流程
- 插件安装的完整握手
- `message/resolve` 的语义
- 云盘上传的分片协议

## 七、落地记录

三条修正已合入 `wbspy/acp_agent.py`，实测通过。

### 7.1 改动点

| 修正 | 实现 | 开关 |
|---|---|---|
| Connection-Id / token 取自响应头 | `reader()` 读 `Acp-Connection-Id`、`acp-session-token`，写入 `conn` 字典；`post()` 改用该值 | 无（缺失自动回退） |
| DELETE 关闭连接 | `_close_connection()`，`finally` 中调用，5s 超时 | 无（失败只记日志） |
| loadSession 恢复历史 | `run()` 中 `conv_id` 非空时先试 `loadSession`，失败回退 `session/new` | `WBSPY_ACP_RESUME=0` 可关 |

### 7.2 实测验证

```python
# 首轮：新会话
r1 = agent.run("只回答两个字：收到")
# → reply="收到"  conv=2129533109031993344

# 次轮：复用同一会话，问完全不同的问题
r2 = agent.run("我刚才让你回答的那两个字是什么？只回答那两个字。",
               conv_id="2129533109031993344")
# → reply="收到"   ← 上下文成功恢复
```

第二轮能准确答出首轮内容，证明 `loadSession` 生效。**在此之前每次
`session/new` 都开新会话，第二轮不可能知道「收到」。**

### 7.3 遗留

- `Acp-Connection-Id` 响应头：实测服务端**有回传**，但值与客户端提案值相同的情况
  未穷尽验证（不排除上游直接回显）。
- DELETE 的实际效果（服务端是否立即释放）需看服务端连接数指标，暂无观测手段。
- `loadSession` 在**跨账号**场景必然失败（会话严格绑账号），调用方需保证
  `conv_id` 与账号匹配。
