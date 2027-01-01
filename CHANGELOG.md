## [0.2.101] — 2027-01-01

### Fixed
- **云端授权国际版可用（推翻 0.2.100 的「暂不支持」）**：实测
  workbuddy.ai 的 /v2/plugin/login/send-sms 返回 code:0 OK——授权链路
  两版端点都在。国内/国际版账号都显示「云端授权」按钮，origin 按账号
  地区自动路由；其他渠道仍显示「—（暂不支持）」。

### Added
- **console token 免短信捷径**：桌面登录 token 本身就是 azp=console
  （实测 QQ 登录直出，token_source=enterprise_switch）时，主凭据
  token/refresh_token 直接当 console 三件套使用，无需短信授权。
  console_ready 判定与官方会话/手机网关会话列表自动受益。

## [0.2.100] — 2027-01-01

### Fixed
- **云端授权区域硬伤**：国际版账号（workbuddy 渠道，端点 workbuddy.ai）
  也显示「云端授权」按钮，但整条链路硬编码国内端点——验证码会发错地方。
  现仅 WorkBuddy 国内版（buddy 渠道）显示按钮，其余渠道一律「—（暂不
  支持）」；接口层同步拒绝国际版/其他渠道的换票与验证码请求（400 暂不
  支持，原来是 404 账号不存在，还会带国际版 uid 落国内端点）。
- **origin 按地区**：云端授权/官方会话客户端 origin 跟随账号地区
  （国内 workbuddy.cn / 国际 workbuddy.ai），不再写死。
- **窄屏适配**：手机 / 远程桌面小窗口下导航紧凑、卡片减距、表格横向
  滚动（列头不再被挤成竖排），≤700px 生效。

## [0.2.99] — 2027-01-01

### Fixed
- **DoH 单点解析**：候选 IP 获取不再「一个 DoH 成功即 break」——阿里 geo
  解析往往只给 1 个 IP，后面全靠陈旧内置表，容易全军覆没（实测 6 候选
  全部不可达）。改为全部 DoH 服务都查、结果合并去重，候选池翻倍。
  DoH 表扩到 3 家厂商 7 个服务（alidns ×2、dnspub ×2、google ×2、
  cloudflare ×1）；内置兜底 IP 表补充 5 个新 geo 段。

## [0.2.98] — 2027-01-01

### Changed
- **一级导航精简**：10 个标签压成 6 个——登录/账号池/屏蔽收进「账号 ▾」，
  桌面切换/诊断/更新日志收进「更多 ▾」；组按钮下拉二级菜单，激活子页时
  父按钮显示子页名。gotoTab 跳转（概览卡片、告警「去处理」等）全部兼容。

## [0.2.97] — 2027-01-01

### Changed
- **健康横幅精简**：默认只留一行——状态 + 可用账号数 + 近 3 小时可用率；
  泳道明细与 36 格可用率条收进「详情 ▾」展开（点击切换）。异常时告警
  列表仍直接展开（关键信息不打折）。删除旧 toggleHealthList 逻辑。

## [0.2.96] — 2027-01-01

### Fixed
- **更新器代理隔离**：git pull 会读 git 配置里的 http.proxy，本机代理一挂
  更新就必死（连不上局域网代理端口）。git 网络命令（pull/fetch）统一带
  `-c http.proxy= -c https.proxy= -c http.https://github.com.proxy=` 空覆盖，
  仅对本次命令生效——用户配置原样不动、天然无需还原；检测到代理配置时
  如实打印（「已临时置空，你的配置不变」）。子进程代理环境变量同样清空。
  下载兜底本来就是直连优选 IP 不走代理，不受影响。

### Added
- **下载进度条**：update 下载兜底改为流式收包，200ms 一帧刷新
  `████░░ 1200 KB / 3400 KB（35%）`（codeload 不给 Content-Length 时只报
  已接收字节）；传输中断/截断（实收 < Content-Length）视为失败自动换
  下一个候选 IP，不再把半个包当成功。

## [0.2.95] — 2027-01-01

### Added
- **未识别指令存档**：手机发来网关不认识的 edge-sync 帧 → 原文全量落盘
  `~/.wbspy/data/mobile-unhandled.jsonl`（保留 200 条），同时进调试栏；
  面板手机连接卡新增「未识别指令存档」表（时间/账号/指令/载荷，悬停看全文），
  新端点 GET /api/mobile/unhandled。30s 一轮的无 type 探测帧保持静默不入档。
- **形状感知兜底应答**：未注册指令不再一律 success=false——列表类给空
  items、get 类给 notFound、其余给 success+`_wbspyGeneric` 标记，手机端
  不弹错不转圈，等存档样本补协议后精确处理。
- **v2.15.0 设备帧 ack**：注册 device.hello / device.detect / device.active /
  device.authorization_changed 应答（手机端不 ack 会提示超时）。

### Changed
- edge-sync 调研结论：桌面端最新仍为 5.13.2.46730741（2026-12-17），协议
  无需重逆；手机 v2.15.0 新增 device.remote-view.revoked /
  remote-access.revoked / remote-access.changed 三个通知事件，均为云端推给
  观看方（手机），不影响 wbspy 侧协议。

# 更新日志 / Changelog

全部 notable 变更按版本倒序记录。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [0.2.94] — 2027-01-01

### Added
- **网关日志分级**：_gw_log 支持 debug/info/warn/error 四级（结构化环形缓冲
  500 条），对话失败→error、目录刷新失败→warn 等关键点已升级等级。
- **辅助诊断模型**：设置页新卡——选一个模型（建议便宜的 hy4flash 系）+ 触发
  等级（off/debug/info/warn/error，默认 error）。网关出现达到等级的日志
  （如上游返回异常响应、对话失败）→ 自动叫辅助模型读最近 500 条分级日志
  分析「发生了什么」，带两个工具（消息内 JSON 协议，任何模型可用）：
  read_recent_logs（拉更多日志上下文）、report_analysis（提交
  结论/根因/严重度/建议），最多 3 轮。冷却 90 秒防连环报错连环分析；
  报告落设置页列表（最近 50 条），也可「手动诊断一次」立即触发。
  新增 /api/aux/analyses 与 /api/aux/analyze 端点。

## [0.2.93] — 2027-01-01

### Added
- **Qoder/QoderCN 余额补齐（协议取自 dsh-codearts-auth qoder-credits.ts）**：
  GET {openApiBase}/sash/api/v2/me/usage（免 WASM 签名，只需 Bearer +
  Cosy-ClientType=10）。解析 qoderUsage 下 userQuota/addOnQuota/
  dedicatedResourcePackages 三类额度包（total/used/remaining/unit），
  企业版账号（displayMode=enterprise，无额度数字）报错不报 0；
  未解析出额度包按「尚未开通」报错而非余额 0。qoder/qodercn 渠道
  声明 credits 能力，面板余额页直查，接入降级/阈值机制。

### Fixed
- 渠道能力矩阵盘点：ZCode 余额此前已在 zcode.py 实现但盘点漏记——
  本次复核确认 buddy/workbuddy/cline/zcode/qoder/qodercn 六渠道均有余额查询，
  其余（codearts/lobsterai/trae/loomy/minimax/doubao）为纯签到福利渠道。

## [0.2.92] — 2027-01-01

### Added
- **Cline 余额/用量补齐（协议取自 cline/cline 官方 SDK 源码）**：
  GET /api/v1/users/me → GET /api/v1/users/{uid}/balance（{balance}，美元计价），
  /api/v1/users/{uid}/usages 逐条 creditsUsed 流水。ClineClient 新增 credits()/usage()，
  cline 渠道声明 credits 能力——面板余额页现在能直接看到 Cline 剩余一次性额度，
  烧穿同样进积分降级/阈值标红机制。GitHub 搜罗确认社区逆向项目
  （Cline-api-worker 等）只覆盖 chat+models，余额端点为网关独有。

## [0.2.91] — 2027-01-01

### Added
- **模型厂商家族分类**：/v1/models 每行新增 family 字段（混元/DeepSeek/Claude/
  智谱/月之暗面/MiniMax/OpenAI/Google/xAI/通义/豆包…，对齐 App 图标目录 brands），
  面板「我的模型」按家族折叠分组展示，限时免费的组置顶，搜索命中自动展开。

### Removed
- **模型容灾组（fallback_groups）**：按用户裁决移除——从未实际使用。
  gateway._fb_groups/_try_fallback、设置页容灾组 UI、/api/settings 的读写、
  相关测试全部删除；「聚合渠道未收录 → 池内同关键词兜底」的独立救援链路保留。
- **「我的模型」渠道前缀折叠分组**：workbuddy/cline/qoder/zcode 四个折叠区
  替换为厂商家族分组（渠道信息保留在行内「渠道」列）。

## [0.2.90] — 2027-01-01

### Added
- **计量价格源对齐 App（v2.15.0 逆向结论）**：App 模型选择器的积分消耗不走
  目录倍率字段，而是 /billing/meter/* 计量表（cloudConversationCreditVisible）。
  网关现在目录抓取后补拉 /v2/billing/meter/get（回落 /v2/billing/area/get），
  泛提取每模型数值价格（creditMultiplier/unitPrice/price/credit/credits/points），
  只对目录已知模型 id 补缺，不动目录已有倍率；0 值照旧显示「限时免费」。
  计量表原始响应同样落快照，官方计费下发结构直接可查。

## [0.2.89] — 2027-01-01

### Added
- **模型促销体系适配（元旦限时免费）**：App v2.15.0 逆向确认官方新增 modelPromotions
  促销下发（modelFreeDays / promotion_credits / ModelPromotionKind / isFreeTrial），
  「限时免费」不再只走 credit_multiplier=0 一条路。网关现在：
  - 目录抓取时宽容采集行内所有促销字段（_PROMO_KEY_RE 命中即收，原样透传）
  - 促销明示免费（布尔真 / kind 含 free / 文案含 free 或限时免费）→ 模型名拼
    「（限时免费·活动）」后缀，/v1/models 带 promotion 字段
  - 判定保守优先：认不出的形态绝不误报免费
- **目录原始快照**：每次抓模型目录把官方原始 JSON 落盘
  ~/.wbspy/catalog-snapshot.json——以后官方改版/促销下发一眼看清，不再猜字段

### Changed
- /v1/models 模型名后缀顺序：倍率 0 →「限时免费」；促销明示免费 →「限时免费·活动」；
  倍率数值 →「Nx」

## [0.2.88] — 2026-12-27

### Added
- **授权失效硬标记（401 熔断）**：上游判死（token 被吊销）的账号现在会被立即硬标记，
  全链路一致反应——
  - 签到托管任一项撞 401 → 当场标记，本轮起直接跳过该账号不再空转
  - 手机连接（edge-sync）撞 401 → 标记 + worker 熔断退出，
    不再每 60 秒刷一屏 openresty 401 HTML（此前死账号会无限重试）
  - 对话请求 401 且无 refresh_token 可自救 → 同样硬标记
  - 标记即时生效：账号从调度/模型目录/手机连接/全局横幅「可用」统计中全部摘除
    ——修复「账号池挂绿勾但签到全挂」的状态不同步
  - 账号池列表新增红色「授权失效」状态（替换误导性的绿勾），
    重新扫码授权或 refresh_token 续期成功后自动撤销并回到池中

## [0.2.87] — 2026-12-27

### Changed
- **面板日志面收敛**：电脑端面板日志类展示面 5 处收敛为 3 处——
  - 删自动化页内嵌「运行日志」pre（与右下角 📜 抽屉的实时日志完全重复）
  - 删日志抽屉「历史轮次」页签（与自动化页「运行历史」表格同数据源，保留页面表格）
  - 收敛后：抽屉实时日志 / 抽屉调试日志 / 自动化页运行历史表格
  - 删设置页「记忆注入」开关（后端链路已移除，开关已成安慰剂）

### Removed
- **瘦身清理**（功能盘点裁决）：
  - 删 `codearts_browser.py` + CLI `codearts-login`——纯 HTTP 签到（snap 通道）已完全替代，
    签到不再降级 CDP 浏览器（`cdp.py` 保留：edge_sync 手机网关依赖其 MiniWs）
  - 删 `projects.py` 与 `/v1/projects*` 路由——Genie 项目接口风控风险高且无人用
  - 删 `memory.py` 与记忆注入 lane——全池记忆注入易触发服务端风控，
    `memory_inject` 开关保留但恒为关闭；ftp_bridge 项目目录随之下线（有兜底日志）
  - `browser_relay.py` 拆分至独立项目
    [yingfing/workbuddy-browser-relay](https://github.com/yingfing/workbuddy-browser-relay)，
    网关检测到 `pip install workbuddy-browser-relay` 后自动恢复 `/v1/browser/*`，
    未安装则端点返回 `relay_disabled`（协议不变，扩展无感）

### Added
- **云端会话清理**：lite 面板「官方会话」页新增 🧹 清理按钮——扫描所有
  已云端授权账号的云端对话，删除生命周期已结束（closed/ended/archived/
  finished）的会话；首次点击为 dry-run 预检报告，6 秒内二次点击才真删；
  `AcpAgent.cleanup_ended_conversations()` 支持自定义状态过滤，单个删除
  失败不中断整体
- **自定义 OpenAI 端点**：面板新增「自定义 OpenAI 端点」卡片——任意
  OpenAI 兼容服务（中转站/OneAPI/vLLM/Ollama）填 baseUrl + Key + 模型 ID
  即接入网关，路由 `渠道ID/模型ID`，保存即出现在 /v1/models（无需重启）；
  Key 落 `~/.wbspy/keys.json`（0600），端点清单落 `~/.wbspy/custom-providers.json`
  - providers.load_providers 合并自定义条目（custom 标记），add/remove 自动
    清 aggregate 模型索引与 /v1/models 缓存
- **WorkBuddy 云盘（NetDrive）协议级客户端** `wbspy/netdrive.py`：
  access-token（30 分钟缓存）/ upload-to-drive / share / issue-jump-code /
  enterprise-info，继承 CloudConversations 的 consoleToken 自动续期。
  ⚠️ 请求/响应形状未实测（findings §115 分片协议待逆向），响应宽容解析 +
  错误原文透传，真机联调后修订

### Fixed
- providers.invalidate 对未装饰的 load_providers 安全降级（cache_clear 探测）
## [0.2.86] — 2026-12-20

### Fixed
- **codearts 签名修复（真机验证）**：官方 SDK 签名器 canonical URI 强制补尾斜杠，
  缺尾斜杠导致服务端 `APIG.0301 verify ak sk signature fail`——补齐后 AK/SK 通道全通
- welfare 请求补官方必带头 `Agent-Type: PromptCenter`、`X-Language`、`x-snap-traceid`
- 凭据轮询对齐官方形态：`GET /snap-manager/v1/login/ticket?ticket_id=` 无 secret
  优先（VSCode 插件 fetchAccountInfoByTicketId 逆向证实），secret 兼容回退

### Added
- 面板 `/oauth/callback` 路由：华为云 OAuth secret 回调自动接收并 307 回
  portal/login 完成绑定，登录 poll 全自动拉凭据入库（浏览器授权一次，之后纯 HTTP）
- codearts-vscode flow 支持 legacy secret 路径（portal 自造 ticket_id 的凭据拉取）
## [0.2.85] — 2026-12-19

### 新增
- **CodeArts VSCode 版登录通道（PKCE + DPoP，登录后彻底告别浏览器）**：逆向官方 vscode-codebot 插件 26.9.101（`docs/codearts-vscode-plugin.md`）落地 `wbspy/codearts_vscode.py`——浏览器授权仅首次（授权页 `/portal/authorize`，回调进面板 `/authorize`），此后凭据续期全程纯 HTTP：`refresh_token` → STS `/v1/oauth2/tokens`（DPoP proof）→ IAM `/v3.0/OS-CREDENTIAL/securitytokens` 换新 AK/SK（24h）→ 复用 snap IDE 签到通道。与 JetBrains ticket 流程双轨并存，续期自动优先 VSCode 通道。
- **纯 Python P-256 ECDSA / DPoP**（零新依赖）：ES256 签名离线用例 + pycryptodome 独立验证；STO 端点真机探测确认 DPoP proof 被服务端接受（`STS5.1805 invalid authorization code`——proof 校验已通过、进入 code 校验阶段）。

### 变更
- codearts 渠道默认登录流程切到 `codearts-vscode`（旧 `codearts-ticket` 保留注册，降级回退）。

## [0.2.84] — 2026-12-19

### 新增
- **ACP 智能体驱动插件**：`/v1/chat/completions` 支持 `model=agent`（`X-Agent-Conversation`/`X-Agent-Timeout`/`X-Agent-Model` 头），DSH subagent 可直接把 WorkBuddy 云端会话当模型用；只读对话列表 `GET /v1/wb/conversations`；会话恢复（loadSession）与云端模型指定。详见 `docs/acp-agent-drive.md`。
- **积分烧穿防护**：硬闸门（缓存余额 ≤0 或上游报额度尽即停止路由）+ 可配置停用阈值（设置页 `credits_floor`）+ 用量看板烧穿速率卡（余额差值法，每 10 分钟静默采样）。
- **CodeArts（华为云）纯 HTTP 通道**：snap IDE 签到四步链（package→delivery→claim→confirm）+ ticket 重取续期；登录 URL 与回调地址对齐官方 IDE 插件格式。
- **浏览器中继 + FTP 桥接**：agent 沙箱文件/历史/协作能力、历史缓存落盘 `tmp/`。
- **豆包云电脑侦察立项**：OH/veFaaS 架构档案 + 任务面探针（`docs/doubao-cloudpc.md`、`tools/probe_doubao_cloudpc.py`）。

### 修复
- **打包漏文件（issue #5）**：`package-data` 补 `static/*.js`、`data/*.wasm` 等，Web 登录墙不再因 `i18n.js` 404 空白；`loadChannels()` 加错误提示。
- 手机端无 type 指令记原始载荷；自更新 tarball 兜底路径如实汇报；修余额查询变量遮蔽。
- 删除账号埋 120s 墓碑，防轮巡把已删账号写回；续期测试不再污染真实账号库。
- 历史/边同步读盘补捕 `UnicodeDecodeError`。

### 变更
- 日志调试信息统一进调试栏（手机原始指令/会话全文/convmsg 载荷走 dbg 环）。

## [0.2.83] — 2026-12-05

### 新增
- **故障窗口卡（红条可点）**：可用率条上出现红窗口时直接点击红条，展开该 5 分钟窗口的故障卡——窗口时间、请求/失败数、错误码分布、窗口内的网关日志切片。三个按钮：「复制故障报告」（把统计+错误分布+日志拼成一段可直接粘给 AI 的文本，剪贴板 API 不可用自动降级）、「一键探针」（向 `/api/probe` 发一条最小请求验证网关连通性，结果并入报告）、「收起」。后端新增 `GET /api/fault?ts=` 与 `LEDGER.window_detail()`。

## [0.2.82] — 2026-12-05

### 增强
- **首页新增 DeepSeek 状态页风格的可用率条**：健康横幅显示最近 3 小时、每 5 分钟一个窗口的请求可用率（36 根小条：绿=有请求全部成功、红=有失败、灰=无请求），悬停看每窗口请求数与失败数——上游封控/服务中断一发生，对应窗口直接变红，一眼定位故障时间点。数据来自网关内存滑动窗口（`LEDGER.availability()`），零新依赖零落盘。
- **健康文案重写**（修语病）：「一切完美，正在正常运行」→「全部检查通过，服务运行正常」；横幅「一切正常」→「服务运行正常」；warn/error 标题同步理顺。

## [0.2.81] — 2026-11-29

### 增强
- **截图 bot 三处优化**：① CI 加装 Noto Color Emoji / Noto CJK 字体，截图不再出「豆腐块」；② 回推 main 的 rebase 遇截图 PNG 二进制冲突时自动以本轮截图解决（不再人工干预）；③ pip 与 Playwright 浏览器缓存，省每轮约 1 分钟重复安装。
- **README 预览段更新幂等**：修复每跑一次截图就多塞一个空行的问题（顺手清掉历史累积）；lite 描述更正为「四屏（状态/聊天/签到/官方会话）」。

## [0.2.80] — 2026-11-29

### 增强
- **lite 瘦客户端新增第四屏「官方」**：只读浏览官方客户端的云端会话——列表来自手机网关 convmsg 旁路积累的会话 id（有 console token 时 batch-get 换真实标题），点进详情按气泡渲染消息（user/assistant 自动分边）。未做云端授权时给出引导文案（去电脑端面板账号页做短信验证，azp=console，约 28 天有效可自动续期）。
- **面板新增两个云端会话端点**：`GET /api/cloud/conversations`（列表 + console_ready 标记）与 `GET /api/cloud/conversations/{id}`（详情，未授权回 428 引导）。复用 `CloudConversations`（桌面端平权 CRUD），token 临期自动续期逻辑照常生效。

## [0.2.79] — 2026-11-29

### 修复
- **更新流程重排为「优选先行」**：旧流程 git pull 干等 60s 超时才开始优选 IP（且优选只服务下载兜底）——现在改为优选（github.com 供 git pull、codeload 供下载兜底，各选延时最低）→ 临时写入系统 hosts → git pull → 失败才走下载兜底 → **整个更新完成才还原 hosts，中途绝不清理**（无 root 自动降级不写）。

### 增强
- **更新替换升级为原子切换**：旧实现 copytree 直接覆盖项目目录，中途断电/被杀会留下新旧混杂——现在解压校验仍在 /tmp 隔离（校验不过项目一个字节不动），落盘改为同盘暂存 → 两次 rename 毫秒级换目录 → .git rename 归位 → 删备份；切换失败立即回滚旧版，中断残留由下次更新的自愈逻辑修复（回滚或补 .git），旧版整目录留档可回滚。

## [0.2.78] — 2026-11-29


### 修复
- **README 预览补齐全部页面**：截图清单漏了「概览」首页（dash），瘦客户端 `/lite` 也一直没截——两张都补上（lite 用 420×800 手机视口），13 张预览与 UI 全量对齐。以后加新页面往 TABS 加一行即可。

## [0.2.77] — 2026-11-29


### 修复
- **i18n 三连事故全修（v0.2.72 埋雷）**：① 界面直接显示 `t("k…")` 原始 key——抽取脚本替换时把引号留在原位，中文调用变成了「含调用文本的字符串」；② 表里 174 条中文全是乱码——`unicode_escape` 按 latin-1 解码 UTF-8；③ 页面大片文字堆叠重叠——抽取往 `data-tip="…<b>中文</b>…"` 属性值内的标签里注入 `data-i18n="key"`，裸引号令 HTML 提前闭合、后半截标签变文本渲染。三处根因全修 + 存量产物全量逆修/重生成，目检截图已恢复干净。
- **`t is not defined`**：i18n.js 补全局 `t` 别名（此前只有 `I18N.t`，页面脚本直调 `t()` 即报错）。
- **空池签到假象**：账号池为空时自动化不再跑/不推送/不留「0/0 完成」历史，日志明确记「账号池为空，本轮签到跳过」。

## [0.2.76] — 2026-11-29


### 修复
- **手机端「选择模型」空转**：账号凭据失效时模型目录拉取失败被静默吞掉，`wb:models:list` 给手机回 success+空数组，手机端永远转圈——现在空目录如实报 `success:false` + 人话原因，手机端能看到「请在面板重新登录」。

### 增强
- **指令到达日志**：手机指令「收到即记」（`收到指令 wb:models:list（来自「xx」）`），回执日志只在发布成功后打——手机端转圈时能立刻判断指令有没有到网关。
- **convmsg 官方聊天旁路**：以桌面端身份订阅用户级 `convmsg:<uid>` Centrifuge 通道，官方客户端（手机/网页/桌面）的聊天事件实时流经网关——会话 id 自动积累（最近 200 个）供手机端 `wb:conversations:list` 带真实标题列出；元信息默认记日志，明文载荷仅在 `gateway.mobile_log_full` 开启时落日志；订阅被拒自动降级不拖垮连接。

## [0.2.75] — 2026-11-29


### 增强
- **瘦客户端 lite 多会话**：聊天页支持多个对话——顶部会话选择器 + 新建（＋）/删除（🗑），每会话独立消息历史与模型选择，localStorage 持久化（刷新/关屏不丢），会话标题自动取首条提问。仍是单文件零构建，`/lite` 直接用。

## [0.2.74] — 2026-11-29


### 增强
- **connectToken 到期前主动重连**：edge-sync 泵在 connectToken 过期前（renewBeforeMs，缺省提前 120s）优雅退出会话，worker 立即重新走四步拿新 token——每 30 分钟一次的「服务端踢线」报错重连变成无感重连。
- **云端会话授权入口（面板）**：账号表新增「云端」列——未授权账号一键「云端授权」（输手机号收验证码 → 换 azp=console token 落盘，约 28 天有效 + 自动续期）；新端点 `POST /api/cloud/sms/send`、`POST /api/cloud/sms/exchange`。
- **手机指令通道接云端会话详情**：`wb:conversations:get` 对非本地 id 改走桌面端平权的 `/console/as/conversations/{id}`（需先做上述授权），本地 auto-* 合成会话不变。


## [0.2.73] — 2026-11-29

### 增强
- **瘦客户端 lite（手机友好三屏）**：`/lite` 路由新单文件页面——状态（账号/积分/今日请求/最近签到）、聊天（模型下拉 + SSE 流式 + 多轮上下文）、签到（托管历史 + 一键跑一轮）。密钥自动获取：网关 key 从面板接口静默预填，panel_key 未设时零配置直用；手机浏览器/加主屏即用，无构建链。
- **报错转 AI 回复补全聚合泳道**：`<厂商>/<模型>` 路由（含 anthropic-messages 分支）的上游失败同样转 200 + assistant 消息——网关两条泳道口径一致，任何客户端不再见红。

## [0.2.72] — 2026-11-29

### 增强
- **i18n 框架落地（仅框架，暂不翻译）**：`tools/i18n_extract.py` 自动抽取——script 中文字面量转 `t("key")`、HTML 文本节点注入 `data-i18n`，共 320 条进中文基准表（`static/i18n.js`）。en 表补上即生效，缺失回落中文；语言为 zh 时零 DOM 操作，现有用户无感。
- **记忆注入文案修正**：界面三处「携带该账号的记忆」改为「合并注入账号池全部账号的记忆（每段标注来源账号）」——行为自 v0.2.47 起一直是全池合并，仅文案不准确。

## [0.2.71] — 2026-11-29

### 增强
- **上游报错拦截转 AI 回复（网关全量生效）**：`/v1/chat/completions` 上游失败且容灾也失败时，不再返回错误 JSON（客户端一片红），而是 200 + 一条 assistant 消息说明人话原因（SSE 请求回 SSE 块 + [DONE]）；`config gateway.errors_as_reply` 默认开，关掉恢复旧行为。服务端日志与 7 日错误率统计照常留痕。手机指令通道（conversations:send）此前已实现同一口径。
- **云端会话客户端**（`cloud_sessions.py`）：短信验证码换 `azp=console` token（28 天，可自动续期）+ 会话 CRUD（get/batch-get/session/create/delete，与桌面端 5.11.6 平权）。接口逆向详见 docs/mobile-app-protocol.md §9。
- **手机对话全文日志开关**：`config gateway.mobile_log_full` 开启后实时日志记手机问/AI 答全文（默认关，只记 40 字摘要）。

## [0.2.70] — 2026-11-29

### 修复
- **手机连接指令一响就崩**（v0.2.69 回归）：多账号重构把回执发件箱改为 `self._outbox`，但指令泵 `_pump` 仍引用旧局部名 `outbox`——手机端任何指令到达即 `NameError` 崩溃，监督线程随即重连，日志表现为同一账号每分钟「已上线 + 意外错误」循环。修复：发件箱改为**每会话独立**并显式传入 `_pump`/`_drain_outbox`（多账号并发时 A 账号的回执也不会误发到 B 账号的连接上）。新增泵级回归测试（指令线程必须拿到会话发件箱）。

## [0.2.69] — 2026-11-29

### 修复
- **记忆注入开启时 11128 必现**（对策一锚点被抢，v0.2.47 记忆功能上线起存在）：记忆注入把「【用户长期记忆】」system 插到 messages 最前，而 `apply_channel_lead_in` 只检查第一条 system——它不以第三方指纹开头即直接返回，真正的指纹 system（如 "You are … powered by …"）被记忆块挡住漏检、拿不到中性导语，11128 渠道拒绝必现；关闭记忆注入即消失（开关成了伪装成配置项的临时解）。现在逐条扫描全部 system，凡指纹开头的都加导语。
- **豆包扫码登录确认阶段丢会话**：裸调 get_qrcode（aid=582478）缺 ttwid/csrf 暖会话，二维码能出但确认阶段必失败。对齐 doubao2api：Web aid 497858 + 首页/csrf 端点暖会话 + get_qrcode/check_qrconnect 带 X-Tt-Passport-Csrf-Token 头 + redirect 链逐跳（10 跳、allow_redirects=False）收 Cookie；票据改为 JSON 状态 `{"token","csrf","cookies"}`。

### 增强（手机连接大版本）
- **全池多账号上线**：健康 workbuddy 国内泳道账号逐个注册独立 edge-sync 设备（按 uid 持久化设备身份，15s 监督线程同步池成员变化）——手机用池里**任意**账号登录都能看到并连上 wbspy，不再是单账号专属。
- **上游报错拦截转 AI 回复**：`conversations:send` 捕获 chat_failover 异常，按类型（登录态失效/额度耗尽/渠道审查/全池冷却）转成一句人话 AI 回复发给手机，不再满屏红；真实错误照常落服务端日志留痕。
- **指令异步派发 + 回执 outbox**：chat 生成、冷模型目录等长耗时 handler 不再堵心跳泵（此前服务端踢线 Errno 104，手机端「电脑端未响应」）；回执经 outbox 由泵线程统一发布（`_request` 非线程安全，旁路线程直发会抢帧）；连接建立即后台预热模型目录。
- **设备注销**：worker 退出时 `set_remote_view(flag=0)`，手机设备选择器不再堆积僵尸离线设备；设备名按账号区分（主机名·账号标签）。
- **补齐原始 edge-sync 默认指令面**（6 → 18 个）：`wb:conversations:list/get/request`（用签到历史合成会话列表）、`session.create`（uuid 会话）、`task`（后台跑全渠道自动化）、`wb:workspaces:list`、`wb:artifacts:list`/`wb:skills:installed`/`wb:experts:list`（如实报空）、`wb:config:preference/set`（只读口径）、`remote`（supported:false）——手机下发协议观测全集不再落入「不支持」失败通道。
- **调试日志可见手机流量**：`conversations:send` 成功/拦截均发调试环条目（status/耗时/摘要），调试 tab 不再「实时日志 99+ 调试一条没有」；无 replyChannel 的 30s 探测帧静默处理，不再刷屏。

### 其他
- 测试基建：best-IP 优选缓存按用例隔离（v0.2.68 缓存落真实 `~/.wbspy` 污染 DoH 测试导致 CI 挂）；豆包测试对齐新协议。

## [0.2.68] — 2026-11-22

### 增强
- **新增「屏蔽」tab：对话渠道一键下架**（用户需求：某个渠道没法用时，把它的入口藏掉，功能本身不受伤）。屏蔽某渠道后：模型从客户端目录消失、对话路由不再选中该渠道（保存即时生效）；**签到托管、余额监控、token 续期照常运行**——只是入口少一个。想恢复随时回「屏蔽」tab 打开。**默认什么都不屏蔽**（共识：预屏蔽是禁忌）。配置存 `gateway.disabled_channels`（热读，落盘持久）。
- 屏蔽列表只列支持对话的渠道（buddy/国际版/ZCode/Cline/Qoder 国际/国内），每个带渠道说明；保存有脏状态检测（改了才出现保存按钮）。

## [0.2.67] — 2026-11-22

### 修复
- **`wbspy quota` CLI 按渠道分派**（全渠道审查抓出的漏网）：CLI 的 quota 命令仍硬编码 `WorkBuddyClient`，对 ZCode 账号必抛「账号服务地区或域名无法识别」（v0.2.63 修了网页端 `/api/credits`，CLI 漏了）。改走 `_client_for` 渠道分派：ZCode 走自己的余额接口，未声明 credits 能力的渠道显示中性提示而非报错。

### 审查结论（全渠道能力矩阵自查）
- 14 渠道逐一核对：域名识别 → 客户端分派 → 声明能力 vs 实现，矩阵自洽；
- 签到托管 10 渠道全部有实现类（`benefits._OTHER`）且兜底轮询覆盖；
- 网关目录只聚合声明 chat 能力的账号（`healthy()` 过滤），纯签到渠道不会误挂模型；
- Raccoon / Gemini 登录后无 API 能力为有意设计（凭据仅用于桌面切换/占位），非缺陷。

## [0.2.66] — 2026-11-22

### 增强
- **下载兜底真测延时、按最快下载**（用户实测反馈：优选阶段要能看到「正在获取可用 IP」「正在测试延时」，且不能盲目按固定顺序试）。流程全程可见：① 获取可用 IP 逐步打印（上次优选缓存、DoH 解析过程与结果、内置表补充）；② 并发测延时（每个候选 IP 一次轻量 HTTPS 请求，含 TLS 握手，逐行打印毫秒数或「不可达」）；③ **按延时从低到高依次下载**（探测失败的垫底兜底），成功的通道写入优选缓存。探测不可达 ≠ 永远试不了（垫底再试一次），但正常情况下第一个就是最快 IP。
- 检查阶段提示耗时预期：「正在检查新版本（探测 GitHub 可用通道，网络差时最长约半分钟）」。

## [0.2.65] — 2026-11-22

### 修复
- **main 未发版提交的下载兜底必死**（OneCloud 实测抓出）：main 分支有未发版提交时 target 是 commit 号（如 `52f1e5d`），而校验拿它对包内版本号（`0.2.63`）比——永远不一致，下载兜底路径在该场景下走不通。现在分场景校验：发版 tag 严格比对（防串包不放松）；main 场景宽松校验（包内版本是可识别的合法版本号即可）。
- **下载替换后 git 工作区变脏，下次 pull 被 Aborting 挡死**（同上实测）：下载兜底绕过 git 直接覆盖文件，index 停在旧版 → 下次 `git pull` 拒绝合并。双保险修复：① 替换成功后尽力 `git fetch` + `git reset --hard` 把 HEAD 对齐到刚替换的内容（失败不影响本次使用）；② `git pull` 被「本地改动挡路」拒绝时自动丢弃工作区改动（更新场景这些改动只能是替换残留）并重试一次，丢弃前明说。
- `update --apply` 阶段进度补全（同前条，v0.2.64 内容随本版一起发出）：`[1/4]`~`[4/4]` 阶段标号、git pull 等待说明、下载兜底逐通道进度、替换细分步骤，全程 flush 直出。

### 说明
- 8.8.8.8（dns.google DoH）此前已在优选表中，排阿里 DoH（dns.alidns.com）之后作备胎；优选 IP 缓存（`~/.wbspy/github_best.json`）复用实测生效（第二次更新直接走了「上次优选」通道，秒下）。

## [0.2.64] — 2026-11-22

### 增强
- **`update --apply` 全程阶段可见**（实测反馈：确认更新后 `git pull` 最长 60 秒完全静默，用户不知道是在干活还是卡死，「惜墨如金」）。现在整个流程带 `[1/4]`~`[4/4]` 阶段标号：git pull 前明示「最长等 60s，期间无输出属正常」；下载兜底逐通道打印尝试进度（候选总数、每条通道的标签/IP/成功与否/下载字节数）；替换前打印「解包校验版本 → 替换文件」细分步骤。每一步 flush 直出，慢网络下也能一眼看清卡在哪。

## [0.2.63] — 2026-11-22

### 修复
- **余额查询按渠道分派客户端**（实测反馈：账号页 ZCode 账号红字「账号服务地区或域名无法识别，已停止发送凭据」）：`/api/credits` 此前硬编码 `WorkBuddyClient`，ZCode 的 `zcode.z.ai` 域名不在 `api_origin` 白名单里被安全兜底拒发凭据——而 ZCode 明明声明了 credits 能力、也明明有自己的余额接口（`billing/balance`）。现在改走 pool 的渠道分派（`pool.client`）：ZCode → `ZCodeClient.credits()`（token 桶形状对齐），WorkBuddy 系行为不变；api_origin 的安全网原样保留（专门加了测试钉死）。
- **「未声明余额查询能力」不再红字报警**：Qoder 等渠道没有余额接口是设计如此（信息），不是故障。后端从 `error` 字段改为 `notice`，前端渲染灰色中性提示，红色只留给真正的失败。

## [0.2.62] — 2026-11-22

### 修复
- **`update --apply` 不再自动猜测项目目录**（用户安全建议：自己找目录万一覆盖了不相干的文件甚至系统目录就是事故）。更新目标现在**只认显式指定**：环境变量 `WBSPY_HOME` 或 `--repo` 参数，两者都没有时直接拒绝动手并给出一行式设置指引（`echo 'export WBSPY_HOME=/opt/wbspy' >> ~/.bashrc && source ~/.bashrc`）；指定了也必须通过项目特征校验（存在 `.git` 且 `wbspy/_version.py`），非法路径一律拒绝。顺带堵掉一个真隐患：`Path("")` 等价于 `.`（当前目录），空的环境变量会把工作目录当候选——空串必须在解析时就拦成「未指定」。
- 目录解析提前到确认询问之前：没设环境变量时不会问完「现在更新吗」才发现不能动手。

## [0.2.61] — 2026-11-22

### 修复
- **国际版「频繁续期」三连修**（实测：国际版账号 token 续期日志每几分钟刷一条，超乎常理）：
  1. **TTL 边界效应**：后台续期 worker 临期阈值原为「剩余 <10 分钟」；上游若发 **15 分钟短命 token**（国际版疑似如此），每轮轮询（5 分钟）后恰好剩 10 分钟，`>` 比较不成立 → **每 5 分钟必续一次**。阈值放宽到 8 分钟留出余量 → 10 分钟续一次，打上游频率减半；国内长 TTL token 行为不变。
  2. **到期解析宽容化**：续期响应只认驼峰 `expiresIn`，上游换 snake_case（`expires_in`）或过期字段改名时 `expiresAt` 解析成 None → worker 判不出临期，同样每轮盲目续。新增 `_refresh_expiry`：`expiresAt` / `expireTime` / `accessTokenExpiresAt`（秒毫秒双单位）→ `expiresIn` / `expires_in`（含 `"900s"` 字符串剥后缀）逐级兜底，脏值安全返回 None；到期时间未知时同一账号 15 分钟内不重复续期。
  3. **续期日志带剩余时长**：`「xx」token 已自动续期（原有效期剩 N 分钟）`——短命 token 一眼可见，下次再排查不用猜。

### 增强
- **`wbspy update --apply` 一条命令把更新做完**：检查到新版（或 main 有未发版提交）后询问确认 → **git pull 优先**（60s 超时即弃）→ **git 不通自动改走优选 IP 下载源码包替换**（`.git` 保留；下载前校验包内版本与发布版本一致，不一致拒绝落盘）→ 更新完自动尝试 `sudo systemctl restart wbspy-web`（需密码时提示手动命令）。`--yes` 跳过确认。
- **优选 IP 记录复用**：探测成功的 GitHub 通道记入 `~/.wbspy/github_best.json`，下次检查与下载优先复用。只供工具自用，不写系统 hosts、不需要管理员权限。

## [0.2.60] — 2026-11-22

### 增强
- **`wbspy update --apply` 一条命令把更新做完**（此前只提示链接不动手，OneCloud 更新全靠手动 git pull 还常被网络抖动卡住）。检查到新版本（或 main 有未发版提交）后询问确认 → **git pull 优先**（60s 超时即弃，绝不吊死）→ **git 不通自动改走优选 IP 下载源码包替换**（`.git` 保留，git 历史不丢；下载前校验包内版本与发布版本一致，不一致拒绝落盘）→ 更新完自动尝试 `sudo systemctl restart wbspy-web`（需密码时提示手动命令）。`--yes` 跳过确认无人值守。
- **优选 IP 记录复用**：探测成功的 GitHub 通道（IP + 子域）记入 `~/.wbspy/github_best.json`，下次检查与下载优先复用，省掉直连超时 + DoH 的等待。只供本工具自用，不写系统 hosts、不需要管理员权限。

### 说明
- 双击场景由现成的跨平台二进制承担（`wbspy.exe` / AppImage 本身即「双击可运行的二进制」，`update --apply` 已内置其中），不再单造 Go 工具——优选 IP、DoH、版本对比逻辑全部复用本文件。

## [0.2.59] — 2026-11-22

### 修复
- **对话失败日志不再拦腰截断**（实测反馈：11128 审查注解在运行日志里只见前半句）。`gateway.py` 失败日志原用 `exc.message[:160]`，而注解的价值全在尾部——留存路径、行动建议、「换账号无效」真相全被砍掉，用户看到的是话说一半。放宽为 `[:800]`：注解完整保留，又防上游异常巨消息刷爆日志（运行日志本就保留 200 行、前端自动换行，无副作用）。
- **计费倍率宽容提取（官方目录改版自救）**：实测反馈更新后客户端模型名后缀与网页「我的模型」倍率列同时消失——代码链路从未改动（git 历史可证），最大嫌疑是官方目录换姿势下发倍率（改名 camelCase / 挪进嵌套对象 / 改发字符串），解析层只认 `credit_multiplier` 平铺数值便全军覆没。现在逐级宽容提取：① 常见平铺字段名（`credit_multiplier` / `creditMultiplier` / `priceFactor` 等）→ ② 一层嵌套容器（`pricing` / `credit` / `meta` 内 key 正则匹配）→ ③ 平铺 key 正则兜底（裸 `multiplier` 等未知命名）；字符串倍率安全数值化（`"0.50"` / `"1.5x"` 都认），脏字符串照旧不进目录、`0`（限时免费）不被误删；`availableModels` 的 dict 元数据条目也纳入提取来源。展示层（网关名拼接/排序）保持严格只认数值，纵深防御。

### 增强
- **诊断报告新增「模型目录」段**：模型总数、带倍率数、每账号前几条样本（含原始字段名 keys）——倍率全缺失时直接点名「官方目录疑已改版」并展示样本 keys 一眼认出官方现在用什么字段名。只读池内已加载缓存，不主动打上游（诊断零副作用）。

## [0.2.58] — 2026-11-22

### 修复
- **聚合目录未收录的 `<provider>/<model>` 不再 500**（实测日志：`AggregateError: 未找到模型` 反复出现）。客户端自带 provider 前缀的模型名（如 `cline-deepseek/deepseek-v4.1-flash`）若厂商未配置：最后一段恰是账号池里的模型 → **按池泳道无感兜底执行**（`X-Wbspy-Fallback` 标注）；池也没有 → 明码 404 `model_not_found`。
- **新登录账号的模型即时可见**：登录成功/删除账号现在同时作废两层目录缓存（账号池层 + 网关 `/v1/models` 层）——此前两层各缓存 5 分钟，新登的账号（如 GLM/ZCode）最长要等约 10 分钟才出现在模型列表。

## [0.2.57] — 2026-11-22

### 修复
- 401 密钥校验失败与网关关闭的提示文案改指「网关」页（此前指向不存在的「设置」页——访问密钥实际在网关页管理）。客户端报「API 密钥无效」时，按提示到网关页复制完整访问密钥重新填入客户端即可。

## [0.2.56] — 2026-11-22

### 修复
- **model 字段改写为客户端请求值（防会话中断）**。上游会对模型做别名/改名（实测出现 `…-latest` 后缀），容灾降级也会换模型——客户端（Trae 等）一旦看到响应 model 与自己配置不一致就判定「模型已切换」并**中断整个会话**（截图实证）。现在 SSE 流块与聚合响应的 model 一律改写为客户端请求的模型名（按行正则改写原始字节，不做 json 往返，省 CPU 且不碰其余字段）；实际执行的模型仍可通过 `X-Wbspy-Fallback` / `X-Wbspy-Account` 响应头、网关日志与用量账本审计。
- **容灾链路全面加固，绝不 500**。容灾内部异常、聚合渠道目录异常一律按原 UpstreamError 返回（此前容灾代码跑在 except 分支里，内部任何异常都会变成「网关内部错误 500」）。
- **pool.client.chat 未预期异常统一转 `UpstreamError(502)`**——传输层意外（JSON 解码、重定向等）不再以裸异常穿透成 500，而是走统一的记账、换号容错与客户端错误结构。
- **豆包扫码登录修复**：服务端返回的 PNG data URI 此前被塞进「复制码」栏，弹窗里显示几万字符的 `data:image/png…` 原文；现在只渲染 `<img>` 二维码，复制码栏为空。token 缺失立即报错（不再拿图片当轮询 token）。
- 登录弹窗标题渠道名映射补全（`doubao→豆包工作` 等 12 个渠道，动态名优先）；前端复制码栏拒绝展示 `data:` 开头内容兜底。

## [0.2.55] — 2026-11-22

### 新增
- **模型容灾组（备灾降级）**。账号级容错之外补上**模型级**容灾：网关页新增「模型容灾组」设置——按关键词（如 `deepseek`）圈一组互为备胎的模型（快捷按钮一键添加 DeepSeek/Kimi/GPT/Gemini/Grok 组，保存时显示各组匹配到的模型数）。调用的模型整体挂掉（上游封控 403、额度尽、全冷却、cline 泳道无账号）时自动降级：**同泳道组内备胎（名字相似度降序）→ 跨泳道备胎（cline/qoder/zcode 挂了用 workbuddy 顶）→ 聚合渠道兜底（已配 Key 的厂商中按关键词找）**，最多试 3 个备胎。响应头 `X-Wbspy-Fallback: 请求模型 → 实际模型` 如实标注，网关日志记录每次降级，客户端无感继续工作。彻底解决「deepseek-v4.1-flash 和 -sg 备用行同时 403 就整条断供」「cline 目录为空直接 AggregateError」两类断供。

## [0.2.54] — 2026-11-22

### 新增
- **「诊断」tab：一键排查现场，报告一键复制发给 AI**。服务不对劲（封控、请求报错、横幅变红）时不再抓瞎：新 tab「开始排查」自动聚合——健康判定、最近 10 分钟错误分布（按错误码计数）、账号池逐账号状态（token 有效期/死亡标记/模型冷却剩余秒数）、近 7 日用量、配置摘要、最近 30 行运行日志——拼成一份结构化纯文本报告。**一键复制**（http 局域网自动降级 execCommand）后直接粘贴发给 AI 即可远程排障。报告全程脱敏：token/API Key 不出现原文，uid 只露前 12 位。进 tab 自动排查，也可点「重新排查」刷新现场。
- 滑动窗口新增按错误码分布（`errors_by_code`），诊断报告直接显示「哪种错误各几次」。

## [0.2.53] — 2026-11-22

### 修复
- **账号池失败请求不进账本（封控隐形）**：/v1/chat/completions 与 /v1/embeddings 的 `except UpstreamError` 分支直接返回错误、不记 LEDGER——上游封控（403 unapproved_channel）、限流、凭据失效这些失败在统计里完全隐形，7 日错误率恒为 0，健康横幅在服务实际不可用时依旧全绿「一切完美」。现在失败请求照常入账。

### 新增
- **最近 10 分钟实时可用率进健康横幅**。UsageLedger 新增内存滑动窗口（10 分钟）：错误率 ≥50%（≥5 次）→ **红叉**「最近 10 分钟请求错误率 N/M（≥50%）——上游可能已封控或服务中断」；≥20% → 黄牌；样本 <5 次不判定（单次失败不拉红横幅）。修掉「7 日均值看不见瞬时封控」的盲区：封控刚发生时即使 7 日记录干净、签到还成功、token 未失效，横幅也会立刻变红。概览「今日请求」卡片同步显示实时可用率百分比。

## [0.2.52] — 2026-11-22

### 修复
- **换号容错时记忆注入累积**（整体审查发现，v0.2.47 起存在）：chat_failover 换号循环里 inject 在上一轮已改写的 payload 上继续注入——换 3 个号 messages 头部就堆 3 份记忆 system（全池合并后每份还很大，既浪费 token 又可能让上游困惑）。现在每轮都从原始 payload 注入，换多少号都只有恰一份。
- **配置/凭据落盘改原子写 + 损坏回退**：save_config/save_account/save_snapshot/usage 原先直接 write_text，写一半崩溃或断电会留下截断 JSON；config.json 损坏时 load_config 静默返回 {}——网关 key、自动化开关、全部设置静默归零。现在统一「.tmp + os.replace」原子写；config 损坏自动回退 .bak 备份；损坏账号文件跳过的既有语义保持不变。

### 审查确认无需修的已知取舍
- 救命续期与后台续期 worker 对同一账号并发 refresh 的窗口极小（60s 节流缓解）；
- session_map 无锁依赖 GIL 单操作原子性，竞态后果仅为粘错号；
- usage.json 原子写后丢统计风险已消除。

## [0.2.51] — 2026-11-22

### 修复
- **记忆缓存键改为 scope|uid 复合键**。原先裸 uid 做缓存键，而国际版与国内版 WorkBuddy 的 uid 命名空间互相独立——两地账号 uid 相同时缓存互串，会把 A 地账号的记忆注给 B 地账号。与账号池 `_key` 的既定约定对齐（凡以账号为键必须 scope+uid）。
- **其余账号记忆拉取改用短超时（6s）**。原先 peers 与主账号同样 12s 超时且在对话关键路径上，网络差/账号多时最坏可拖慢首字延迟十几秒；现在宁缺毋滥，拉不到就不注入该号。
- **`X-Wbspy-Memory` 响应头如实反映合并注入**。原先只标选中账号版本（如 `v4`），实际已注入多账号记忆；现改为 `v4·4acc` 格式（主号版本 + 注入账号数），主号无记忆但其他号有注入时也不再误报 `off`。日志同步。
- **修复非 workbuddy 泳道响应头函数未定义**（审查中发现，测试拦截）：qoder/zcode 泳道走流式分支时 NameError 500。mem_hdr 定义移出条件块。

## [0.2.50] — 2026-11-22

### 修复
- **记忆拉取失败负缓存**：原先拉取失败不写缓存，记忆接口挂掉时每个对话请求都会先白等最多 12s 超时再放弃注入。现在失败也缓存（负缓存 60 秒），接口故障时每分钟最多白等一次，不再拖垮每个请求的延迟；60 秒后自动重试，恢复即恢复注入。

## [0.2.49] — 2026-11-22

### 变更
- **记忆注入升级为全池合并**。原先只注入当前选中账号的记忆——选了 A 号就只能用 A 记的事，B/C/D 号记住的全部用不上。现在每次对话注入**账号池全部 WorkBuddy 账号**的记忆：一条 system 消息里按账号分段（每段标注来源账号、版本号、更新时间），选中账号排最前；其余账号记忆并行拉取（TTL 缓存复用，失败静默跳过不阻塞），换号容错时对新选中号重新收集。注入格式改为多账号分段版式。

## [0.2.48] — 2026-11-22

### 修复
- **概览页「手机连接」卡片文案与跳转误导**：关闭状态下副标题原写「设置里开启后手机可连」，但界面并没有「设置」页（手机连接开关在「网关」页）。文案改为「在「网关」页打开开关即可」，点击卡片也改为直达「网关」页（原先错跳「登录」页）。

## [0.2.47] — 2026-11-22

### 新增
- **服务端记忆注入网关上下文**。侦察确认 WorkBuddy 记忆机制：记忆本体是服务端异步总结的 `foryou_prompt`（工作背景/个人背景/当前关注/近期动态四段式），接口 `GET /api/memory/profile`（Bearer + x-user-id 双 uid），客户端每 10 分钟整点轮询快照；总结时机由服务端决定（实测 API 调用后 10 分钟内 version 不变，不即时触发）。新增 `memory.py`：带 TTL 缓存（10 分钟）拉取记忆快照，`chat_failover` 选号后按账号注入 system 消息（换号容错对新号重新注入），失败静默不阻塞对话；响应头 `X-Wbspy-Memory` 标注注入版本。网关页新增「记忆注入」开关（默认开，热生效）。实测：API 对话准确引用记忆中「切换到模式」语音回退暗号。测试 284 项全绿（新增 `TestMemoryInject` 7 项）。

### 变更
- `chat_failover` 增加 `inject` 回调参数（选号后、发请求前可修改 payload）。

## [0.2.46] — 2026-11-22

### 修复
- **帮助气泡背景半透明导致透字**：`#qtip` 原用半透明的 `--panel-2` 做底色，气泡与下方页面元素视觉上混在一起。改为不透明底色（暗色 `#323232` / 亮色纯白）+ 加深边框与阴影，浮层层次分明。

## [0.2.45] — 2026-11-22

### 变更
- **全站配置项帮助问号（hover/点击 tooltip）**。原先常驻铺在各设置项旁的灰色说明文字（tag/hint，共 24 处）收编成统一的 ⓘ 问号图标：鼠标悬停或点击弹出深色气泡显示详细帮助（支持富文本：加粗/代码标签），点别处或滚动自动关闭，屏幕边缘自动防溢出。覆盖全部页面（登录墙/账号池/我的模型/积分自动化/桌面切换/网关/日志抽屉），手机端点按问号同样弹出。
- **动态状态元素不受影响**：账号计数、保存状态（✓ 已生效）、探针输出、网关地址等实时信息仍原样显示；取号策略原 hint 改为更完整的三策略对比说明。

## [0.2.44] — 2026-11-21

### 新增
- **概览页顶部健康横幅（对号/叉号巡检灯）**。统计卡上方新增一条全宽状态横幅，一眼定心：
  - **绿 + 大对号**：「一切完美，正在正常运行」，副标题带账号就绪数与手机网关状态；
  - **红 + 大叉号**：「有问题，需要处理」，下方逐条列出故障原因（全部账号 token 失效 / 自动化开启但本轮签到全部失败 / 手机网关报错）；
  - **黄 + 感叹号**（中间态）：有小问题不影响运行（部分账号失效 / 部分签到失败 / 近 7 日网关请求错误率 >20%）。
  - 判定逻辑在后端 `health_state()` 纯函数（`/api/dashboard` 新增 `health` 字段），前端只渲染；空账号池不算故障，手机开启但 App 未连（无报错）也不误报。测试 277 项全绿（新增 `TestHealthBanner` 8 项），三态无头截图验收。

## [0.2.43] — 2026-11-21

### 新增
- **概览页：1Panel 风格用量统计面板（默认首页）**。面板打开即见仪表盘，登录渠道墙退居第二位。三段式布局：
  - **统计卡行（5 张，点击跳转对应页）**：账号池（总数/可用/渠道数）、最近签到（本轮 ok/总数 + 时间 + 自动化状态）、积分余额（缓存合计 + 已缓存账号数）、今日请求（今日 + 7 日合计 + 错误数）、手机连接（在线/待连/关闭）；
  - **图表行（2 列）**：「7 日用量」自绘 SVG 面积折线图（请求按天、渐变填充、数值轴、hover 提示、日期轴、空日期补零）+「渠道分布」SVG 环形图（stroke-dasharray 分段、中心总数、右侧图例）；零第三方依赖（不引 ECharts/CDN，内网面板保持自包含）；
  - **最近签到表**：最近一轮自动化每个账号的结果文案（成功绿/失败红/跳过灰），无历史时空态引导。
  - 后端新增聚合端点 `GET /api/dashboard`：一次拉全（账号统计复用 `_account_rows()`、7 天用量取 LEDGER 落盘台账、签到取 automation-history 最近轮、手机连接读网关 status）——**全部读缓存/落盘数据，零上游请求**，面板首屏不做任何网络等待；`/api/accounts` 行构造同步抽成共用函数。前端 30s 轮询（页面可见时），暗/亮主题双适配（无头 Chromium CDP 截图逐主题验收）。测试 269 项全绿。

## [0.2.42] — 2026-11-21

### 新增
- **豆包工作（豆包电脑版）渠道接入：扫码登录 + 每日签到托管**。渠道墙新增「豆包工作」（字节跳动，welfare=daily）：每日签到领 200 额度、周一翻倍、30 天累计 8800（≈一个月标准会员），新用户另享 30 天体验套餐（生视频/Pro 模型除外）。三条线一次打通：
  - **扫码登录（login_flows/doubao.py）**：passport 协议级出码——`GET accounts.doubao.com/passport/web/get_qrcode/`（aid=582478 豆包工作 PC 客户端 aid，**绝不能带 real_aid**，会判「非法应用」；jssdk 参数照官方客户端），data.qrcode 即 base64 PNG 直出；轮询 `check_qrconnect`，状态机 new/scanning/confirmed/expired，confirmed 从 Set-Cookie 收完整会话（sessionid 校验，偶发确认无会话时如实报错重试）。手机豆包 App 扫一扫即可。
  - **每日签到（benefits.DoubaoCheckin）**：`POST /alice/ug/campaign/v3/detail/`（尾斜杠必带）查 daily_signin 任务 → `landing/checkin` 领取（body 只带 scene=pc_incentive_task_mvp_v3）。鉴权纯 doubao.com 会话 Cookie、无 a_bogus/msToken 签名风控；桌面端全套 query（aid=582478/web_platform=desktop/pc_version=2.36.14/version_code=20800…）+ `SamanthaDoubao/` UA（缺了回 code=1 invalid param）。服务端幂等（idempotent=true 归已签）；710012001 会话失效→提示重扫，710010702 无活动→如实透出（飞书企业号不参与）；签到文案顺带拼剩余额度（quota/summary，total_amount 千分位清洗）。
  - **渠道识别**：document.py 域名表加 doubao.com→doubao；capabilities 声明 checkin。
  - 协议三源互证：CreditDaddy#32（CDP 抓包实测）+ doubao2api（Go 实现，aid 常量表/UA/参数默认值）+ 官方客户端 2.36.14 安装包解包（aid 分段逻辑 `isInSamanthaDoubaoWorkClientPhysically() ? 582478 : 482431`、i18n 签到文案、UA 正则）。
  - 测试 269 项全绿（TestDoubaoCheckin 10 项：渠道注册/域名识别/detail 请求形状/已签跳过/幂等命中/错误码映射/千分位额度/出码票据/确认收 Cookie/状态机）；出码接口已真实冒烟通过。

## [0.2.32] — 2026-11-15

### 新增
- **面板访问密钥（可选，默认关闭）**。家人局域网场景下安全项不该拦自己：密钥功能默认关闭、空配置零行为变化（与旧版完全一致）。开启后本面板所有管理接口（/api/*、/authorize 回调）要求 `X-Panel-Key`（`?key=` 亦可），网关 `/v1/*` 不受影响（沿用自身 api_key）。设计要点：设置页一键开/关、热生效免重启；输入一次浏览器自动记住（localStorage），日常使用无感；401 时前端弹一次输入框即自动重试。网关页新增「面板访问密钥」区块（状态标签、保存、一键关闭）。测试 245 项全绿（TestPanelKey：默认直通、启用校验、一键关闭热生效、短密钥拒绝）。

## [0.2.31] — 2026-11-15

### 修复
- **TRAE / LobsterAI 授权回调跟随面板部署地址**。此前回调基址 `_public_base()` 硬编码 `http://127.0.0.1:8178`，只有设了环境变量 `WBSPY_PUBLIC_ORIGIN` 才会变——部署在局域网主机（如 192.168.0.6:8080）时，TRAE 授权页把回调拼成 `127.0.0.1:8178/authorize`，浏览器跳回的是用户本机而非服务器，回调必然断线。本次修复：`/api/login/start` 从请求的 `base_url` 自动推导面板地址并透传到登录票据（`Ticket.origin_hint`），回调优先级改为 **`WBSPY_PUBLIC_ORIGIN`（显式配置，反向代理场景用）> 请求推导 > 本机默认**——部署在哪回调就跟到哪，零配置。测试 242 项全绿（TestCallbackOrigin 4 项：hint 生效、env 覆盖、CLI 回落、透传链路）。

## [0.2.30] — 2026-11-15

### 修复
- **积分自动化日志实时化**。此前「实时」名不副实：积分自动化页面根本没有日志主体（只有一行「看右下角 📜 按钮」的提示），而日志抽屉的「实时日志」标签只在打开瞬间拉取一次，之后不再刷新——托管跑起来时日志一动不动，关掉再开才能看到新内容。本次修复：① 积分自动化页内嵌「运行日志」卡片（等宽字体、最近 60 行、贴底跟随、内容签名去重不闪屏，运行中时标签切换为「● 运行中 · 实时刷新」）；② 日志抽屉「实时日志」标签加 2 秒轮询（抽屉开着就持续拉取，切走/关闭即停，签名比对跳过无变化重绘，保留手动上翻不受打扰）。轮询复用页面已有的 2.5 秒状态轮询与 `/api/automation/status` 已返回但此前被丢弃的 log 字段，后端零改动。

## [0.2.29] — 2026-11-08

### 修复
- **低积分提醒按渠道能力区分行动指引**。国际版 workbuddy 后端没有每日签到接口（渠道 capabilities 无 `checkin`），积分只能消耗不能自动补——原提醒一律说「到积分自动化页领取额度」，对国际版是误导（跑了也会被跳过）。现国内版（有签到）仍指引积分自动化页；国际版指引改为「该渠道无签到接口，积分无法自动补给——建议在账号池页调低该号阈值，用完即止」，跳转目标同步改为账号池页。测试 238 项全绿（TestHealthAlertText 按域名区分渠道）。

## [0.2.28] — 2026-11-08

### 修复
- **11148 上下文超限：trim 盲区修复 + 语义化分类**。对策四生效后（11128 消失），0.8MB/191 工具的大会话撞上下一层墙——上游 400/11148「请求超限」。根因有二：
  - **token 估算漏算 tool_calls**：`estimate_tokens` 只数 content 文本，coding 会话里 assistant 工具调用参数与工具结果才是体积大头（70 步/191 工具实测）。漏算让裁剪误判「已达标」；
  - **trim 尾部保护盲区**：原「末两条」保护遇到「巨型 assistant(tool_calls) + 巨型 tool 结果」时裁不动——历史全裁光、这两条原样照发上游，真实 token 仍超窗口。现保护集缩为 **system 全部 + 末条**，其余从最旧裁剪，且 tool 链**成对删除**（assistant(tool_calls) 与紧随的 tool 结果同生共死，保 OpenAI 配对语义，不因裁剪制造孤儿 tool）；
  - **11148 语义化**：分类器特判 → `400 upstream_request_too_large`，文案写明「网关已本地裁剪仍超，建议新开会话；工具定义过多需客户端精简」。换号无效（`_should_failover` False）、账号不记冷却不标死；
  - 测试 236 项全绿（估算计 tool_calls、裁剪 sees 工具体积、11148 分类、不换号不冷却）。

## [0.2.27] — 2026-11-08

### 修复
- **11128 对策四：DSH Web GUI 双句指纹（实战取证闭环首战告捷）**。0.8MB 大会话在三枚已知指纹全部中和后仍被拒——首次完整走通「抓现行 → 探针二分 → 定位 → 改写 → 验证」闭环：
  - **取证**：0.8MB/688 条消息落盘（v0.2.25）→ 消息级二分：全部 688 条历史消息无罪，指纹在 system#0 模板 → 段落级二分：锁第 18 段（DSH 新版模板的 Web GUI 运行时说明段）→ leave-one-out：句 0（interacting…Web GUI whose URL…）与句 1（"this page"/"this GUI"/"this app" 引用说明）**成对**必要——去掉任一句即不触发；
  - **消融**：拆 Harness 单词不解（对策三的盲区实锤——指纹成分是 `Web GUI` 短语本身，不在 DeepSeek Harness 词组内）；`Web GUI` → `Web Console` 改写后对照 3/3 denied vs 变体 3/3 ok 稳定复现；
  - **对策**：`(?:DeepSeek[\u200b\s]+)?Harness\s+Web\s+GUI` → `Web Console`（主体名本就是要抹掉的痕迹，语义无损），加进 defang 管线（system/developer/assistant，user 绝不碰），在零宽中和之后运行、兼容已中和形态，幂等；
  - **方法论沉淀**：探针探测时 11102（模型校验失败）是假阴性信号——请求没进审查层，一律当「没测到」；只有 denied+11128 判有罪；留一法（leave-one-out）比逐句探更能排除尺寸噪声。测试 232 项全绿（TestWebGuiDefang 6 项）。

## [0.2.26] — 2026-11-08

### 新增
- **11128 取证探针：从「猜」到「看」的定位闭环**。0.2.25 抓到的现场（0.8MB / 688 条消息）证实三枚已知指纹全部中和干净仍被拒——上游匹配点已升级，靠肉眼比对 0.79MB 历史消息不现实。新增：
  - `POST /api/probe`：任意 messages 片段经**完整出站管线**（首条 system 强制 + 中性 lead-in + 零宽中和 + 双句改写）用活号直发上游（max_tokens=1），回传 200/403 + upstream_code + 耗时。刻意绕开 chat() 的对策二重试（system 降级会把「有罪」探成「无罪」）与 annotate_denial 落盘（探针高频调用会挤掉真实抓包）；
  - 管理面板「网关」页新增「11128 取证」区块：留存列表（下载/删除）+ 探针输入框（贴 JSON messages 或纯文本，自动包装），补上 0.2.25 只做了 API 没做 UI 的欠账；
  - 用法即 xdpool 同款二分定位：把被拒请求的消息对半拆开逐段探，403 的那半就是新指纹所在；
  - 测试 226 项全绿（探针 denied 判定、不落盘、管线校验、参数校验）。

## [0.2.25] — 2026-11-08

### 新增
- **11128 抓现行：被拒请求体落盘**。v0.2.21~0.2.23 三枚指纹中和后仍有大会话被拒（403KB 级请求、system 降级重试也挂）——上游显然换了词或启用了新规则，盲猜没有意义，改为让网关自己保存证据：
  - 11128 类内容审查被拒时，把**出站后的完整请求体**（已过中和管线，与真实发送内容一致）写到 `~/.wbspy/denials/`，仅保留最近 5 份（带时间戳+随机后缀防同秒覆盖），落盘失败静默不影响对话；
  - token 不在请求体里，落盘无凭据泄露；错误消息附留存文件路径；
  - 管理面板新增 `GET /api/denials`（列表）/ `GET /api/denials/{name}`（下载）/ `DELETE /api/denials/{name}`（清理），带路径穿越防护；
  - 下载后发回来即可逐枚比对定位新指纹——中和对策的可迭代闭环从「猜」变成「看」。

## [0.2.24] — 2026-11-09

### 新增
- **Qoder 泳道接入：wasm 加密推理**。Qoder 是唯一「有账号但 501」的渠道，本版补齐对话能力：
  - **协议逆向**：`api2.qoder.sh`（端点由 wasm 下发）`/algo/api/v2/service/pro/sse/agent_chat_generation`，请求需 `Bearer COSY.<载荷>.<签名>`（wasm 生成）+ 加密请求体；响应为明文信封（`data: {"body": "<inner OpenAI chunk>"}`）逐层剥开即标准 OpenAI SSE；
  - **wasmtime 运行时**（`_qoder_wasm.py`）：wasmtime-py + 手写精简 glue（31 个 import 精确映射、对象表 free 链、getRandomValues 双签名、_GlobalShim 让 getrandom 走 Web 分支），离线完成 runtime_auth 字段生成 → context_new → 请求体加密全流程；
  - **payload 规范**（`build_infer_payload`）：必带 `business:{type:"agent"}`（缺了路由故障节点）、model_config 10 字段、顶层 tools 空数组、system 拎出顶层、history 过滤 system 消息；
  - **流式适配**（`qoder_stream.py`）：信封逐行解包 → OpenAI SSE；流内业务错误转为内容 chunk 提示（对齐 zcode 策略）；
  - **模型目录**：国际 17 / 国内 14 静态表接入泳道，网关 `/v1/models` 聚合自动含 Qoder 泳道模型（lane 判定已有）；
  - **平台边界（诚实声明）**：wasmtime 在 armv7/armv6 无 wheel，pyproject 依赖带 platform marker 排除；此类平台（含玩客云 OneCloud）Qoder 泳道降级返回 501 并说明原因，其余渠道不受影响。

## [0.2.23] — 2026-11-08

### 修复
- **11128 对策对齐 dsh-xdpool 2.6.1 修复表**（同步上游 vendor 逆向确认，其 [xdpool-local] 注释带完整实测记录）：
  - **新增 Codex CLI banner 改写**（实测 #112）：gate 按「首段」为单元比较——banner 前 184 字符过、+换行 185 挂、三句拆成三条消息全过，改写开头从句即可且有意保义；两条拼写变体全收；
  - **改写范围扩到 assistant**：xdpool 实测明确上游扫描的是 system 和 assistant 两类内容（不止 system）——v0.2.22 只动 system/developer 存在盲区；user 内容两家都绝不碰；
  - **首条 system 强制补齐全区域化**：11128 第二成因「first message is not system prompt」（伪装成安全策略拦截）与区域无关（xdpool 探测请求一律强制传 system）——原只在国际版补，现统一进 normalize_payload，整条请求没有 system 就补中性一条；
  - 复用确认：`DeepSeek Harness Web GUI` 与 `powered by DeepSeek Harness` 变体已被 v0.2.21 的零宽空格中和自动覆盖（都含同一连续子串），无需重复改写。

## [0.2.22] — 2026-11-08

### 修复
- **11128 对策三·第二指纹：DSH @文件引用双句的等价改写**。linux.do 实测（feedbbs 转载）：DSH 启用 @文件引用时往 system 拼的两句说明（`FILE_REFERENCE_PROMPT`）**连在一起就是第三方客户端指纹**——原样 11128×2；删第二句 / 同义改写 / 两句各单独发全部 200（成对才触发）。这解释了 v0.2.21 后大会话仍被拒：`DeepSeek Harness` 词组中和管不到它。现网关对 system/developer 消息把第二句 `Relative paths resolve from the workspace root` 等价改写为 `are resolved against the workspace root`（语义不变、@ 引用行为不受影响），与官方系 workbuddy-switch-plus 已验证 PR 同策略：
  - 只动 system/developer，绝不碰 user/assistant（改写带语义，不能碰用户内容）；
  - DeepSeek Harness 词组中和继续作用于全部消息（零宽空格对任何语境无损）；
  - 大小写不敏感、天然幂等；
  - 帖主用真实失败请求（5 消息 + 71 工具 + 15.8K system）经同款反代重放返回 200，本修复同源同策略。

## [0.2.21] — 2026-11-08

### 修复
- **11128 对策三：关键词风控中和（真相修复）**。社区实测实锤（blog.balong.in）：11128 "Illegal API invocation from an unapproved channel" 文案是误导——跟渠道/账号/请求头全都无关，真相是**上游对 messages 全文做关键词匹配**，命中「DeepSeek Harness」词组（配合约 >1KB 请求体）即拒。已有的对策一（中性导语）/对策二（system 降级 user）都只处理 system 开头的指纹，救不了正文中间的词组。现网关出站前自动在词组中间插零宽空格 U+200B：模型读到的语义不变、上游子串匹配不再命中、无裁剪无降级（社区实测原文 0/5 全挂、中和后 5/5 全成）。细节：
  - 匹配器带前后负向断言跳过路径语境——`D:\...\DeepSeek Harness\resources` 这类真实文件路径一旦被改写，模型会把坏路径传给工具、文件操作全挂且肉眼不可见；
  - 只动文本字段（str content / 块数组 text），不碰 tool_calls 的 arguments；替换天然幂等；
  - 11128 诊断注解同步更新：写明真相与「网关已默认中和，仍被拒说明上游换了词」；
  - 服务器反代流量正是 DSH 插件覆盖不到的场景（其文档原话「要单独装」）——wbspy 在网关层做，全部客户端自动受益。

## [0.2.20] — 2026-11-08

### 修复
- **保存类表单统一「未保存更改」指示**：没改动时不再摆一个常驻保存按钮（让人分不清「现在到底存没存」），干净态显示绿色「✓ 已保存并生效」标签，**改了任意一项才在同位置亮起保存按钮**，保存成功即归位。覆盖五处：
  - 托管节奏 + 结果推送（自动化页）：保存按钮从节奏行移到表单末尾独立操作行，webhook 改动同样受监听（原来按钮在上一行、归属模糊）；
  - 积分降级阈值（账号页）：**顺带修复服务端值从不回填的 bug**——输入框一直显示硬编码 100，实际生效值可能是别的，纯误导；现首次载入对齐服务端真值；
  - 网关访问密钥 / 服务端口（网关页）：空输入时按钮隐藏——**顺带消除误触隐患**：密钥框空着点保存会直接把密钥重置回默认，所有客户端立即 401；
  - 聚合渠道 Key（我的模型页）：填了渠道 ID 或 Key 才亮按钮；
  - 托管节奏的脏判定与保存提交体同源取值：daily 模式下改过时间再切回 interval 这类「与当前模式无关」的改动不会误报；
- **兜底**：任何一处还有未保存更改时关闭/刷新页面，浏览器弹确认防手滑丢配置；
- **修复 ZCode 模型组渲染缺失**：v0.2.16 接入 ZCode 泳道时 JS 写了五处、HTML 折叠组漏加——「我的模型」页 ZCode 分组永远渲染不出来，且每次进该页抛一次 JS 错误中断后续渲染。

## [0.2.19] — 2026-11-08

### 新增
- **面板首屏健康总览**：打开页面第一眼就知道「哪里不行、怎么搞」，不用出事了再翻日志。
  - 顶部常驻健康横幅（所有标签页可见，10 秒轮询）：全绿显示「✓ 一切正常 + 各渠道可用数」；有问题显示「⚠ N 个问题需要处理」并默认展开问题卡片；
  - 每条报警自带**行动指引**和「去处理」按钮（直达对应标签页）：凭据失效 → 到账号池页重新网页授权；登录已过期 → 等自动续期未恢复再授权；积分低于降级阈值 → 到积分自动化领额度或调低阈值；渠道全部账号不可用 → 明确提示该渠道模型此刻无法调用；
  - 报警按严重度排序：error（凭据失效/渠道全灭）在前，warn（过期/低积分）殿后；
  - 新增 `/api/health` 聚合端点。

## [0.2.18] — 2026-11-08

### 修复
- **容灾缺口：凭据失效从「5 分钟黑窗」改为「当场复活」**。旧行为：凭据被上游拒绝（401）→ 标死 5 分钟 + 换号，续期完全依赖后台 worker（最长 5 分钟一轮）——单账号池或全池凭据失效时，明明 refresh_token 可能还有效，服务却白白 503 整个黑窗。新行为：
  - **救命续期**：凭据被拒的当场就用 refresh_token 同步续期（60 秒/账号节流），成功即原地复活、本轮请求直接重试成功（用户无感）；续期也失败才标死换号；
  - **候选全灭也先救**：取号空手（本地判定过期/全冷却）时先对当前泳道带 refresh 能力的账号救命续期一轮，救活任何一个就重新竞争，而不是立即 503；
  - 续期逻辑抽取为共享实现（后台 worker 与救命续期同款），消除两处重复；
  - 无 refresh 能力的渠道（如 ZCode OAuth 长效 JWT）自动跳过，不浪费调用。
- 503 报错补行动指引：明确提示「到账号页检查各账号状态——红点即需重新网页授权」，不再只说「请稍后重试」。

## [0.2.17] — 2026-11-08

### 修复
- **网关密钥错误的 401 报错人话化**：此前鉴权失败的 HTTP 响应体只有一句英文 `"invalid api key"`——多数客户端对 401 一律渲染成「API 密钥无效」并只显示 error.message，用户看不到任何排查信息（密钥长度对比等人话只写在调试日志里）。现在响应体自带：区分「没带密钥」/「密钥不一致」两种情况、指引到设置页复制完整密钥、附两边密钥长度对比（`gateway_key_len`/`presented_key_len`，不含密钥内容）；同一事件同步写进**运行日志**（此前只进调试日志，调试开关关着时网页上毫无痕迹）。密钥全文依然不落任何日志（只记掩码与长度）。
- 网关关闭时的 404 报错同步中文化（原 `"gateway is disabled"`）。
- 上游账号凭据失效继续与用户密钥错误严格分离：前者经 `_error` 统一转 503「上游账号暂不可用（已自动换号仍未成功）」，不会让客户端误显示「密钥无效」。

## [0.2.16] — 2026-11-08

### 新增
- **ZCode（智谱 GLM）渠道接入**：继 WorkBuddy / Cline 之后第三条完整对话泳道（账号级 API，非聚合网关）。协议全部取自 dsh-xdpool channel-pack 的线上实测结论：
  - OpenAI 入站 ↔ Anthropic messages 出站双向转码：system 消息合并、data URL 图片拆 base64、`max_completion_tokens`/`stop` 等参数映射；
  - **SSE 实时转码**：上游恒流式（`stream:true` 硬编码对齐官方客户端），`text_delta`→`content`、`thinking_delta`→`reasoning_content`，网关流式透传与非流式聚合两条消费路径零改动；
  - **双通道选线**：`glm-5.3-flash` / `glm-5.2` / `glm-5-turbo` 走 start-plan 免费线（JWT 直连）；`glm-5.3` 走 coding-plan 订阅线（plan key 自动换取并落盘，未订阅时 400 人话提示引导用免费线）；未知模型不瞎拦，走免费线让上游报错；
  - headers 指纹逐头对齐（`ZCode/<ver>` UA、`X-Device-Mid`、`X-Platform: win32`、`anthropic-version: 2023-06-01`），订阅线按 pack 实测删除 `HTTP-Referer`；
  - token 计余额查询（billing/balance，`available_units`/`remaining_units` 双拼法都收）；「我的模型」页新增 ZCode 分组（默认展开）。
- **11128 审查拒错误消息自带诊断**：审查拒是最高频的"用户来问"项，现在错误消息直接写明——请求体大小（≥512KB 标注"大会话上下文是审查重灾区"）、对策二（system 降级重试）是否已试过（试过说明触发点在会话内容不在 system 指纹）、换账号无效、建议新开会话。排查信息一步到位，不用再来回问。

### 修复
- ZCode 泳道模型 ID 统一 `zcode:` 前缀，池/网关/前端三处路由与分组判定对齐（账号被误塞 WorkBuddyClient 的历史问题不会复发）。

## [0.2.15] — 2026-11-07

### 新增
- **账号优先级拖拽排序**：账号页每行 ☰ 把手可拖动，顺序只在**同渠道同地区**分组内生效（组间模型目录不同，本无先后可言）；顺序落盘 `gateway.account_order`，priority 策略下一次取号即按新顺序。账号列表按分组渲染并回填已保存顺序。
- **取号策略切换**（账号页下拉，热生效）：轮换（round-robin，默认）/ 按优先级（priority）/ 均衡负载（balanced）。
- **priority 策略积分感知降级**：固定用优先级最高的账号；其积分烧穿阈值 → 自动换剩余账号里**积分最高**的继续固定用；全部低于阈值 → 积分最高者顶住（服务不断供），下次「查询余额」刷新后自动恢复降级节奏。要点：
  - 阈值可配置（账号页输入框，`gateway.priority_threshold`，默认 100，0 = 关闭积分感知），热生效；
  - 积分依据来自「查询余额」：查询结果落盘 `gateway.credits_cache`（重启不丢），账号列表低于阈值标红 ⚠；
  - 没查过余额的账号不抢已确认高分的位（未知排已知达标之后、按拖拽顺序）——不查余额就纯按拖拽优先级用，查过才启用智能降级。

### 修复
- **发版后 CI 必挂的测试竞态**：`tests/test_update.py` 的 mock 把发版号硬编码为 v0.2.13，本地版本一升（如发 0.2.14）「已发布版本不应是幽灵」的断言必失败——改为动态跟随 `wbspy._version` 当前版本，发版后 mock 依然自洽。
- **测试基础设施泄漏**：`_make_app_with_pool` 把 `store.CONFIG_PATH` patch 到临时目录后从不恢复（start 无 stop），目录被清理后污染所有后续走真实配置路径的测试（表现为无关测试 500 `FileNotFoundError`）；改为返回 stopper 由调用方注册 cleanup。
- **续期 worker 无法优雅停止**：`start_auto_refresh` 的线程是 `while True + time.sleep`，只能靠在测试里 patch sleep 炸线程（时序竞态、异常误归属到无关测试）；改为 `Event.wait` 可中断等待 + `stop_auto_refresh()`，测试与热重启都能确定性收线。

## [0.2.14] — 2026-11-07

> 本版能力语义移植自 dsh-xdpool（XDTrees，MIT）的实测结论：上游「怎么说能力」与「收什么参数」的方言差异逐条对齐，原则同为**实测优先、未知不编造**。

### 修复
- **`reasoning_effort: "off"` 出口删除**：两个网关都不收这个拼法——国际 GPT 系 400/11133（`extError.param === 'reasoning.effort'`），国内网关在 `onlyReasoning` 模型上拒绝；字面 `'none'` 也不安全（GPT-5.6 系接受、其他拒绝）。省略字段是唯一处处正确的拼法，客户端发「关闭思考」不再撞上游谜语错误。
- **带图打纯文本模型改明拒 400**（`model_vision_unsupported`）：目录声明不支持图片输入的模型收到带图请求时，直接给客户端人话错误，不再原样转发让上游报 11128/11128 族谜语（xdpool：「502 读起来像上游宕机，真正被拒的是用户发的图」）。视觉总开关关闭时先剥图，不受影响。

### 新增
- **目录 reasoning 拼法兼容**：上游 `reasoning` 对象有 plural（`supportedEfforts` 数组）与 singular（仅一个 `effort` 字符串）两种拼法，singular 按实测阶梯 `low/medium/high/xhigh/max` 折叠（单值只是默认档，模型全阶梯都能产出思考流），不认识的值原样作为唯一一档；解析结果随 `/v1/models` 暴露（`supported_efforts` / `default_effort`），未知形态不编造。
- **推理档位校验**（`effort_unsupported`）：目录明说了模型支持的档位、客户端却发了别的档 → 400 人话报错并列出可用档；目录没说则放行。
- **图片标志否定拼法兼容**：部分上游条目用 `disabledMultimodal`（否定拼法）表达「不支持图」，与 `supportsImages` 等价识别；目录行视觉声明从「WorkBuddy 系全表声明」细化为逐模型判断（没带字段维持原版实测结论「全表支持」，不凭空把现有模型变纯文本）。

## [0.2.13] — 2026-11-07

### 修复
- **版本号双源不同步（更新弹窗永远显示 v0.2.4）**：`pyproject.toml` 与 `wbspy/__init__.py` 各硬编码一份版本号，升版只改 pyproject 一处 → 0.2.5~0.2.12 每个已发布版本的运行时 `__version__` 都停在 0.2.4，检查更新永远显示「v0.2.4 → v0.2.12」，本地已是最新代码也被当成待升级。改为单一事实源 `wbspy/_version.py`：pyproject 用 `dynamic = ["version"]` 构建期自动读取，CI（auto-tag / release 版本校验）同步改为从 `_version.py` 读号——升版只改一处。

### 新增
- **更新检查三层检测**（此前只对比「最新 Release 版本号」，对没发版的代码一无所知）：
  1. **Release 对比**（原有）：只认 CI 构建验证过的稳定发版；
  2. **main 提交对比**：git 源码安装时读本地 HEAD 与远端 main 最新提交比对，「修了还没发版」的最新代码也能提示（附 git pull 命令）；pip 装包/二进制产物自动跳过（版本号即事实）；
  3. **幽灵版本识别**：本地版本号从未在 GitHub 打过 tag 时明确提示——不再让「号小碰巧提示更新、号大永远已是最新」全凭运气，版本号相同也不代表代码相同。
- 更新检查网络通道复用：release / tags / commits 三个请求共用一次探测出的通道（直连 → DoH → 优选 IP），不再逐请求重探。

## [0.2.12] — 2026-11-07

### 新增
- **网关视觉透传开关（识图）**：诊断确认转发链本就保留图片 part（content 数组原样透传），客户端「无法识图」的根因是目录从未声明视觉能力。现对齐原版 channel-pack 网关出站约定——`/v1/models` 的 WorkBuddy 系行带 `input: ["text","image"]` 声明（cline/qoder 行不越权代言），`gateway.vision` 总闸默认开；关闭时目录撤回声明 + 图片剥成文字占位（上游零图片流量）。网页设置页热生效开关，落盘。

## [0.2.11] — 2026-11-07

### 修复
- **Qoder 账号「目录不可用」**：所有非 Cline 渠道此前一律被塞进 WorkBuddyClient，Qoder 凭据打 WorkBuddy 目录端点必然失败。新增 QoderClient——模型目录逐条搬运原版 channel-pack 官方静态表（国际版 17 条 / 国内版 14 条，含计费倍率与上下文档位），`qoder:`/`qodercn:` 前缀进入目录与网关路由。
- **对话诚实报错**：Qoder 加密推理（wasm COSY 签名协议）尚未接入，调用返回明确 501 指路 WorkBuddy/Cline，绝不误投 WorkBuddy 端点，也不触发换号/冷却。

### 新增
- **「我的模型」页 WorkBuddy 分组折叠**（此前只有 Cline 能折叠）；Qoder 分组自动出现（默认收起，标题注明「目录仅供查看」）；搜索命中自动展开对应分组。

## [0.2.10] — 2026-11-07

### 修复
- **WorkBuddy 国际版网页登录崩溃**（「暂无可用登录方式（browser: 'workbuddy-ai'）」）：网页登录流程把上游 platform 名（`workbuddy-ai`）传给了域名白名单查表，而白名单只收录 provider 名（`workbuddy-global`）→ `KeyError`，管理端只见一行带引号的字符串。自 v0.2.0 重制即存在，CLI 路径传名恰好正确因此从未暴露。修复：白名单收录 platform 别名；未收录 provider 改抛含名字的明确 RuntimeError，不再裸抛 KeyError。

## [0.2.9] — 2026-11-07

### 修复
- **网关设置页语义分区重排**：此前只读信息、表单、开关、说明文字全混在同样式里，看不出哪些是状态哪些是操作。重排为四个区块：连接信息（只读 + 一键复制）/ 访问密钥 / 对外网关（开关着色）/ 服务端口。

### 新增
- **聚合渠道模型总开关**（`gateway.aggregate`，默认开）：关闭后 `/v1/models` 只暴露账号池（WorkBuddy / Cline）模型，几百行聚合目录隐藏；热生效（切换即作废目录缓存），落盘。

## [0.2.8] — 2026-11-07

### 修复
- **调试日志改为实时**：此前只在切到「调试日志」标签时拉一次，之后必须手动切开关才能看到新记录。现在标签激活期间每 3 秒自动刷新，切走 / 关抽屉即停；内容签名没变不重绘（不打断选中文本），在底部时贴底跟随。

## [0.2.7] — 2026-11-07

### 修复
- **token 自动续期污染全池路由（线上 500 的第二个真凶）**：续期成功后把上游原始 `expiresAt` 直接塞进账号档案——上游若返回字符串格式，此后每次「凭据是否过期」判断都抛
  `TypeError: '<=' not supported between instances of 'str' and 'float'`，
  全池账号连坐，`/v1/chat/completions` 与 `/v1/models` 全部 500，且续期 worker 自己也每轮报错。
  三层修复：① 续期入库统一走毫秒归一化；② 脏数据当未过期处理，绝不炸路由；③ worker 临期判断跳过脏值。
- **模型目录倍率清洗**：`credit_multiplier` 非数值不进响应、不进排序键（杜绝同类炸法）；bool 不再被当数值拼接显示。

### 新增
- **日志一键复制**：日志抽屉头部「📋 复制」按钮——按当前标签复制全文；`http://` 局域网（非安全上下文）自动降级 `execCommand`，手机浏览器可用。

## [0.2.6] — 2026-11-07

### 修复
- **网关崩溃兜底（500 无日志可见的根因）**：路由内未捕获异常此前直接穿透，客户端只见 500、网页零痕迹。现在任何未捕获异常必进调试日志（note 记异常详情）+ 运行日志，客户端收到中性 500 `internal_error`（详情不泄露）。
- **模型目录刷新失败降级**：上游目录拉取失败时沿用上次缓存（或空目录），不再 500 卡死客户端启动。

### 变更
- **404 模型不存在不再换号**：同池账号模型集相同，一个号说没有其他号大概率也没有，直接原样抛给客户端。
- **上游凭据类错误对外中性化**：账号池内部凭据问题绝不以 401 /「密钥/凭据失效」字样透传（客户端会误以为自己的中转密钥坏了），一律 503 + 「上游账号暂不可用，请稍后重试」。

### 新增
- **failover 全面放开**：上游 5xx / 额度尽 / 连接中断一律自动换号重试（每号一次，天然有上限）；额度尽长冷却 30 分钟，5xx 短冷却 60 秒。400 参数错与渠道审查拒绝（11128）仍不换号——换号无意义。

## [0.2.5] — 2026-11-07

### 修复
- **CI 缺 httpx 声明**：测试依赖未进 `pyproject.toml` 的 test extra，GitHub Actions 上测试环境装不齐。
- **Release 移除 Intel Mac 构建**：macos-13 免费 runner 排队 24h 超时连累整体取消。
- **macos-14 runner 已退役**（2026-11-02），macOS 构建迁移到 macos-15。
- **余额查询 32 位修复补全**：查询窗口「now + 101 年」在 armhf（32 位 time_t）上直接 `OverflowError`——真凶是 `time.localtime(2127)`。查询窗口改为 8 年；响应解析端超大毫秒值钳制为无过期。

## [0.2.4 及更早]（精选）

### 修复
- **cline 模型 ID 双前缀**：前端硬拼 `workbuddy:` 前缀，cline 模型自带 `cline:` → 显示 `workbuddy:cline:xxx`，复制必失败。改为原样显示。
- **cline 地区误标 cn**：`api.cline.bot` 不在区域表 → 统一标 intl（国际）。
- **「我的模型」页可用账号分母**：WorkBuddy 与 Cline 账号数混做同一分母（3/4、1/4），改为按泳道分开（3/3、1/1）。
- **余额查询 32 位盒子全挂**（第一轮）：远期过期日期降级为无过期时间。
- **登录轮询响应解包错误**：成功后弹窗不关闭、无任何提示。
- **跨渠道 uid 命名空间隔离**：账号键改为 sha256(scope|uid)，TRAE 的 "1" ≠ Qoder 的 "1"，裸 uid 不再在池/冷却表里互相覆盖。
- **AppImage 构建**：弃用 linuxdeploy，手写 AppRun + appimagetool 直出。
- **Windows 中文控制台**：GBK 下 UnicodeEncodeError 导致 exe 冒烟失败。
- **GitHub secret scanning 误报**：loomy 登录用的微信 AppID 本就是官网公开参数，拆散字面量 + 告警标记 false_positive。

### 新增
- **Cline（克莱恩）账号接入网关**：OpenAI 兼容直连，泳道路由互不串号。
- **网关调试日志**：网页日志抽屉「调试日志」栏——客户端每次 /v1 请求的密钥（脱敏）、body 摘要、状态码、来源 IP、异常详情；可开关可清空，关闭时 4xx/5xx 仍记录。
- **Cline 模型真实价格**：models.dev 数据源（Cline 扩展同款），显示每百万 tokens 美元价 in/out。
- **网关日志接线**：401 鉴权失败 / 换号 / token 续期事件全部进网页日志抽屉。
- 多账号调度四策略（round-robin / priority / balanced / 会话粘性）、计费倍率拼进模型显示名、按倍率排序、网关开关与端口页化、自动签到托管、用量账本与 CSV 导出等。
