# 抓包全量分析报告（2027-01-01 夜 → 01-02 晨，1610 条）

> mitm 透明劫持 + 官方桌面端实机跑一夜。本报告只记「新」结论，UI 遍历见前一篇。

## 一、总览

| 域 | 条数 | 说明 |
|---|---|---|
| www.workbuddy.cn | 805 | 业务主面 |
| galileotelemetry.tencent.com | 768 | 遥测（可忽略） |
| 其他（COS/codebuddy/github/docs.qq/ardot） | 37 | 扩展与 MCP |

状态码：1564×200、7×101（WSS）、少量 401/404/405（MCP 探测/匿名 config），无异常。

## 二、🚀 头号发现：E2E 密钥是服务端下发的（不是设备协商）

`POST /edge-cloud/credentials` 响应字段全貌：

- `connectToken` / `publishToken`（WSS 连接与发布 JWT，1800s 有效）
- **`encryptionKeys`**：`频道名 → 32字节base64 对称密钥`，7 个频道：
  `convmsg:<uid>`、`reply:<uid>`、`executor:<deviceId>`、`executor:<uid>`、
  `user:<uid>:backendevent / :conversations / :devices`
- **`signingKeys`**：同构映射（32B，疑 Ed25519 seed）
- `keyVersion=1`（整晚会话内 4 次调用均未变，密钥随会话稳定）
- `cfWsUrl` / `apisixPublishUrl` / `maxPayloadBytes=49152` / `heartbeatIntervalMs=30000`

**含义**：cf-publish 的 AES-256-GCM 密文（iv 12B + ct + tag 16B）所需密钥材料
客户端直接从服务端拿——没有设备对私的密钥协商。**lite 自实现上行（路线 A）
只剩本地密码学细节**：实测直接用 seed 当 AES key 解密失败（InvalidTag），
AAD 穷举（channel/msgId/eventId/traceOperation 等）与常见 HKDF 派生（7 info × 4 salt）
也未命中 → 派生/AAD 规范藏在客户端 JS，下一步到 app.asar 里搜
`AESGCM|encrypt|deriveKey|HKDF|signingKeys` 即可锁定。

## 三、新接口形状（网关/lite 可直接用）

| 接口 | 用途 | 形状 |
|---|---|---|
| `POST /v2/chat/busy` | 模型忙闲探测 | `{"models":["hy4.1-flash"]}` → `busy_level:"idle"` |
| `POST /billing/meter/get-user-resource-summary` | 积分包余量 | 返回 Packages[]（CycleTotal/Remain/UsedCapacity, credits） |
| `POST /billing/meter/get-user-resource-free-packages` | 免费包 | 同构 |
| `POST /v2/plugin/auth/token/refresh` | console token 自动续期 | `{}` → 新 accessToken（azp=console，exp≈30 天） |
| `POST /console/as/conversations/<id>` | 会话改名 | `{"title":"你好","updatedAtMs":...}` |
| `POST /edge-cloud/credentials` | 设备凭证 | 请求带 `chSdkVersion:2.3.7 / appVersion:5.11.8 / capabilities.decompress:["deflate"]` |
| `GET /v2/as/scheduler/tasks`、`my-tasks/logs` | 定时任务/日志 | 空列表 `{"tasks":[],"total":0}` |

## 四、行为规律（复刻参考）

- `cf-publish` 一晚 440 条，`reply:` 通道为主，会话空闲时仍持续（心跳 30s + 事件分片 partIndex/partTotal）。
- `msg-center/message/summary` 99 条轮询（通知红点），可本地缓存节流。
- `scheduler/my-tasks/logs` 32 条轮询（10min 级）。
- MCP 探测固定 9 家端点、GET 404/405 + POST 建连，客户端按结果聚合连接器状态。

## 五、✅ E2E 协议已完全破解（2027-01-02 补记）

对照 `edge-sync/server/index.cjs`（app.asar.unpacked/extensions/edge-sync）源码锁定全部细节：

- **AES key 无派生**：`importKey("raw", base64decode(encryptionKeys[频道]))` 直用；
- **AAD** = utf8(`"{msgId}|{partIndex}|{partTotal}|{keyVersion}"`)；
- **签名** = HMAC-SHA256(`serializeEnvelopeNoSig(env)`, signingKeys[频道])，字段顺序
  v→msgId→partIndex→partTotal→eventId→[seq]→ts→iv→ciphertext→tag→keyVersion→
  [senderDeviceId]→[eventType]→[enc]；
- **明文** = JSON（可 `enc:"deflate"` 压缩，≥COMPRESS_MIN_BYTES 才压）；
- 实测 **425/440 全量解密成功**，明文两类：`wb.event.v1` 事件广播
  （conversation created/historyLoaded/commandsUpdate/prepareStatus/requestUpdate 等）
  + `wb:*` RPC 应答（conversations:get/list/listPinned/requestEntries、models:list、
  connectors:states、automations:list/listRecords、artifacts:list、workspaces:list、
  config:preference/product）；
- 分片聚合：`partIndex/partTotal` 分片同 msgId 拼接；`__chsdkBatch:1` 批量事件。
- 解密器固化：`tools/decrypt_capture.py`（用法见文件头）。

**至此 cf-publish/cf-connect 全链路可复刻**：lite 直发云端会话（路线 A）不再有密码学障碍。

## 六、下一步（更新）

1. asar JS 里定位密钥派生/AAD → 打通 cf-publish 自实现（lite 直发云端会话）；
2. lite 增量：busy 探测 + 积分包余量进状态屏、会话改名 REST、token/refresh 自动续期；
3. 原始抓包已打包上传网盘「临时文件」（1610 条全量）。
