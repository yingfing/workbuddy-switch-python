"""登录渠道注册表。

登录方式按方便程度分层（用户要求：能扫码直接扫码，不能扫码再读本机）：

``qr``      协议级扫码——本地生成二维码，手机扫一扫，轮询拿 token（Raccoon）
``browser`` 网页授权——authUrl 同时渲染成终端二维码（手机扫码打开页面，
            页面上往往还有厂商自己的扫码/短信入口）+ 本机浏览器打开，
            state/回调轮询接 token（WorkBuddy 国内/国际版等）
``local``   本机凭据——直接读桌面客户端登录文件，零交互（兜底）

元数据提炼自 dsh-xdpool src/channels.ts 的 REGISTERED_CHANNELS 与
WorkBuddy-Switch desktop/client-registry.mjs。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    org: str
    method: str                      # qr / browser / local
    origin: str = ""                 # 登录页 / API 基址
    auth_platform: str = ""          # WorkBuddy 网页授权 platform 参数
    note: str = ""
    credits_claim: bool = False      # 是否有每日签到
    credits_status: bool = False     # 是否有签到状态查询
    unit: str = "credits"            # credits / dollars / tokens
    quota: bool = False              # 额度按百分比桶返回
    login_kind: str = "qr"           # method 的细分实现键
    capabilities: tuple[str, ...] = ()   # 运行期能力声明：chat/models/refresh/checkin/credits
                                             # pool 与网关路由前必查，杜绝拿 A 渠道凭据打 B 渠道接口
    welfare: tuple[str, ...] = ()    # 福利类型标签（见 WELFARE 文案表），渠道墙展示用


# 福利类型标签：按「怎么薅」给免费渠道分类
WELFARE: dict[str, str] = {
    "daily": "持续签到",       # 每天都能领，长期薅
    "monthly": "周期发放",     # 每月自动白送，无需任何操作
    "activity": "活跃奖励",    # 当天有使用行为就送分，不用签到
    "oneoff": "一次性",        # 注册/绑定即给，领完即止
    "gated": "有门槛",         # 有福利但需验证码/桌面端签名，自动化暂接不了
}

# 标签分组：auto 组自动化能持续薅（积分托管覆盖）；manual 组靠人工或领完即止
WELFARE_GROUPS: dict[str, tuple[str, ...]] = {
    "auto": ("daily", "monthly", "activity"),
    "manual": ("oneoff", "gated"),
}


def welfare_group(w: str) -> str:
    return "auto" if w in WELFARE_GROUPS["auto"] else "manual"


CHANNELS: dict[str, Channel] = {c.id: c for c in (
    # --- WorkBuddy 两个区（网页授权 + 本机凭据双通道，协议来自 WorkBuddy-Switch）---
    Channel("buddy", "WorkBuddy 国内版", "腾讯", "browser+local",
            origin="https://www.codebuddy.cn", auth_platform="workbuddy",
            note="DeepSeek · Kimi · GLM 免费线，每日赠送积分；桌面客户端可读本机快照",
            credits_claim=True, credits_status=True, login_kind="workbuddy-state",
            capabilities=("chat", "models", "refresh", "checkin", "credits"),
            welfare=("daily", "monthly", "activity")),
    Channel("workbuddy", "WorkBuddy 国际版", "腾讯", "browser+local",
            origin="https://www.workbuddy.ai", auth_platform="workbuddy-ai",
            note="独立端点与账号体系，积分与国内版不互通；签到开关由服务端下发，开启即自动跟签",
            credits_status=True, login_kind="workbuddy-state", welfare=("activity",),
            capabilities=("chat", "models", "refresh", "checkin", "credits")),
    # --- 扫码直登（协议级二维码轮询，来自 dsh-xdpool channel pack）---
    Channel("raccoon", "Raccoon", "商汤", "qr",
            origin="https://api.raccoon.sensetime.com",
            note="扫码直登：终端出二维码，手机小浣熊 App 扫一扫；短信验证码备用",
            login_kind="raccoon-qr", welfare=("oneoff",)),
    # --- 其余 browser 渠道（打开厂商登录页，完成后按各自协议接 token）---
    Channel("codearts", "CodeArts", "华为云", "browser",
            origin="https://www.huaweicloud.com", login_kind="codearts-vscode",
            note="免费体验套餐自动续期不收费；每日活动福利签到（snap IDE 通道纯 HTTP）；凭据 24h 自动续期，浏览器只在首次授权出现",
            credits_claim=True, welfare=("daily",),
            capabilities=("refresh", "checkin")),
    Channel("lobsterai", "LobsterAI", "有道", "browser",
            login_kind="lobsterai-callback", origin="https://lobsterai.youdao.com",
            note="每日签到领积分，积分换模型调用额度", credits_claim=True,
            capabilities=("checkin",), welfare=("daily",)),
    Channel("qoder", "Qoder 国际版", "阿里云", "browser",
            login_kind="qoder-device", origin="https://qoder.com",
            note="每日 100 Credits，加密推理端点（wasm auth）", credits_claim=True,
            capabilities=("chat", "models", "checkin", "credits"), welfare=("daily",)),
    Channel("qodercn", "Qoder 国内版", "阿里云", "browser",
            login_kind="qoder-device", origin="https://qoder.com",
            note="每日 100 Credits，国内端点与模型池（wasm auth）", credits_claim=True,
            capabilities=("chat", "models", "checkin", "credits"), welfare=("daily",)),
    Channel("trae", "TRAE", "字节跳动", "local+browser",
            login_kind="trae-callback", origin="https://www.trae.cn", capabilities=("checkin",),
            note="手机号注册即送免费额度；本机有 Trae CN 客户端可直接读快照切换",
            credits_claim=True, welfare=("daily", "monthly")),
    Channel("cline", "Cline", "Cline Bot", "browser",
            login_kind="cline-device", origin="https://cline.bot",
            note="绑定 GitHub 账号后送美元计价免费额度；OpenAI 兼容 API（api.cline.bot）可直接调模型",
            capabilities=("chat", "models", "refresh", "credits"), unit="dollars", welfare=("oneoff",)),
    Channel("loomy", "Loomy", "讯飞星火", "qr",
            login_kind="loomy-wechat", origin="https://xinghuo.xfyun.cn",
            note="星火模型每日免费额度 + 每日签到（points/first-login，幂等）；会话约 14 天无续期，失效需重扫",
            credits_claim=True, welfare=("daily",),
            capabilities=("checkin",)),
    Channel("minimax", "MiniMax Code", "MiniMax", "qr",
            origin="https://account.minimax.cn",
            note="设备码 + PKCE 登录：网页显示设备码与验证链接，每日签到领额度",
            credits_claim=True, credits_status=True, login_kind="minimax-device",
            capabilities=("checkin",), welfare=("daily",)),
    Channel("zcode", "ZCode", "智谱", "qr",
            login_kind="zcode-oauth", origin="https://chatglm.cn",
            note="GLM 模型按 token 计免费额度；CLI OAuth 自动轮询，扫码或浏览器均可",
            credits_claim=True, unit="tokens",
            capabilities=("chat", "models", "credits", "checkin"), welfare=("daily",)),
    Channel("doubao", "豆包工作", "字节跳动", "qr",
            login_kind="doubao-qr", origin="https://www.doubao.com",
            note="手机豆包 App 扫码登录；每日签到领 200 额度（周一翻倍，30 天累计 8800≈一个月标准会员），新用户另享 30 天体验套餐；仅个人账号（飞书企业号不参与）",
            credits_claim=True, credits_status=True,
            capabilities=("checkin",), welfare=("daily",)),
    Channel("gemini", "Gemini Code Assist", "Google", "browser",
            origin="https://codeassist.google.com",
            note="个人 Google 账号免费配额，本地回调 OAuth（网页出授权链接）",
            quota=True, login_kind="gemini-oauth", welfare=("oneoff",)),
)}


def get_channel(channel_id: str) -> Channel:
    try:
        return CHANNELS[channel_id]
    except KeyError:
        raise KeyError(f"未知渠道：{channel_id}（可用：{', '.join(CHANNELS)}）") from None


def methods_of(channel: Channel) -> list[str]:
    """渠道支持的登录方式，按优先级排序（qr > browser > local）。"""
    order = {"qr": 0, "browser": 1, "local": 2}
    return sorted((m for m in channel.method.split("+") if m), key=order.__getitem__)
