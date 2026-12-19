# CodeArts Snap VSCode 插件逆向（26.9.101）

> 下载：VS Code Marketplace `_apis/public/gallery/publishers/HuaweiCloud/vsextensions/vscode-codebot/26.9.101/vspackage`（144MB gzip，直链会被中间设备重置，需 `curl --http1.1 --retry 20 --retry-all-errors` 整段重下；gzip 流不支持 Range 断点续传；Open VSX 未收录）。

## 结论：与 JetBrains 版是两套完全不同的登录体系

| | JetBrains 版（wbspy 已实现） | VSCode 版（本文） |
|---|---|---|
| 登录页 | `/doer/login?...&fingerprint=base64(url)` | `/portal/authorize?...` |
| 凭据模型 | ticket 四步签到（SDK-HMAC-SHA256） | OAuth 2.0 + PKCE + DPoP |
| 回调 | auth_callback_url | 本地 HTTP server `/oauth/callback` |
| 换 token | snap package/delivery/claim/confirm | POST IAM STS `/v1/oauth2/tokens` |

## VSCode 版完整链路（out/extension.js 反混淆要点）

1. **生成 PKCE**：`code_challenge`（S256）+ 本地起 HTTP server 监听随机 `port`，路径固定 `CALLBACK_PATH="/oauth/callback"`。
2. **浏览器打开授权页**（`codeartsWebNewUrl`，国内 `https://codearts.huaweicloud.com`）：

   ```
   {portal}/portal/authorize?theme=<light|dark>&locale=<zh-cn|en>
     &uri_scheme=vscode-codebot&client_id=vscode-codebot
     &port=<本地端口>&code_challenge=<S256>&code_challenge_method=S256
     &ticket_id=<A>&auth_callback_url=http://127.0.0.1:<port>/oauth/callback
     &plugin-name=vscode-codebot&plugin-version=26.9.101
     [&quickcompfalg=1  仅国际站]
   ```

   注意：**没有 fingerprint 参数**（那是 JetBrains 版专属）。

3. **回调**：`GET /oauth/callback?code=<authorizationCode>&redirect=...`（新）或 `?secret=...`（legacy，插件轮询换票）。
4. **换 token**：

   ```
   POST https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens
   Content-Type: application/x-www-form-urlencoded
   DPoP: <由 dpopKeyPair 生成的 DPoP-JWT proof（覆盖 method+uri）>

   grant_type=authorization_code
   &client_id=vscode-codebot
   &code=<authorizationCode>
   &code_verifier=<PKCE verifier>
   &redirect_uri=http://127.0.0.1:<port>/oauth/callback
   ```

   刷新：`grant_type=refresh_token&refresh_token=...&client_id=vscode-codebot&code_verifier=...`（同端点，60s 超时）。

## 对 wbspy 的意义（可复刻性评估）

- **整条链路纯 HTTP 可复刻**：wbspy 可以直接起本地 server 当回调端点（auth_callback_url 指向网关面板或本机地址），拿到 code 后带 DPoP proof 兑 token——不需要真 IDE。
- **DPoP 是唯一新依赖**：需造 ES256/RS256 keypair 并签 JWT proof（`jose` 等价物，Python 端 `jwcrypto`/手写即可）；proof 绑定 method+HTU，无 nonce 时首次 401 带 `DPoP-Nonce` 重试是标准流程。
- **client_id 固定为插件名**（`vscode-codebot`），无 client_secret（public client），服务端校验 PKCE。
- **与 JetBrains snap 通道互补**：VSCode 通道拿到的是 IAM STS token，可能直接覆盖推理面/签到面，若成立可替代 SDK-HMAC 四步签到——待实测 token 权限范围。

## 后续

- [ ] 实测 `/v1/oauth2/tokens` 是否吃无 nonce DPoP proof（Python 手签）
- [ ] 验证 STS token 能否调 snap-manager 接口（替代四步签到）
- [ ] wbspy 增加 codearts_vscode 登录流（本地回调 server + DPoP）

## 实测验证（2026-12-19，v0.2.85）

- `POST https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens` 真机可达；
  纯 Python DPoP proof（P-256 ES256）被服务端接受：带 proof 请求假 code 返回
  `STS5.1805 invalid authorization code`（proof 校验已通过、进入 code 校验）；
  无效 proof 返回 `STS5.1804 invalid DPoP proof`。
- `POST https://iam.myhuaweicloud.com/v3.0/OS-CREDENTIAL/securitytokens` 可达
  （假 subject token 返回 400 token error，形态符合预期）。
- 全链离线实现已落地：`wbspy/codearts_vscode.py`（PKCE/DPoP/兑换/续期）+
  `wbspy/login_flows/codearts_vscode.py`（两段式登录）+ 16 个离线用例。
- 待真账号完成首次授权后验证 refresh_token 长期循环（是否轮换、有效期）。
