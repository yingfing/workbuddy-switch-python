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

## 七、补记（2027-01-02 下午）：动态配置源与版本渠道

### 7.1 模型表动态源：GET /v3/config

模型表**不是**静态内置——官方由服务端 `GET https://www.workbuddy.cn/v3/config`
下发（约 55KB JSON）。请求需完整桌面端指纹，缺一即 400
`code=12403 "check ua, get coding copilot version error"`：

```
User-Agent: WorkBuddy/5.11.8 WorkBuddy/5.11.8 CLI/2.176.0   ← 版本须与 X-Client-Version 一致
X-Requested-With: XMLHttpRequest
X-Client-Version: 5.11.8
X-Client-Platform: linux
X-Client-Product: WorkBuddy
X-Domain: www.workbuddy.cn
X-Product: SaaS
Authorization: Bearer <accessToken>
```

- `data.models[]`：全量模型定义（抓包 79 条），**带 `credits` 倍率字段的才是
  会话可见模型**（内部/补全/视频/图像模型无此字段）；另有 `modelTiers[]`
  （订阅优先调度徽标，非模型清单）。
- **运营动态适应实测**：2027-01-02（元旦）比对 01-01 快照，服务端已下发
  `hy4.1-flash-paid`（x0.03）/`deepseek-v4.1-flash-paid`（x0.11）/
  `glm-5.3-flash-paid`（x0.08）等活动折扣档及 24 个新增模型——
  官方改倍率/上新模型只动服务端配置。
- 网关已实装：`cloud_chat.py fetch_models_remote()/load_models()`，
  远端 → 6h TTL 缓存 → 静态快照 → 最小三档 四级回退。

### 7.2 桌面客户端版本渠道：GET /v2/update

更新 feed：`GET https://copilot.tencent.com/v2/update?platform=<client>&version=<cur>`
（UpdateService，Squirrel/NSIS）：

- client 组装规则：`${prefix}-${platform}-${arch}`，prefix 经
  `resolveUpdateClientTypePrefix` 归一为 `workbuddy`；
- 实测仅 darwin 渠道有投放（`workbuddy-darwin-arm64` / `workbuddy-darwin-x64`），
  win/linux 平台名服务端 10001 invalid platform；
- 响应：`{version, productVersion, url(下载直链), sha256hash, timestamp}`；
- 实测最新 `5.13.2.46730741`（2027-01-02），对比桌面端 5.11.8 已落后两个小版本。
- 网关已实装改版监测：`client_version.py` + `GET /api/client/version`
  + lite 页改版提示条（6h 缓存，点击确认落库）。

### 7.3 积分活动接口清单（accessToken 可直调）

| 接口 | 用途 | 状态（2027-01-02） |
| --- | --- | --- |
| `POST /v2/billing/meter/checkin-activity-status` | 签到状态（streak_days/daily_credit/total_credits） | 活跃，100 积分/天，连签 74 天，累计 7400 |
| `POST /v2/billing/meter/daily-checkin` | 签到领取（幂等，重复 10001「今天已签到」） | ✅ |
| `GET /v2/activity/growth/buddy/info` | Buddy 宠物（拿铁喵 R·氛围调节师） | 活跃 |
| `GET /portal/activity/share/info?activity_code=campaign_share_referral` | 分享裂变（3 好友 30 积分） | 至 2027-12-31 |
| `GET /v2/activity/ambassador/status` | 大使资格 | isAmbassador=false |
| `GET /v2/billing/meter/get-user-resource-{summary,free-packages}` | 积分/套餐余量 | — |

活动横幅另见「New Year Double Rewards」（`/act/new-year-promotion-2027`）与
2026 Buddy App 年度投票（无积分）。

### 7.4 运维注意事项

- 网关直连请求在 mitm 透明劫持环境下需信任 mitm CA
  （`REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt`，`__init__.py` 已注入）；
- git push 遇 502 时按 runbook 临时摘除 443 REDIRECT 规则再推；
- 签到托管属网关既有能力（`wbspy auto` / `checkin_sweep`），无需脚本化。
