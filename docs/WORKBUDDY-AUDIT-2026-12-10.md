# WorkBuddy 反代可靠性复核

在 2026-12-08 的审计基础上，重新检索 GitHub 仓库名称、简介和 README。检索词覆盖 `workbuddy2api`、`workbuddy proxy`、`workbuddy 反代`、`workbuddy gateway` 和 `workbuddy switch2api`。覆盖范围以公开、可索引的项目为限。

| 源码对照 | 在智汇中的处理 |
| --- | --- |
| [buddy-proxy](https://github.com/wnddd839/buddy-proxy/tree/c984dd189a7348e0315353a40e85d573ea4fb92d) | 按资源观察请求压力。智汇可以从诊断记录定位上传、解码、转发和响应容量拒绝。 |
| [DistPub/workbuddy2api](https://github.com/DistPub/workbuddy2api/tree/1fb14000b1cfe46ea6408e84809179e09e7393bc) | 对照长上下文处理。智汇提早归还已经释放的上传工作区，保留原始上下文语义。 |
| [Buddy-2API-Go](https://github.com/EchoPing07/Buddy-2API-Go/tree/7d52a1c1dfa969bb4f6752fa75c7807dde9b76bc) | 对照连接所有权和错误正文预读。中继等到可用后端时回收上次维护应答，继续按既有边界判定安全重试。 |
| [workbuddy-gateway](https://github.com/CangShui/workbuddy-gateway/tree/6d4f23d374136e20a3b27c75e4935df0e6ab1b9a) | 对照流式终止与上游显式错误处理。继续沿用智汇既有终态和计费规则。 |

生产 v1.6.36 在 08:34 至 08:47 记录 30 次容量拒绝，全部是 34,832,416 字节的同规模请求。诊断记录显示初次准入成功，失败发生在转发准备阶段。合成回归按生产 384 MiB 共享配额验证该大小及恰好 64 MiB 的 ASCII 请求体，并核对共享与本地预留一致、请求结束后归零。

上一版另有 12 次 503，落在 01:41 的单端口 WorkBuddy 引擎更换窗口。此次网关候选沿用已验收的 WorkBuddy 引擎来源，生产切换以受控网关交接和中继排空为验收范围。
