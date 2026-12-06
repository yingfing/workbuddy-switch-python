# `/console/as/*` 接口全表

> 来源：`main-CwOcVy9X.js` 路径字面量提取 + 上下文判读。
> 标注「未实测」的条目只见过前端调用点，请求/响应形状需实机确认。

## 一、会话

### 1.1 取沙箱会话（拿 ACP 入口）

```js
getSandboxInfo(t) {
  const n = await ys.get(`/console/as/conversations/${t}/session`);
  const r = (n.data.e2bDataEndpoint || n.data.e2bEndpoint.replace("/v2", "/console"))
            .replace(/^http:/, "https:");
  const e = localStorage.getItem("currentEnterpriseId");
  return {
    sandboxId: n.data.sandboxId,
    apiUrl: r,
    accessToken: n.data.token,
    domain: n.data.clusterDomainSuffix,
    ...(e ? { headers: { "X-Enterprise-Id": e } } : {}),
  };
}
```

响应要点：

| 字段 | 用途 |
|---|---|
| `token` | session JWT（3 天），ACP 的 `Authorization` |
| `link` / `e2bDataEndpoint` | ACP 入口地址 |
| `e2bEndpoint` | 另一形态，需 `.replace("/v2","/console")` |
| `sandboxId` | 沙箱标识 |
| `cwd` | 工作目录，默认 `/workspace` |
| `clusterDomainSuffix` | 集群域名后缀 |

> `X-Enterprise-Id` 仅企业账号需要，取 `localStorage.currentEnterpriseId`。

### 1.2 列举

```js
list → GET  /console/as/conversations?page=1&size=30&order=desc&orderBy=status
get  → GET  /console/as/conversations/${id}      // 404 → undefined
batch→ POST /console/as/conversations/batch-get  { ids: [...] }
        → { agents: [...], missingIds: [...] }
create → POST /console/as/conversations/v2       { name }
delete → DELETE /console/as/conversations/${id}
```

`batch-get` 返回 `agents` + `missingIds` 双数组，批量取会话时**必须处理缺失分支**
（会话可能已被删除或无权访问）。

### 1.3 其它

| 路径 | 说明 |
|---|---|
| `/console/as/cloudagent/share/` | 会话分享（未实测） |
| `/console/as/message/resolve` | 消息解析（未实测） |
| `/console/as/projects`、`/projects/` | 项目分组 |
| `/console/as/invitations/project` | 项目邀请 |

## 二、连接器（Connector）

| 路径 | 说明 |
|---|---|
| `/console/as/connector` | 列表 / 创建 |
| `/console/as/connector/oauth/` | OAuth 授权跳转 |
| `/console/as/connector/task/` | 任务下发 |
| `/console/as/connector/user/` | 用户级配置 |

连接器是网页版接入外部系统（邮箱、网盘、第三方）的通道，**与 ACP 驱动独立**；
若要让云端 agent 具备外部工具能力，这里比 ACP 侧更直接。

## 三、插件市场

| 路径 | 说明 |
|---|---|
| `/console/as/marketplace/plugins` | 插件列表 |
| `/console/as/marketplace/plugins/search` | 搜索 |
| `/console/as/marketplace/sources` | 插件源 |
| `/console/as/user/plugins/install` | 安装 |
| `/console/as/user/plugins/installed` | 已安装列表 |

## 四、云盘（NetDrive）

| 路径 | 说明 |
|---|---|
| `/console/as/netdrive/access-token` | 取云盘访问令牌 |
| `/console/as/netdrive/enterprise-info` | 企业信息 |
| `/console/as/netdrive/share` | 分享 |
| `/console/as/netdrive/upload-to-drive` | 上传 |
| `/console/as/netdrive/nicknames` | 昵称表 |
| `/console/as/netdrive/issue-jump-code` | 跳转码 |
| `/console/as/netdrive/projects/` | 项目 |
| `/v2/as/netdrive/cloudagent-config/download` | 云 agent 配置下载 |

## 五、配额与配置

| 路径 | 说明 |
|---|---|
| `/console/as/teams/me/quota` | 团队配额 |
| `/console/user/cloudagent/entitlement` | 云端 agent 权益 |
| `/console/user/cloudagent/orchestrator` | 编排器配置 |
| `/console/as/tasks`、`/tasks/invite` | 任务 / 邀请 |
| `/console/as/users/private-configs`、`/query` | 用户私有配置 |
| `/console/as/support/presigned_url` | 预签名上传 |

## 六、网关前缀（非 `/console/as`）

| 路径 | 说明 |
|---|---|
| `/console/agent-gateway/tdocs-app` | tdocs 应用网关 |
| `/console/agent-gateway/internal_knot-skill/apigw/api/v1/skills` | 技能列表 |
| `/console/client-login` | 客户端登录 |
| `/console/feature-flag/api` | 功能开关 |
| `/console/accounts`、`/console/account` | 账号（官网营销页用） |

## 七、鉴权形态

- **`/console/as/*`**：`Authorization: Bearer <consoleToken>`（我们账号池里存的那个）
- **网页版交互**：`Cookie: session=...`（httpOnly，登录后签发）
- 两者**并不等价**：`session` cookie 过期极快，`consoleToken` 能存活更久且可续

实测差异（2026-12-06）：

```
GET /console/as/conversations/?type=cloud
  Bearer <consoleToken>  → 200
  Cookie: session=...    → 401 invalid_token（过期后）
```

**结论：驱动云端 agent 用 consoleToken，不要依赖网页 cookie。**
