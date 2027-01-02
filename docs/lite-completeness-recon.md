# lite 功能完整化调研（2027-01-01）

> 目标：让手机浏览器里的 `/lite` 获得接近官方客户端的云端能力。
> 依据：本次桌面端实机遍历抓包（947 条，含 393 条 cf-publish）+ edge-sync 日志 +
> 现有协议文档。现状：lite 四屏 = 状态 / 聊天（走网关自有 /v1，与官方会话无关）/
> 签到 / 官方会话（只读）。

## 一、能力差距矩阵

| 能力 | 官方客户端 | lite 现状 | 缺口 |
|---|---|---|---|
| 看云端会话列表/详情 | ✅ | ✅（旁路+batch-get） | 分页、图片/文件块渲染 |
| 向云端会话发消息 | ✅ | ❌ | **E2E 加密上行**（见二） |
| 流式接收回复 | ✅ | ❌ | 回包同样加密 |
| 新建/改名/删除会话 | ✅ | ❌ | REST 未加密，可直接做 |
| 任务完成推送 | ✅ | ❌ | notify/push 可轮询替代 |
| 模型列表/切换 | ✅ | ✅ | 无 |
| 签到/积分 | ✅ | ✅ | 无 |
| 图片/文件发送 | ✅ | ❌ | 依赖上行加密先通 |

## 二、核心障碍：cf-publish 是端到端加密

抓包实锤（393 条上行全部同构）：

```json
{"channel":"reply:<uuid>#<uid>","data":{"v":1,"msgId":...,"iv":"...",
 "ciphertext":"...","tag":"...","keyVersion":1,
 "senderDeviceId":"6e902e35-...","sig":"...","traceOperation":"reply"}}
```

AES-256-GCM（iv/ciphertext/tag）+ 签名 + senderDeviceId + keyVersion（有撤销机制，
手机端 2.15.0 已出现 `device.remote-view.revoked` 事件）。**消息命令形状已知**
（`wb:conversations:sendPrompt`，见 edge-sync.log CMD_RAW_PAYLOAD），缺的是密钥派生链。

## 三、两条实现路线

### 路线 A：自实现 E2E 发布（理论正解，成本高）
1. 从 `/edge-cloud/credentials` 拿 encryptionKeys/signingKeys（已能拿到）；
2. 逆向密钥派生：会话级对称 key 从哪来——需在 mitm 里比对 remote-view/device
   握手帧与 keyVersion 轮换；签名算法（Ed25519?）待确认；
3. 注册 wbspy 为合法设备（device.hello 握手已复刻）拿 senderDeviceId 资格。
- 风险：密钥可能只在官方设备对内分发，服务端按设备白名单校验 sig → 随时被封。
- 工作量：1~2 周，且不稳定。

### 路线 B：本地桥接官方 edge-sync（推荐，快而稳）
wbspy 与官方桌面端同机运行，edge-sync 内部是明文（日志已证）：
1. 上行：wbspy 通过本地通道把 `sendPrompt` 注入官方 edge-sync（日志命令重放 /
   本地端口劫持二选一，需再确认注入点）；
2. 下行：wbspy 监听 edge-sync 的 PUB_CHUNK（日志旁路或 hook），明文 chunk 直接
   SSE 给 lite；
3. lite 只需加「云端会话」发消息输入框 + SSE，走 `/api/cloud/conversations/:id/send`。
- 工作量：1~2 天。限制：依赖官方桌面端在线。

## 四、不依赖加密、可直接做的增量
- 会话管理 REST（新建/改名/删除/置顶）：`console/as/conversation-sync` 未加密；
- 会话详情分页 + 富文本块渲染；
- task_finished 轮询通知（lite 顶部小红点）；
- 图片/文件读取渲染（下行 batch-get 数据未加密）。

## 五、结论
**先做四（无风险增量），上行走路线 B（1~2 天出可用版），路线 A 作为长期逆向目标
继续在 mitm 里积累密钥派生证据。** 交接手册与抓包已在网盘「临时文件」。
