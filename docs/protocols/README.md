# WorkBuddy 协议逆向归档

本目录存放从**前端产物静态分析**得出的协议实现细节。与 `../acp-agent-drive.md`
（抓包 + 实测）互补：

- `acp-agent-drive.md` —— 黑盒实测得出的调用链与踩坑记录
- 本目录 —— 白盒逆向得出的**完整接口面**与**客户端实现细节**，含实测未覆盖的分支

> 分析方法：拉取 `static.workbuddy.cn/web/agents/<hash>/assets/main-*.js`（主包 18MB，
> 未压缩），直接检索 `Acp-Connection-Id`、`text/event-stream`、`session/update` 等
> 关键符号。所有结论附源码片段，可自行复核。

## 文档索引

| 文档 | 内容 |
|---|---|
| [acp-client.md](acp-client.md) | ACP 传输层实现：SSE 生命周期、连接 ID 协商、重连、错误码 |
| [console-api.md](console-api.md) | `/console/as/*` 接口全表：会话、连接器、插件、云盘、配额 |
| [findings.md](findings.md) | 与现有实现的差异清单 + 修正建议 |

## 最重要的三条结论

1. **网页版就是标准 ACP 客户端**，用的与 `wbspy/acp_agent.py` 同一套协议
   （`@agentclientprotocol/sdk`），发消息不走 REST。
2. **`Acp-Connection-Id` 由服务端在 SSE 响应头回传**，并非纯客户端生成——现有实现
   用自己生成的 UUID 能跑通，但拿到服务端值才是规范用法。
3. **新增三个未实现的能力**：`DELETE {link}` 主动关闭连接、
   `acp-session-token` 响应头续票、`loadSession` 恢复历史。
