# 云端会话协议完整逆向 + lite 接入方案（2027-01-02）

> 来源：官方桌面端 5.11.8/5.13.2 源码（edge-sync/server/index.cjs）、
> mitm 透明抓包（1610+ 条，AES-GCM 已全量解密）、真机 executor 实验。
> 前置文档：`edgesync-capture-analysis-20270102.md`（密钥分发与密码学公式）。

## 1. 角色模型：谁在算什么

```
手机/网页 ──(sendPrompt)──▶ 云端 ──relay──▶ executor:<deviceId>（桌面端 / wbspy-lite）
   ▲                                                │
   └────── convmsg:<uid>（流式 session/update）◀────┘
```

- 云端**不跑模型**，只做消息 relay + 会话持久化；真正的作答在 executor
  （桌面端本地或 wbspy 账号池）里完成。
- 手机发的任务派给**哪台设备**由手机端「连接电脑端 → 选择设备」决定，
  云端不会自动挑；设备必须 `remoteViewFlag=1`（`PUT
  /console/as/conversation-sync/devices/remote-view`）才会出现在可选列表。
- `executor:<deviceId>` 是设备-对-设备指令通道（源码 §5
  `startListeningCommands`）；`user:<uid>:conversations` 是用户级事件广播
  （conversation.created / renamed / task.finished 等 `wb.event.v1`）；
  `convmsg:<uid>` 是聊天流式内容（手机端直接渲染的通道）。

## 2. 发布通道：WSS 只读，写入走 cf-publish 加密信封

| 项 | 事实 |
|---|---|
| 传输 | WSS（Centrifuge）：订阅频道明文收；**publish 一律被拒 code=103**（即使已订阅） |
| 写入 | `POST https://www.workbuddy.cn/cf-publish/api/publish`，`Authorization: Bearer <publishToken>`（credentials 下发，aud=cf-publish） |
| 信封 | `{v,msgId,partIndex,partTotal,eventId,ts,iv,ciphertext,tag,keyVersion,senderDeviceId,enc,sig}`，可按 `maxPayloadBytes`(49152) 分片 |
| AES | AES-256-GCM，key = base64decode(encryptionKeys[channel])，**无派生** |
| AAD | `utf8("{msgId}|{partIndex}|{partTotal}|{keyVersion}")` |
| 签名 | HMAC-SHA256(signingKeys[channel], 紧凑 JSON：v→msgId→partIndex→partTotal→eventId→ts→iv→ciphertext→tag→keyVersion→senderDeviceId) |
| 压缩 | 可选 `enc:"deflate"`（明文 zlib） |
| 返回 | 200 `{"result":{"offset":N,"epoch":"..."}}` |

**密钥命名坑**：`reply:<requestId>#<uid>` 频道没有独立密钥，回退到基钥
`reply:#<uid>`（`executor:#<uid>` 同理）；其它频道精确匹配。凭证里的
`subscriptionTokens` 按频道名精确给，`executor:<ownDeviceId>` 只给本机。

## 3. executor 协议时序（实测）

1. 设备注册：`PUT .../devices/remote-view {deviceId, flag:1}` → 出现在设备列表
2. `POST /edge-cloud/credentials` → connectToken / publishToken /
   subscriptionTokens / encryptionKeys / signingKeys / apisixPublishUrl /
   cfWsUrl / heartbeatIntervalMs(30000) / keyVersion
3. WSS connect → subscribe `user:<uid>:devices`、`convmsg:<uid>`、
   `user:<uid>:conversations`、`executor:<deviceId>`
4. 每 25~30s 向 `user:<uid>:devices` 发 `device.online`
5. 云端可能先问 `wb:models:list` → 回 `replyChannel`：
   `{"success":true,"channel":"wb:models:list","result":{"items":[...]}}`
6. 任务到达 `executor:<deviceId>`：`wb:conversations:sendPrompt`
   ```json
   {"type":"wb:conversations:sendPrompt",
    "args":["<conversationId>",
            [{"type":"text","text":"你好"}],
            {"clientRequestId":"...","clientTimestamp":1798815561960}],
    "commandId":"local_cmd_<uuid>","requestId":"<uuid>",
    "replyChannel":"reply:<requestId>#<uid>"}
   ```
7. executor 回执到 replyChannel（`{"success":true,"channel":...}`，可带
   `accepted/sessionId`），然后向 `convmsg:<uid>` 发 **JSON-RPC
   session/update** 流式事件（源码 `publishMessageEvent`，
   `{jsonrpc:"2.0",method:"session/update",params:{sessionId,conversationId,
   messageId,update:{sessionUpdate,...}}}`）：
   - `agent_message_chunk`（content.type=text，逐片）
   - `session_end_turn`（stopReason=end_turn）
   最后向 `user:<uid>:conversations` 发 `wb.event.v1` 的 `task.finished`。
8. 会话元数据事件（`conversation.created / renamed / updated`）优先发到
   `user:<uid>:conversations`（手机端会话列表刷新用）。

## 4. wb:models:list 完整表（22 模型，抓包解密固化）

数据文件：`wbspy/data/cloud-models.json`（cloud_chat.DEFAULT_MODELS 直接加载）。

| 模型 | 倍率 | 输入 | 输出 | 上下文档位 | 推理等级 |
|---|---|---|---|---|---|
| fast-model 快速 | x0.15 | 300k | 48k | 固定 | - |
| balanced-model 均衡 | x0.50 | 300k | 48k | 固定 | - |
| deep-model 极致 | x1.00 | 300k | 48k | 固定 | - |
| hy4std Hy4 | x0.29 | 960k | 64k | 300k/600k/960k | high |
| hy4.1-flash / ctrl / exp | **x0.00** | 960k | 64k | 300k/600k/960k | high（不可关） |
| deepseek-v4.1-flash | **x0.00** | 1000k | 128k | 300k/600k/1000k | low/high/max |
| glm-5.3-flash | **x0.00** | 1000k | 131k | 300k/600k/1000k | low/high/max |
| kimi-k3.2-flash | x0.10 | 1000k | 128k | 300k/600k/1000k | low/medium/high/xhigh/max |
| minimax-m3.1-flash | x0.08 | 1000k | 128k | 同上 | low/medium/high/xhigh/max |
| mimo-v2.6-pro | x0.13 | 1000k | 128k | 同上 | - |
| step-5 | x0.33 | 1000k | 64k | 300k/1000k | low/medium/high/xhigh/max |
| minimax-m4 | x0.35 | 1000k | 128k | 300k/600k/1000k | low/…/max |
| deepseek-v4-pro | x0.51 | 1000k | 128k | 同上 | high/xhigh |
| qwen4-max | x0.53 | 1000k | 128k | 同上 | low/high/xhigh |
| glm-5.3 / glm-5.4 | x0.69 | 1000k | 64k/32k | 同上 | low/high/max |
| minimax-m4-highspeed | x0.70 | 1000k | 128k | 同上 | low/…/max |
| kimi-k2.8-preview | x0.77 | 1000k | 64k | 同上 | low/high/max |
| kimi-k3.1-pro | x0.97 | 1000k | 32k | 同上 | low/high/max |
| kimi-k3 | x1.62 | 1000k | 32k | 同上 | low/high/max |

全模型 `supportsImages/supportsToolCall/supportsReasoning=true`；
`maxAllowedSize`≈1M；reasoning+contextWindow 原始字段见 data 文件（lite 的
模型选择器 UI 靠它渲染档位）。

## 5. 工作区与权限模式（桌面端实点 + 抓包）

- **新建工作区（Groups/New Group）**：纯本地操作，**零 HTTP**；桌面端本地
  建目录后通过 `wb:workspaces:list` RPC（明文）报给云端。lite 自己定即可。
- **权限模式（Allow full access / Default Permissions）**：本地偏好，变化时
  生成 `wb.event.v1` 事件 `config.preference.localTaskPermissionMode.changed`
  `{payload:{key:"localTaskPermissionMode",value:"full-access"|"default-sandbox",previous:...}}`
  发 `user:<uid>:conversations`；无手机在线时被 publish_gate 抑制（日志
  `REMOTE_WB_EVENT_SKIP reason=publish_gate`）。
- 桌面端**没有**「云端执行」按钮——执行端选择只存在于手机端。

## 6. 网关与 lite 实装（本次代码）

| 位置 | 改动 |
|---|---|
| `wbspy/cloud_chat.py` | `CloudExecutor`：注册/凭据/WSS订阅/心跳 + AES-GCM/HMAC 信封发布 + 密钥回退映射 + executor 指令分发（models:list、sendPrompt）+ session/update 流式回推 + task.finished |
| `wbspy/data/cloud-models.json` | 官方 22 模型完整表（倍率/上下文/推理/视觉） |
| `wbspy/webui.py` | `GET /api/cloud/executor` 状态；`POST /api/cloud/executor/start` 用 console token 启动 executor（on_prompt 走账号池 chat_failover，40字/片流式）；`POST /api/cloud/executor/stop` |
| `wbspy/static/lite.html` | 云端会话屏顶部「云端执行」开关 + 状态行（设备 ID 提示在手机选择设备里选它） |

## 7. 未解/待验

- 云端是否在 `sendPrompt` 前还要求别的 executor 指令（仅实测到
  models:list；其它设备指令按「未处理」记录）。
- 多 executor 在线时的路由确认（当前理解=手机选中设备）。
- `conversation.created/renamed/updated` 是否需要 executor 主动发布以
  免手机端列表不刷新——待真机联调确认。
- 真机闭环：手机「选择设备」切到 wbspy-lite 发消息（**需要人工在手机上
  点一下**，本地实验已全链路验证通过）。
