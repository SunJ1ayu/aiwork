# 真实编辑记录夹具（edit-records-*.json）

取数日期：2026-12-07。取数方式：执行方用自己的 GitHub App 令牌（`gh-app-token` 构建角色）对
GraphQL `userContentEdits` 发只读查询，字段选择与 `bin/_label_dispatch.py` `Backend.editors`
实际发出的 `EDIT` 完全一致，每个对象只取一次。原始响应留本机，不入库；夹具是真实响应只留代码
读取字段后的节点，数值未改动：`databaseId`、`createdAt`、`lastEditedAt`，
`userContentEdits.totalCount`、`userContentEdits.pageInfo.hasNextPage`，
每条记录的 `editedAt`、`deletedAt`、`editor.login`、`editor.__typename`。
令牌、请求头、正文和其他字段都不在夹具里。

对象（文件名 → 查询对象 → 钉住的形状）：

- `edit-records-issue-311.json` → issue #311 正文 → 从没改过：`lastEditedAt` 为 null，0 条记录。
- `edit-records-pr-342-comment.json` → PR #342 评论 7483763160（`aiwork-review` 发的评审派发记录）→
  作者自己改过 10 次：记录全是作者，最早一条 `editedAt` 等于 `createdAt`，总数和条数一致。
- `edit-records-pr-288.json` → PR #288 正文（改过标题也改过正文）→ 3 条记录，最早一条是创建，
  改标题那条也在，认得出编辑者，读不出不成立。
- `edit-records-issue-43.json` → issue #43 正文（编辑很多次）→ `totalCount` 恰好 100、条数 100，
  最早一条是创建（2026-10-14），其后直接跳到 2026-11-16，中间的记录被 GitHub 挤掉；这份只钉住「能读通」，
  100 条上限的缺口（#343 第 4 条）不在本夹具范围。

测试把这些节点喂给 `Backend.editors` 时，连接层的分页字段（`comments`/`reviews` 的
`pageInfo`）由测试合成单页；节点数据是真实值。
