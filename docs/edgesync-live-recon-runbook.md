# edge-sync 实机逆向 · 交接手册（写给下一个模型/下次会话）

> 写于 2027-01-01 22:48。当前状态：官方桌面端已在沙箱登录并上线 edge-sync，
> mitm 透明抓包持续落盘。**换模型后照本手册继续，不要重新摸索。**

## 0. 总目标

用官方桌面端（Linux 5.11.8）实机跑 edge-sync，mitm 抓全量协议帧，
把 wbspy 的 `wbspy/edge_sync.py` 复刻补到与官方一致（手机指令全覆盖、
回执形状精确、会话/模型列表真数据）。

## 1. 沙箱当前运行状态（全部还在跑）

| 组件 | 位置/命令 | 说明 |
|---|---|---|
| 桌面端 WorkBuddy 5.11.8 | `/tmp/wb511/opt/WorkBuddy/workbuddy` | xvfb 无头跑，已登录 |
| Xvfb | display `:100`，Xauthority `/tmp/xvfb-run.SfMpR0/Xauthority` | 截图用：`DISPLAY=:100 XAUTHORITY=… import -window root /tmp/ui.png` |
| mitmdump（透明） | pid 查 `ps aux | grep mitmdump`，端口 8890，脚本 `/tmp/mitm_dump_addon.py` | iptables 把所有 443 REDIRECT 到 8890 |
| 抓包产出 | `/tmp/mitm_requests.jsonl`（每请求一条 JSON：url/headers/请求体/响应体） | 实时追加，主分析源 |
| 抓包产出2 | `/tmp/mitm_flows2.log`（mitmproxy 二进制 flow，含 WebSocket 帧） | 读法：`mitmdump -nr /tmp/mitm_flows2.log --set flow_detail=3` |
| 桌面端日志 | `~/.workbuddy/logs/main.log`、`daemon.log`、`logs/2027-01-01/` | extension fork、net-proxy 决策 |
| 登录凭据 | `~/.workbuddy/workbuddy-desktop.info` | SMS 短信授权（18672985681）签发的 azp=console token，28 天有效，可 refresh |

⚠️ 注意：沙箱休眠/重启后 mitmdump、桌面端、iptables 规则都会丢，恢复步骤见 §5。

## 2. 已确认的协议事实（不用再验证）

- edge-sync 扩展本体：`/tmp/wb511/opt/WorkBuddy/resources/app.asar.unpacked/resources/extensions/edge-sync/server/index.cjs`（5.11.8 版，ChSdk 2.3.7，约 5MB）
  - **这是协议真值源**：所有指令注册、回执形状、provider 接口都在里面，直接读！
  - `extension.json`：`service.entry=./server/index.cjs, process=fork`，按需 fork（手机连接触发）
- 四步协议已复刻部分不变：`PUT /console/as/conversation-sync/devices/remote-view {deviceId,flag:1}` → `POST /edge-cloud/credentials` → WSS `wss://www.workbuddy.cn/cf-connect/websocket?untrusted_uid=<uid>`（Centrifuge JSON）→ 30s `device.online`
- **关键发现（wbspy 漏订）**：桌面端还订阅 `user:<uid>:conversations` ——手机派任务/选模型的指令走这条。wbspy/edge_sync.py `_session()` 已补订阅（0.2.101 之后的未提交改动，见 §6）
- 登录：桌面登录 token 本身 `azp=console`；短信换票链路国内/国际端点都通：
  `POST {workbuddy.cn|workbuddy.ai}/v2/plugin/login/send-sms {"phone":…}` →
  `POST /v2/plugin/login/token {"login_method":"phone","phone":…,"sms_code":…}`
  返回 `data.accessToken/refreshToken`（azp=console，28 天）
- 官方指令面全集：index.cjs 里 112 个 `wb:*` 字符串；回执确认形状：
  - `wb:*:list` 类 → 必须有 `items` 数组
  - `wb:conversations:listByIds`/`listPinned`/`automations:list` → 顶层 `value` 数组
  - `wb:conversations:get/create/fork` → `info.id` 字符串
  - `wb:conversations:requestEntries` → `requests` 数组
  - `wb:workspaces:generate` → `path` 字符串
  - `wb:artifacts:locate` → `{type:"url",url}`
  - `wb:config:product`/`connectors:states` → 对象（非数组）
  - `wb:artifacts:get`/`changes:detail`/`automations:getRecordDetail`/`experts:get`/`conversations:getPendingInfo` → `id` 字符串
  - `wb:experts:summon` → `{activated:bool, expert:{}}`
  - `session.create` 等 session.* 也在

## 3. 接下来做什么（按优先级）

1. **等/看用户手机操作产生的抓包**：
   `python3 -c "import json;[print(json.loads(l)['method'],json.loads(l)['url'][:100],json.loads(l)['status']) for l in open('/tmp/mitm_requests.jsonl')]" | tail -50`
   WSS 帧（cf-connect）不在 jsonl 里，用 `mitmdump -nr /tmp/mitm_flows2.log --set flow_detail=3` 查（WebSocket 每帧有 direction + binary/text）。
2. **读 index.cjs 对号入座**：抓到什么指令 → 在 index.cjs 里 grep 指令名，读它的 handler 和回执构造，逐个补进 wbspy/edge_sync.py 的 `make_default_handlers`。
3. **对比 wbspy 现有实现**：`/workspace/workbuddy-switch-python/wbspy/edge_sync.py`（1027 行，`make_default_handlers` 约 296 行起）。回执形状照 §2 的确认清单改。
4. **改完跑测试**：`cd /workspace/workbuddy-switch-python && python3 -m pytest tests/test_wbspy.py -q`（当前 385 个全绿，别弄红）。
5. **版本+提交**：改 `_version.py`（当前 0.2.101）+ CHANGELOG.md 顶部条目 + git commit/push（沙箱网络差，push 失败就 `git pull --rebase` 再推）。

## 4. 常用命令速查

```bash
# 看实时抓包（HTTP/S）
tail -f /tmp/mitm_requests.jsonl | python3 -c "
import sys,json
for l in sys.stdin:
    d=json.loads(l); print(d['method'], d['url'][:110], d['status'])"

# 读 WebSocket 帧（Centrifuge 指令都在这）
mitmdump -nr /tmp/mitm_flows2.log --set flow_detail=3 2>&1 | grep -i -A2 "cf-connect\|websocket"

# 桌面端截图
DISPLAY=:100 XAUTHORITY=/tmp/xvfb-run.SfMpR0/Xauthority import -window root /tmp/ui.png
# 然后 ViewImage /tmp/ui.png（注意多个 Xvfb 时 pgrep -ax Xvfb 找对 display）

# 桌面端 GUI 点击（无 WM，直接坐标）
DISPLAY=:100 XAUTHORITY=… xdotool mousemove X Y click 1

# 桌面端主界面已经登录；重启用（登录文件已有效，直接起即可）：
xvfb-run -a -s "-screen 0 1280x1024x24 -nolisten tcp" /tmp/wb511/opt/WorkBuddy/workbuddy --no-sandbox --disable-gpu
# （若显示 Sign In：等 30s 刷新截图；AuthRefresh 日志在 ~/.workbuddy/logs/main.log）

# 恢复抓包（沙箱重启后）：
groupadd -f mitmgrp
setsid sg mitmgrp -c "mitmdump --mode transparent --listen-port 8890 -s /tmp/mitm_dump_addon.py" > /tmp/mitm_live.log 2>&1 < /dev/null &
sleep 4
GID=$(getent group mitmgrp | cut -d: -f3)
iptables -t nat -A OUTPUT -p tcp --dport 443 -m owner --gid-owner $GID -j RETURN
iptables -t nat -A OUTPUT -p tcp --dport 443 -j REDIRECT --to-ports 8890
# 验证：curl -s https://www.workbuddy.cn/v3/config 后 wc -l /tmp/mitm_requests.jsonl 应增长
```

## 5. 坑（踩过的，别再踩）

- **`get_text(limit=…)` 不接受参数**（mitmproxy API）→ addon 会静默失败（有 try/except）。已修好当前 addon，改动时注意。
- **iptables 规则顺序**：REDIRECT 必须在 mitmdump 自己出站的 RETURN 之后；多条 REDIRECT 并存时第一个死的端口会吃掉连接（曾因 8891 死端口吃流量排查半天）。
- **多个 Xvfb 实例**：每次 xvfb-run -a 可能新开 display（:99/:100/:101），截图前 `pgrep -ax Xvfb` 找最新的，Xauthority 对应 `/tmp/xvfb-run.*/Xauthority` 最新者。
- **桌面端主进程 vs 渲染层登录判定不一致**：main 侧 AuthRefresh 成功 ≠ renderer 进主界面。判断登录看截图。
- **mitmproxy 流量绕过**：桌面端 net-proxy 对 DIRECT_TRUSTED 域名无视代理 env，所以必须 iptables 透明劫持，不能用 HTTP_PROXY env 方案。
- **`pkill -f "wb511/opt/WorkBuddy"` 会连 Xvfb 一起带走**（xvfb-run 是父进程）——分离启动：先 `xvfb-run -a Xvfb 参数` 单独起，或接受连带重启。
- apt 源有坏 repo（nvidia/github-cli/llvm/google/chrome），已挪到 /tmp/aptoff；若 apt 报 not signed 再挪。
- 沙箱 pip 装 mitmproxy 需 `--break-system-packages --ignore-installed blinker`。

## 6. 代码改动状态（未推送/已推送）

- 已推送至 0.2.101：国际版云端授权、区域 origin、console token 免短信捷径、
  未识别指令存档（`~/.wbspy/data/mobile-unhandled.jsonl` + 面板卡片）。
- **工作区未提交改动**：`wbspy/edge_sync.py` `_session()` 新增订阅
  `user:<uid>:conversations`（实测必要）。提交时记得带上 + CHANGELOG。
- 测试基线：385 passed。TestCloudAuthRegion / TestConsoleShortcut / TestUnhandledArchive /
  TestGitNoproxy / TestDownloadProgress / TestDohMerge 是新加的，别删。

## 7. 账号信息（用户已授权用于测试）

- SMS 测试号：18672985681（uid `16524fce-fe1d-49cb-afe3-f9f787e0f06d`），
  token 已写 `~/.workbuddy/workbuddy-desktop.info`，refresh 链路通
- 用户主账号莲：uid `f04e5c4a-d9aa-4d68-adcb-261d7c4b90f4`，
  凭据存档在 `/root/uploads/*20147a6aa76b634b6370cf27.json`（exp 2027-01-26）
- 用户 OneCloud（192.168.0.9 网段）跑着自己的 wbspy 0.2.87，别动他的

## 8. 用户偏好（重要）

- 少说话多办事；能干完的直接干完，别请示
- 调研笔记放规范目录（docs/），落盘可查
- 版本号递增 + CHANGELOG 顶部条目 + push（push 失败 pull --rebase 重试）
- 测试必须全绿再推
