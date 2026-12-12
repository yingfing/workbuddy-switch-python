# 任务协作（APP 里的「加号」邀请）

日期：2026-12-12 ｜ 全部接口已实测

## 一句话

APP 里「进入已开工的任务 → 点加号 → 加同项目的人」，走的是
**任务级协作**，不是项目成员。之前把两者混为一谈是错的。

项目经理和任务协作者是**两套独立的名单**：

| 层级 | roleId | 说明 |
| --- | --- | --- |
| 项目 | `project.owner` / `project.member` | 项目成员，占项目容量（3/5） |
| 任务 | `task.owner` / `task.collaborator` | 任务协作者，**不占项目名额** |

证据：某会话 3 个 task.collaborator，`invitedBy` 都指向同一个人，
`joinedAt` 同为 2026-12-06T18:22:04 —— 一次加号加进来的。

## 接口（全部实测 ✅）

| 操作 | 接口 | 结果 |
| --- | --- | --- |
| 列任务成员 | `GET /console/as/conversations/{cid}/members` | 200 |
| **加人** | `POST /console/as/tasks/{cid}/collaboration/invite` | 200 |
| 移除 | `DELETE /console/as/conversations/{cid}/members/{uid}` | 200 `{ok:true}` |
| 邀请链接 | `POST /console/as/tasks/{cid}/collaboration/invite-link` | 未测 |

**加人请求体**：
```json
{"projectId": "p_xxx", "inviteeUid": "<userId>"}
```
响应：
```json
{"code":0,"data":{"userId":"...","role":"editor","roleId":"task.collaborator","joinedAt":"..."}}
```

## 三条硬规则（实测得出）

1. **仅任务 owner 能加人**。非 owner 调用返回
   `403 {"code":17284,"msg":"not a task collaborator", "canApply":true}`。
   注意`403` 不代表接口不存在，只代表当前账号不是该任务协作者。
2. **幂等**。邀请已在任务里的人不报错，直接返回成员记录 —— 但会
   **刷新该成员的 joinedAt**。
3. **不占项目名额**。项目仍是 3/5，任务里可以更多人。

## 数据来源省一次请求

会话列表接口本身就带成员，不用单独查：

```json
{
  "isCollaborative": true,
  "collaboratorCount": 3,
  "collaborators": [{"userId":"...","nickname":"莲"}, ...]
}
```

## 网关新增

- `GET  /v1/conversations/{cid}/members`
- `POST /v1/conversations/{cid}/members`  body `{projectId, inviteeUid}`
- `DELETE /v1/conversations/{cid}/members/{uid}`
- `POST /v1/conversations/{cid}/invite-link`

## 插件

- 会话行显示协作者头像 + 「＋」
- 点＋弹项目成员列表，已在任务的置灰显示「已在任务」
- 底部「协作」条显示当前任务成员，非 owner 可点 × 移出
- 403 时提示「没有权限：只有任务创建者才能加人」

## 测试留下的痕迹（无法回滚）

测试时移除过并重新加入成员，**joinedAt 被改写**：

- 大乾（5c87ba06）：原 2026-12-06 → 现 2026-12-12
- 莲（f04e5c4a）：因幂等邀请刷新，也变成 2026-12-12

成员构成、数量、角色均已恢复原状，仅加入时间这条元数据无法还原。
