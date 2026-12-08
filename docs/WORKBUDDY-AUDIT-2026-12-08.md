# WorkBuddy 反代审计与 v1.6.34 修复

本次检索时间为 2026-12-08。GitHub 的 `workbuddy2api`、`WorkBuddy proxy`、`WorkBuddy 反代` 检索结果去重后有 396 个仓库。按活跃程度、实现差异与可获取源码选择下列 12 个项目，固定完整提交进行对比。检索数量会变化，私有项目、未被索引的项目和其余仓库的完整源码均未纳入深入审计。

对比重点为超时、连接回收、重试、账号调度、状态恢复、桌面端与更新。外部源码只用于阅读，修复在智汇现有实现中完成，没有执行这些仓库的安装脚本，也没有拷入外部实现。

## 对比来源

| 项目 | 固定源码 |
| --- | --- |
| ithtelab/workbuddy-manager | [e17bf83cb64ed220d57ffe2a7ff0d2770158911d](https://github.com/ithtelab/workbuddy-manager/tree/e17bf83cb64ed220d57ffe2a7ff0d2770158911d) |
| CangShui/workbuddy-gateway | [6d4f23d374136e20a3b27c75e4935df0e6ab1b9a](https://github.com/CangShui/workbuddy-gateway/tree/6d4f23d374136e20a3b27c75e4935df0e6ab1b9a) |
| yreidev/workbuddy2api-panel | [d1a59ca2ca50121a4cd1adaaf6c44b73875ff859](https://github.com/yreidev/workbuddy2api-panel/tree/d1a59ca2ca50121a4cd1adaaf6c44b73875ff859) |
| misakano7545/workbuddy2api-panel | [5aa4b0638b8aee80c7660a06c8ee754d0973dc70](https://github.com/misakano7545/workbuddy2api-panel/tree/5aa4b0638b8aee80c7660a06c8ee754d0973dc70) |
| niyouqianma/workbuddy2api-hub | [03ba38ad4e7fc8f983c1fa34ea1ee1cbcedb8c45](https://github.com/niyouqianma/workbuddy2api-hub/tree/03ba38ad4e7fc8f983c1fa34ea1ee1cbcedb8c45) |
| hawklithm/workbuddy2api | [0e9c851e967509e1d33b2fdcd0ccaef1d7e199eb](https://github.com/hawklithm/workbuddy2api/tree/0e9c851e967509e1d33b2fdcd0ccaef1d7e199eb) |
| baiyea/workbuddy2api-ui | [606d94cfd38bb9a52d9b5736998877ea1881d4b3](https://github.com/baiyea/workbuddy2api-ui/tree/606d94cfd38bb9a52d9b5736998877ea1881d4b3) |
| jin66god/workbuddy2api-panel | [231a973bba03a2226ddd36af4182ea4561124cb6](https://github.com/jin66god/workbuddy2api-panel/tree/231a973bba03a2226ddd36af4182ea4561124cb6) |
| HanawaBanana/workbuddy2api | [af5e77947c93fd6b7f8b3815ee047d64e0b97752](https://github.com/HanawaBanana/workbuddy2api/tree/af5e77947c93fd6b7f8b3815ee047d64e0b97752) |
| M-strange/workbuddy2api-hub | [b1437c23272810c3e2ba21e82669ba74153ebd30](https://github.com/M-strange/workbuddy2api-hub/tree/b1437c23272810c3e2ba21e82669ba74153ebd30) |
| 3304711297/workbuddy2api | [3cd8087e1e89ca190ed7fc65c86b40ed7ec358b9](https://github.com/3304711297/workbuddy2api/tree/3cd8087e1e89ca190ed7fc65c86b40ed7ec358b9) |
| cv-superding/WorkBuddy-Switch2api | [9d54d6fe9937444a3b2ab4bae4413a6987ff6329](https://github.com/cv-superding/WorkBuddy-Switch2api/tree/9d54d6fe9937444a3b2ab4bae4413a6987ff6329) |

## 已有能力与本次改动

| 对比方向 | 智汇已有能力 | 本次处理 |
| --- | --- | --- |
| 账号调度与刷新 | 模型和账号冷却、粘性会话、单次刷新合并、跨进程锁和代际检查 | 保留现有能力，修复出口池过期计数阻止线路恢复的问题 |
| 推理重试 | 未确认发送前的有限重试、已开始流式响应的请求不重放 | 修复安全重试更换后端时的在途归属及原始连接回收 |
| 首字节与流式超时 | 管理员首字节设置、分离读空闲与总时长、响应大小限制 | 中继上传接入已有总时长与空闲限制，维护错误预读增加总时长限制 |
| 大请求 | nginx、中继、网关默认 64 MiB，管理员可收紧 | 继续执行原有边界与分块上传回归 |
| 备份与恢复 | 私有归档、签名源码校验、配对账本隔离恢复、空间和成员限制 | 纳入 engine/var，所有识别到的 SQLite 状态做固定读视图快照和逐库恢复检查 |
| 平滑交接 | 候选实例、写入权交接、路由屏障、主实例排空 | 修复候选自身标记，统一中继维护入口，等待旧 nginx 代的相关连接完成 |
| 控制台 | 日志账号筛选、慢账号统计、可折叠侧栏 | 保留现有功能，本次没有重复增加同类面板 |
| Windows | Electron 内嵌控制台、本机免手动登录、端口持久化、确认后更新 | 同步安装器版本，增加实际上一版覆盖升级验收，延长默认长请求收尾等待 |

## 问题与回归证据

| 优先级 | 问题与影响 | 修复与必要验证 |
| --- | --- | --- |
| P1 | 中继上传没有应用网关上传时限，缓慢客户端长期占用预算 | 共享上传窗口，超时返回 408，检查名额和字节预算归还 |
| P1 | 错误预读可被持续少量字节延长，关闭迭代器时遗漏实际传输所有者 | 整体五秒预算，结束时关闭原始流，检查只关闭一次且不误重放 |
| P1 | 重试选择新后端后在途计数仍记在旧后端 | 每次实际选择同步转移所有权，验证切换中归属与最终清零 |
| P1 | 高频提交可令 SQLite 备份反复重启，engine/var 的 WAL 状态未统一覆盖 | 固定只读事务，分页和时间/空间限制，持续写入并验证恢复的已提交值 |
| P1 | nginx reload 后立即重启中继仍可能截断旧 worker 的推理连接 | 抓取旧代身份并等连接排空，未知套接字或网关连接继续阻断维护，独立 DSH 长连接继续运行 |
| P1 | 候选启动错误使用主实例的阻断标记，启动器丢弃 systemd 监听信息，导出资源缺少可信工具所需构建目录 | 候选使用自身标记并按受信流程释放，保留三项 socket activation 环境信息并由服务校验 PID，签名前验证唯一构建并补齐目录 |
| P2 | 出口路线的历史繁忙计数没有在选择时过期 | 选择时清理所有候选的窗口，验证长期未选线路重新可用 |
| P2 | 桌面版退出预算短于常见长请求，覆盖升级验收没有覆盖真实旧版本 | 默认等待 600 秒，应用等待预算随配置变化，正式发包前执行隔离安装和跨版本升级 |

Linux 专属的备份、procfs 套接字判据、发布补偿与权限测试由 Linux 质量门禁执行。Windows 安装器由独立 Windows 工作流构建，维护方下载实际资产执行隔离安装和跨版本升级，回执绑定安装器摘要与实际构建运行记录。当前 GitHub 凭据缺少 workflow 范围，新增的工作流自动验收步骤尚需维护方更新授权，公开发布前由维护方执行相同验收。合成测试不能代替真实供应商和生产切换验收。

## 发布与运行边界

受保护的三个质量检查通过后，核对合并树与受测源码一致，再创建新版本标签。Release 保持草稿直到包摘要、来源提交、镜像、Windows 安装验收及 Ed25519 发行包验签完成。主机清单签名与发行包签名分别验证，生产切换使用主机受控发布器和当前可信账本。

运行版本以进程、发布指针和容器镜像身份分别记录。历史安装目录版本、Manager 产品版本与 Go 引擎镜像版本可能不同，不能由其中一项推定其他组件已升级。账号余额不足属于需要管理员处理的业务状态，巡检继续报告。观察窗口中的健康与流式结果仅描述该窗口，不承诺未来供应商和互联网永不失败。
