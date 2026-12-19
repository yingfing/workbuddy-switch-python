# 豆包云电脑（工作任务·云电脑模式）协议侦察

> 2026-12-13 立项。目标：让 wbspy 像驱动 WorkBuddy ACP 那样驱动豆包云电脑——
> 派任务、收结果、甚至直连沙箱 MCP 拿一个「云端带浏览器的 VM 打工仔」。

## 一、架构情报（来源：公开白盒拆解，2026-10 实测文）

豆包「工作任务/云电脑」= **OpenHands 服务化裁剪版（OH）塞进 veFaaS pod**，一任务一会话一独立 VM：

| 层 | 组件 | 端口 | 作用 |
|---|---|---|---|
| 入口 | nginx | 0.0.0.0:8080 / 127.0.0.1:8081 | 公网/内网入口，按路径转发 |
| MCP | python-server | :8091 | 读 mcp-hub.json，向豆包后端暴露沙箱工具 |
| 工具 | tmux/bash、chrome、codex/opencode | chrome :9222 | bash/浏览器/代码执行/文件 |
| 代理 | gost + lark_hijack_proxy | :8118/:18080 | 出口审计；飞书/豆包登录态注入 |
| GUI | Xvnc + websocat | :5900/:6080 | noVNC 可视桌面 |
| 控制 | vm_runtime_hook / mcp_vm_server | :10080/:10000 | 容器生命周期、能力网关 |

关键事实：

1. **沙箱内无 LLM**——OH 的 llm/config 模块被删空，推理全在豆包后端，key 不进沙箱
   （codex/opencode 的 key 只在启动脚本渲染时注入）
2. **豆包 ↔ 沙箱走 MCP**：豆包 → MCP → nginx :8080 → python-server :8091 → 工具后端
3. 一个 SESSION_ID 一个 VM；chrome cookie 按会话隔离（`Cookie_<SESSION_ID>`）
4. 出口流量强制过审计代理，NO_PROXY 白名单（pypi/npm/maven/go/飞书域）直连

## 二、攻击面（按性价比排序）

### A. 沙箱控制面直连（最高价值）

WorkBuddy 的翻版：拿到「会话 → 沙箱公网入口 + token」的映射，就能绕过豆包对话
直接调 MCP 工具（bash/chrome/文件），等于白嫖一个云端 VM。

- 待抓包确认：云电脑任务创建后，豆包后端访问沙箱的**公网域名形态**
  （推测 `*.<vefaas>.volces.com` 类）与鉴权头（推测短期 JWT/HMAC）
- 侦察入口：手机/网页发起一个云电脑任务 → 抓 `aweme/v1`、`samantha/`、
  `doubao.com/samantha` 域下 task 相关请求 → 找 sandbox endpoint 字段

### B. 任务中心 API（次优先，纯 web 可达）

豆包 Web 端「任务中心」：创建/列出/取结果/停止任务。已有 doubao QR 登录
（`login_flows/doubao.py`，sessionid cookie），凭它可直接探测：

```
GET  /samantha/task/list?         （任务列表，路径待抓包/枚举）
POST /samantha/task/create?       （派任务，body 里可能可选 local/cloud 载体）
GET  /samantha/task/<id>/message? （进度/结果流，可能 SSE）
```

- web 端 aid=497858 已验证可用（登录流程实测）；任务接口大概率同 aid + sessionid
- 探针：`tools/probe_doubao_cloudpc.py`（登录后枚举上述路径形态）

### C. noVNC 直连（可视化观察）

沙箱 :6080 有 noVNC。若入口可达+鉴权可过，直接看 AI 桌面操作，调试神器。

## 三、先决条件与抓包清单

1. **豆包账号 web 登录**：`wbspy login doubao` 扫码（协议已实测）→ sessionid 落库
2. **手机端抓包**（Reqable，参照 mobile-app-protocol.md 流程）：
   - 触发「工作任务 → 云电脑」跑一个真实任务
   - 要看：① 任务创建请求（cloud 载体参数名）② 任务列表/详情响应里的
     **沙箱 endpoint 字段** ③ 进度流通道（SSE/轮询）④ 直连沙箱的请求头
3. 无真机时的替代：web 端 devtools 抓任务中心流量（Tasks 面板）

## 四、验证里程碑

- [ ] M1：web sessionid 调通任务列表（B 面探针跑通）
- [ ] M2：派一个云电脑任务并拿到结果（B 面闭环）
- [ ] M3：拿到沙箱公网入口+鉴权（A 面），MCP 工具直调
- [ ] M4：网关落 `model: doubao-agent` 伪模型，对标 ACP 插件

## 五、与 WorkBuddy ACP 的对照

| | WorkBuddy ACP | 豆包云电脑 |
|---|---|---|
| 驱动协议 | ACP over SSE + JSON-RPC | MCP（over HTTP/SSE） |
| 会话凭据 | consoleToken → session JWT | sessionid（web）→ 沙箱 token 待抓 |
| 沙箱 | agentos-worker（/workspace） | veFaaS pod（OpenHands 裁剪） |
| 额度 | 账号积分 | 豆包账号额度（任务制） |
