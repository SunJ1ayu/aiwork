评审、修改 PR 前先读 [REVIEW-RULES.md](REVIEW-RULES.md) 和项目的 `.aiwork/accepted-risks.md`。

完整工作流见 [workflow/CLAUDE.md](workflow/CLAUDE.md)。
记录待办或业主决定前，必读 [REVIEW-RULES.md](REVIEW-RULES.md) 第二节第 1 条「待办与业主决定」。

本仓库公开：提交私人内容（密钥、项目名/客户名、配置、日志）会被系统检查拒绝（入口是 `bin/gh-app-token` 换出写令牌前跑的 `bin/privacy-check --unpublished`）；本机工作资料放在 `.gitignore` 挡住的目录里。

开发分支从最新 main 拉，开 PR 前先同步 main。

推送和开 PR 见 [workflow/CLAUDE.md「机器人推送与开 PR」](workflow/CLAUDE.md#机器人推送与开-pr)。
