# WorkBuddy 移动端（Android）逆向报告

> 侦察时间：2026-11-29 · 样本：官网直链 `workbuddy-latest.apk`（212MB，`download.codebuddy.cn/web/workbuddy/workbuddy-latest.apk`）
> 目的：确认「官方端对话是否服务端存储」——这决定账号池能否直接读官方端（含云电脑）的聊天。

## 1. App 架构

| 层 | 技术 | 位置 |
|---|---|---|
| 业务主体 | **Flutter（Dart AOT）** | `lib/arm64-v8a/libapp.so`（字符串明文可读） |
| 壳/推送/登录 | React Native + 原生 | `assets/index.android.bundle`、classes*.dex |
| 云电脑串流 | 腾讯云游戏 WebRTC | `cloudrender/cloudgame/cgmanager`、`webrtc.liveplay.myqcloud.com` |

核心结论先行：**对话记录是服务端存储的**（手机端日志原话 `[CloudChatNotifier] initFromStorage: remote-only ... messages reload from server`；「跨端接力」`fork-query` 直接从服务端 fork 出 `newSessionId`）。官方客户端只是薄壳——**池账号凭 accessToken 完全可以绕过官方客户端直接读写服务端会话**。

## 2. 服务端接口图（host：`www.workbuddy.cn`，staging 同路径）

### 2.1 会话与消息（账号池读官方对话的关键）

| 接口 | 作用 | 证据 |
|---|---|---|
| `GET /api/session/messages` | **读会话消息**（分页） | `[CloudChatNotifier]` 拉历史；404 时日志「session/sandbox gone」 |
| `POST /v2/agent-gateway` | **聊天发送/流式接收**（SSE，`application/json, text/event-stream`） | agent 网关主通道 |
| `/api/session/fork-query` | **跨端接力**：fork 会话返回 `newSessionId`（`[ForkQuery] ok: newSessionId=`） | 证明会话是服务端实体、跨端可续 |
| `/v2/chat/queue/status` / `cancel` | 任务队列状态/取消 | 排队执行的任务 |
| `/api/memory/profile`、`/api/memory/update_profile` | 记忆档案读写 | |

### 2.2 云电脑（RemoteDesk）

调用链：`alloc` → `start` → `urlsign` → WebRTC 拉流。

| 接口 | 作用 |
|---|---|
| `/as/conversation-sync/remotedesk/alloc` | 分配云电脑实例（返回 `connId`，需 pushToken/deviceId） |
| `/as/conversation-sync/remotedesk/start` | 启动（`RemoteDesktopStartStatus` 状态机） |
| `/as/conversation-sync/remotedesk/urlsign` | **给 `webrtc://` 串流地址签名**（校验 `sessionid == connId`、deviceType） |
| `/as/conversation-sync/remotedesk/stop` | 释放 |
| `/agentos/links/runtimes/`、`/runtimes/([^/?#]+)` | agent 运行时（云沙箱）链接 |
| `/as/workdir/list` | 云端工作目录 |

串流底层是腾讯云游戏引擎（`/cloudrender/cloudgame/cgmanager/alloc_instance`、`webrtc.liveplay.myqcloud.com` 拉流，`&appid=remotedesktop`）。**urlsign 产出的是标准 WebRTC 播放地址 → 理论上可用 WebRTC 播放器只读观看云电脑画面**；键鼠操控是另一套双向通道，复刻成本高，建议第一期不做。

### 2.3 设备与在线（与桌面端逆向吻合）

| 接口 | 作用 |
|---|---|
| `/as/conversation-sync/devices/online` | 设备在线查询 |
| `/edge-cloud/credentials` | Channel 凭据（与 docs/mobile-pairing-protocol.md 一致） |

### 2.4 鉴权

- `Authorization: Bearer <accessToken>`（`TokenResponse(accessToken: ...)`，与 wbspy 账号库存的同源）
- 另有 `x-device-token` 头（设备绑定）
- **clientType 门禁基本在客户端侧**：so 内大量「xxx isn't supported on mobile yet. Please link on desktop.」类字符串——是 App 自己按端隐藏入口，服务端接口未必校验

## 3. 对 wbspy 的结论（回答「有没有实现必要」）

1. **池账号读官方端对话：可行，且是正确路线。** 对话在服务端（`/api/session/messages`），云电脑任务的聊天与产物同为服务端会话——不需要官方客户端在场，不需要 edge-sync 通道。
2. **从池账号发消息同步回官方端：可行。** 走 `/v2/agent-gateway` 原生通道，发出的消息在手机/网页/云电脑全端可见（当前 wbspy 的 OpenAI 兼容网关做不到这一点）。
3. **云电脑画面只读观看：可试。** urlsign 后是标准 WebRTC 流；操控暂不做。
4. **形态**：wbspy 新 tab「会话」＝多账号统一收件箱（官方任何端都做不到按池切换查看）。

## 4. 待确认（下一步）

以上路径与日志证据来自静态逆向；**请求/响应字段形状**需真实流量确认。两个途径任选：
- 官方网页端登录（池账号）→ DevTools Network 抓 HAR（打开会话 + 发一条消息）
- 或给沙箱的 wbspy 登录一个真账号，直接探测 `/api/session/messages` 等端点

拿到形状后即可实现「会话」tab（列表 → 消息 → 可选续聊 → 云电脑会话/产物只读）。

---

## 9. 对比逆向补充（2026-11-29 · 桌面端 5.11.6 + 手机 APK 实测）

### 9.1 样本与获取方式

| 端 | 来源 | 校验 |
|---|---|---|
| Android APK | `https://download.codebuddy.cn/web/workbuddy/workbuddy-latest.apk` | — |
| Linux deb 5.11.6 | `GET /v2/update?platform=workbuddy-linux-x64-deb` → url+sha256 | sha256 实测一致 |
| 桌面安装包命名 | `workbuddy-{darwin,win32,linux}-{arch}`，deb 直链形如 `WorkBuddy-linux-x64-deb-<ver>-<hash>.deb` | |

### 9.2 桌面端 edge-sync/server/index.cjs 关键发现

- **baseUrl 就是 `https://www.workbuddy.cn`**；鉴权 = `Bearer authToken`（本地登录文件里的 token，与 wbspy 同源）+ `X-User-Id` 拦截器注入 + `withCredentials` 兜底；401 自动 refresh 重试
- **对话 CRUD 全在 REST**（`/console/as/conversations/*`）：
  - `POST /conversations/v2`＝**建会话**（返回 conversationId + sessionId；幂等码 14295/409）
  - `GET /conversations/{id}`、`GET /conversations/{id}/session`（返回 E2B 沙箱：`sandboxId`/`e2bDataEndpoint`/运行时 token）
  - `POST /conversations/batch-get`（ids 1~100）
  - `POST /conversations/{id}/delete`
  - `POST /conversations/list`＝**改字段**（重命名/移动），不是列表
- **桌面端会话列表是本地的**；云端只有迁移/推送：`conversation-sync/migrations/legacy`（本地会话批量上传入云端）、`migrations/pins`、`notify/push`、`devices/online|remote-view`
- 手机消息实时通道：`convmsg:<uid>`

### 9.3 鉴权平面实测结论（重要）

| 平面 | 凭据 | 实测结果 |
|---|---|---|
| `/v2/*` 开放 API | Bearer（azp=invite 桌面 token 即可） | ✅ wbspy 已通 |
| `/console/as/*`（对话 CRUD） | **Bearer 且 azp=console**；azp=invite → 403 not_authorized | ✅ 已打通（见 9.4） |
| `/console/api/*`（手机 App 后端） | 实测 Cookie/Bearer/Origin 全 403，疑似 App 专属签发链路 | ❌ 暂不可达 |
| `/console/*` 网页控制台 | `session` Cookie（浏览器登录后由服务端 Set-Cookie） | Bearer 一律无效 |

**azp=console token 的获取方式（已实测）**：
```
POST /v2/plugin/login/send-sms {"phone": "<手机号>"}          → 200
POST /v2/plugin/login/token
      {"login_method":"phone","phone":"...","sms_code":"..."} → 200
data.accessToken 即 azp=console（~28 天有效期）
```
`login_method` 支持 `phone/qq/oneid/ioa`；refresh 走 `POST /v2/plugin/auth/token/refresh` + `X-Refresh-Token` 头（wbspy 现有实现）。

### 9.4 wbspy 可落地的能力（桌面平权）

凭 azp=console token：
- ✅ 读/查/建/删云端会话（含 `batch-get` 批量）
- ✅ 取会话的 E2B 沙箱信息（sandboxId + 运行时 token + worker URL）→ 可继续探运行时上的消息/文件 API
- ⏳ 会话列表枚举：云端无 REST 列表（桌面列表在本地 DB）；id 来源=实时 notify/convmsg 通道或 edge-sync 指令应答
- ❌ 云电脑画面串流（remotedesk alloc/start/urlsign）需要 pushToken/PeerDeviceID，暂缓

### 9.5 「砍短信授权」调研结论（2026-12-06，探针实测 + AOT 静态）

尝试用桌面 token（azp=invite）免短信换 console 权限，结论：**此路不通，短信授权保留**。

探针实测（`tools/probe_console_login.py`，6 变体）：
- `GET /console/client-login` → 400 `{"error":"missing code"}`：端点存在，语义是 **OAuth 授权码换会话**（要 `code`，不收 Bearer token）
- `POST` 带 token（token/accessToken/grant_type 三种字段）→ 全部 403 `not_authorized`：**授权层拒绝**（空 JSON 同样 403，排除「缺字段名」假设）
- `POST /v2/plugin/login/token` `login_method=client` → 400 `unsupported login_method`：白名单无此值

AOT 静态（libapp.so 字符串）：
- App 自身就是调 `/console/as/*` + Bearer（与我们短信换的 token 打同一族端点）
- `code` 来源：App 的 `/auth/authorize` 授权链（`authorize_url`/`authorizeUrlLen` 日志串），由 **App 客户端身份**签发——桌面凭据拿不到这个 code
- `login_method` 相关枚举（phone/oneid/wechat/email/desktop/device）中无面向桌面 token 的取值
- 探针实测补充：`login_method` 白名单 = `{phone, qq, oneid, ioa, apple}`（apple 为文档未记载值）；phone 需 `phone + sms_code`，其余四个均需一次性 OAuth code——**端点不读 Authorization 头**，Bearer token 换 console 权限的任何姿势均不存在

剩余路径：抓包/Frida 提取 App 自身凭据（重，暂缓）。现状（短信 28 天 + refresh 自动续期）为最省事方案。

### 9.6 console 票覆盖推理面 + 智能体驱动打通（2026-12-06，部署机实测 + 抓包）

**console 票（短信换的 azp=console）覆盖推理面：成立（2/3）**
- ✅ `GET /v2/enterprises/personal/models` → 200（agents、commands 列表）
- ✅ `GET /v2/activity/growth/tasks` → 200（积分任务）
- ⚠️ `GET /v3/config` → 400 `check ua, get coding copilot version error`：UA 校验，非权限
- 含义：「短信一次登录」架构可行；扫码登录可降级为兜底。**聊天推理端点（chat completions）未测**，架构改造前必须先补这一测。
- 实测环境：手机号 186****5681 短信授权 → consoleToken 落「workbuddy专用」账号，有效期至 2027-01。

**智能体驱动：已打通（2026-12-06 晚，抓包+实测修正上一版结论）**

> 上一版判「未证实、搁置」是**误判**。经 Reqable 抓包定位到真实通道后，ACP 全链路已跑通。

- 真实通道**不是 REST `/messages`**，而是 **ACP（Agent Client Protocol）over SSE + JSON-RPC 2.0**，端点在 `{port}-{会话id}.workbuddy.agentos-worker.net`（65225 控制面 / 49983 数据面）
- 完整链路（均已实测 200/202）：
  1. `GET /console/as/conversations/{id}/session`（Bearer consoleToken）→ 返回 `token`(session JWT)、`link`(ACP 端点)、`cwd`
  2. `GET {link}` 建 SSE 长连接，头需 `acp-connection-id`(客户端自生成 UUID) + `x-teams-mode: true` + `Accept: application/json, text/event-stream`
  3. `POST {link}` → `initialize` / `session/new` / `session/prompt`，结果经 SSE 推回
- 实测收到 `agent_thought_chunk`、`agent_message_chunk`（真实回复「好的」）、`tool_call`、`artifact`
- agent 自报能力：`loadSession`、`elicitation.{form,url}`、`session/steer`、`session/queue_{enqueue,list,delete,move,send_now}`
- 四个坑：`acp-connection-id` 客户端自生成；`Accept` 必须两种都收；**必须先建 SSE 再 POST**（否则 `connection not found`）；ACP 只认 session JWT（`aud=sandbox-gateway`），consoleToken 直调 401
- 会话跨账号严格隔离：他人会话 `GET .../session` → `403 code=14287 conversation access denied`
- 详细文档见 `docs/acp-agent-drive.md`

### 9.7 单登录架构定案 + 消息通道枚举收尾（2026-12-06）

**短信单登录架构：定案 ✅**
- `POST /v2/chat/completions` 用 consoleToken 可通，关键两件套：
  `User-Agent: WorkBuddy/1.0` + `stream: true`
- console 票已覆盖：推理聊天 + 模型目录 + 积分任务 → 「一次短信（28 天自动续期）」架构成立，扫码登录降级为兜底

**消息通道枚举：穷尽收尾 ❌**
- 21 变体（7 端点 × 3 头形态）全部 404，无字段名线索——路径本身不存在
- 结论：智能体消息通道不走 workbuddy.cn REST；需抓包（模拟器/真机 + mitmproxy）定真实通道