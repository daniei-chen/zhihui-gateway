# 接管已完成的旧版滚动发布

接管只为当前仍在运行的旧版发布补建事务绑定。上线前须独立安装并验证对应版本的宿主工具及其依赖，核实现场运行状态，保留现场专用定制。下文仅列宿主工具的子命令和参数，`TXN` 代表已核实的原事务 ID。

## 接管前检查

下文的 MAIN、HELPER、JOB 分别指 `workbuddy-web.service`、`workbuddy-web-helper.service`、`wb-budget-autoreconcile.service`。

- 确认 `current-transaction.json` 和初始化见证 `current-transaction-initialized.json` **均不存在**。任一存在或无法确认时，停止接管。不得删除见证来绕过检查。
- 从原始发布记录确认具名事务 `TXN`。事务目录、`initialized.json` 和 `active.json` 必须一致，且记录明确为 `rolling`、`complete`、无失败、未补偿。其他历史事务须已成功完成或失败后确认补偿。
- 核对候选版本、清单摘要、当前发布指向与宿主记录一致。确认入口流量已回到就绪的 MAIN，前端匹配，HELPER 已加载且完全停止，无残留进程或 7865 监听。JOB 未失败，定时器状态与原记录一致。
- 核实三项服务的受控启动配置、门禁文件和 systemd 已加载的条件。MAIN 与 JOB 应允许启动，HELPER 应由 `workbuddy-web-helper.service.start-blocked` 阻止启动。

## 选择接管方式并复核

所有操作沿用发布锁和备份锁。禁止主动启动、停止或重启 MAIN、HELPER、JOB，禁止更改定时器或重放发布流程。

| 现场状态 | 操作 |
| --- | --- |
| HELPER 阻止启动标记（marker）完整，全部检查通过 | 使用 `adopt-complete TXN`。普通接管只核验并建立绑定，不修复门禁。 |
| 仅 HELPER marker 明确缺失，其余检查全部通过 | 显式选择 `adopt-complete-restore-helper TXN`。宿主工具在双锁下验证后仅补建缺失的 HELPER marker，再完整核验并建立绑定。已有标记不得覆盖。 |

接管成功退出后，用同一事务执行 `verify-complete TXN`，复核绑定、事务和运行状态。核验不会修复门禁。核验成功后方可继续发布。

## 出错时保留现场

锁冲突、标记损坏或为符号链接、状态不明、检查失败或中途退出时，立即停止。保留私有事务日志、绑定及见证、门禁标记和错误记录，交由人工核查。即使只写入了部分文件，也不要手工补删、自动改用恢复模式或回退旧版本。
