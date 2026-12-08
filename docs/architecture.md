# TAR-Lab 架构设计

状态：总体架构已确认（2026-11-17），需求依据见 `docs/requirements.md`（下文以 §n 引用其章节）。已实现：`integrations/ai_scientist`（引擎适配器）、`integrations/undermind`（MCP 客户端原型），以及账本、工单、内核和 Codex/Devin 执行者的最小原型（见“原型实测”）；其余模块只有目录骨架。技术细节将通过最小原型验证后再定。

## 总原则

**聪明的事交给大模型，必须可靠的事交给普通代码。**

记账、计时、扣预算、催审批、断点恢复、GPU 排队、权限判定由确定性代码完成，进程被杀也不受影响（§8）。大模型只负责判断和创造：理解用户、规划、选题、设计实验、写代码、分析、写作、审稿。

## 总体结构

```
                    用户（终端 / 邮件）
                          │  只和主 Agent 对话
                          ▼
   ┌──────────────── 主 Agent（课题组长）────────────────┐
   │   理解用户 · 规划 · 派工单 · 验收 · 叫停 · 修系统   │
   └──────┬───────────────────────────────▲──────────────┘
          │ 派工单                         │ 交结果 / 求助
          ▼                                │
   ┌──────────── 专家 Agent（按工单干活）────────────────┐
   │ 调研员  构思与设计  工程师  分析员  写作  审稿人   │
   └──────┬──────────────────────────────────────────────┘
          │ 由谁来干：执行者（可替换）
          ▼
   Codex CLI │ Devin CLI │ 模型 API │ AI-Scientist 引擎（原版/改造版）│ 以后：服务器、机器人、实验员

   ════════ 底座（普通代码，不靠大模型） ════════
   运行内核：调度、预算、超时、审批提醒、断点恢复、GPU 排队
   权限闸门：小改动 / 大改动 / 需审批，sudo 只给主 Agent，改动可回退
   项目账本：一切事件按顺序记录，可回放
   知识库：文献、代码来源与许可证、跨项目经验
```

## 部件

### 项目账本（`core`）

- 每个项目一本只追加的事件账本：用户设定、工单派发与结果、花费、审批、改动、错误等都记为事件。
- 存储：SQLite（WAL，写入原子）。代码、数据、论文等大文件放在项目目录里，账本只记路径和校验值。
- 用途：重启后重放账本恢复状态（§8）；结论可追溯（§11）；自修复的诊断依据（§10）；用户对数据的主动改动同样记入账本，并在报告中披露（§11）。

### 运行内核（`orchestration`）

- 常驻后台的普通程序，不是 Agent。
- 职责：
  - 按工单启动执行者，时间或预算耗尽时强制停止；
  - GPU 等资源排队；
  - 按 §8 的规则发送审批邮件、递增提醒、超时后采用默认选项或挂起项目；
  - 重启后从账本恢复进度；
  - 在需要判断的时刻唤醒主 Agent：工单完成或失败、进展停滞、用户消息、审批超时、限额过半。
- 日常进度巡查由内核加便宜模型完成，主 Agent 不常驻，以此平衡智能与花费（§12）。

### 主 Agent（`agents`）

- 唯一与用户对话的 Agent（§3），权限最高。
- 立项追问：先问核心问题，每题带默认值，迁就不愿多答的用户，对不合理要求提示风险或拒绝（§4）。
- 规划：把目标拆成工单，决定并行分支。
- 验收与干预：继续、返工、换方向、止损（§7）。
- 系统级事务：sudo、共性问题修复与上报、自迭代（§9、§10）。

### 工单（`core` 定义，`orchestration` 执行）

主 Agent 派活的唯一方式。每张工单必须包含：

| 项 | 说明 |
|---|---|
| 目标 | 要完成什么 |
| 输入 | 参考论文、代码仓库、上游工单的产出 |
| 应交付的产出 | 文件和格式，以及一段简短总结 |
| 限额 | 时间、美元或订阅额度、GPU 等资源 |
| 权限级别 | 小改动 / 大改动 / 需审批（§9） |
| 验收标准 | 怎样算完成 |
| 来源要求 | 关键设计必须注明参考的论文或仓库（§5） |

执行者交回结构化结果：状态（完成 / 失败 / 需要帮助）、产出、花费、证据。限额用到一半时内核唤醒主 Agent 检查进展，用完时强制停止，由主 Agent 决定追加、换方法或放弃。这是防止钻牛角尖的制度保证（§7）。

### 专家 Agent（`agents`）

角色卡定义提示词、可用工具、权限和默认难度档，不是常驻进程：每次领一张工单，做完即结束，上下文全部来自账本和知识库，因此可以随时重派。

| 角色 | 负责 | 难度档 |
|---|---|---|
| 调研员 | Undermind、论文、GitHub、OpenReview、排行榜；撞题检查 | 中 |
| 构思与设计 | 候选题目与实验设计，必须引用人类已有的做法 | 高 |
| 工程师 | 搭环境、写代码、跑训练、修 bug | 中低 |
| 分析员 | 统计、作图、显著性判断 | 中 |
| 写作 | 报告与论文 | 中 |
| 审稿人 | 按目标会议标准打分；与调研员一起判断课题价值（选题审稿 + 终审，§6） | 高 |

难度档与模型的对应关系写在配置里：第零版所有档位指向 Codex `gpt-6.1-sol` / `medium`（§13、§14；现默认改为 `gpt-6.2-sol`）；第一版高难档（designer、reviewer）指向 Devin `claude-opus-5-5-medium`（§12；已实现，`TARLAB_TIERS` 可改），其余档位仍用 Codex。主 Agent 负责与用户沟通和全程决策，提问和理解需求的能力最关键，默认也用 Devin（`TARLAB_MAIN` 可改）。主 Agent 拆成两个：例行唤醒（调研、工程、写作工单正常完成）由调度助理（Codex，`TARLAB_DISPATCHER`）决定下一步，它不得与用户沟通、改立项书、取消工单、派最终评估或结束项目，越界或主动上报时改由主 Agent 重新决策；其余唤醒都归主 Agent。审稿按 `review` 分级：选题审稿和终审在高难档，中途审稿降到中档。额度耗尽或模型不可用时，内核按配置切换备用模型（默认 Devin 用完转 Codex）或暂停并通知用户。

### 执行者（`integrations`）

统一接口：接收工单 → 执行 → 交回结构化结果；支持查询状态、续接或重做。

- Codex CLI、Devin CLI：子进程调用（Devin 支持 `-p`、`--resume`、`--export`）。
- 模型 API：自有工具调用循环，接入 MCP。
- AI-Scientist 引擎：原版（`engines/ai-scientist-v3-original`，与上游 `df83138` 的目录树逐字节一致，只用于基线对比，有自己的 `.venv`）和改造版（`engines/ai-scientist-v3`）各包装一个：执行者 `ai-scientist-original` 和 `ai-scientist`（`tar_lab/integrations/ai_scientist/executor.py`）。工单的 `params` 传入 `task_dir`、`model`、`phases` 和 `overrides`。目前每次尝试都是一次全新的引擎运行；引擎自带的续跑（`paths.run_dir`）还没有接入。`tarlab engine compare` 用来比较多个运行的最终得分、花费和耗时。
- 以后：服务器、机器人、人工实验员（工单以邮件发给人，人回填数据）。

### 权限闸门（`tools`）

- 按 §9 分三级；sudo 只授予主 Agent。
- 回退：项目目录是 git 仓库，每张工单开始前自动快照；改动项目外文件前先备份；安装系统包时记录包名和版本。
- Undermind 工具权限沿用现有 `ToolPolicy`；`launch_deep_search` 作为受预算控制、需单独放行的动作。

### 远程 GPU 机器（`remote`，需求 §15 C10、C11）

- `remote/config.py`：`remote.toml` 里的机器（SSH 别名、工作目录、显卡、价格和币种、`hourly`/`prepaid`、`manual`/`always_on`、关机命令、空闲关机分钟数、时长上限）。不含任何密钥。
- `remote/transport.py`：所有操作都经同一个命令前缀（`ssh -o BatchMode=yes <别名>`），测试里换成 `bash -c` 跑同一套代码。文件用 tar 流传输；取回时逐个检查成员，只接受所要目录下的普通文件和目录（拒绝绝对路径、`..`、链接、设备）。长命令是 `setsid nohup` 后台任务，记录在远程 `.tarlab/jobs/<id>/`，断线不影响。
- `remote/server.py`：工单唯一的远程入口，是 MCP 服务 `remote`；每次调用记 `remote.call`。上传只限工作区，取回只限 `results/`（不含 `results/final/`）。最终评估工单只开放 `remote_final` 和任务查询：命令须原样出现在 `protocol.md`；上传封存文件后先核对远程哈希，不符则拒绝（`remote.final` refused）；以一次后台任务运行；收尾时再次核对，只取回 `results/final/<工单>/`，并检查回传是否夹带封存文件（`remote.final` collected）。`_verify_seals` 把这些并入 `eval.verified`（`remote_modified`、`remote_in_results`，未收尾为 `remote_unverified`）。
- `orchestration/remote_lab.py`：`compute: remote` 的工程师和最终评估工单。没有租用时，先按最坏花费过预算，再记 `remote.held`，通知用户开机（`manual`）。用户答“已开机”且 SSH 探测成功后，记 `compute.lease_started`（provider `remote`，价格为边际单价，包日包周为 0），派出等待的工单。`remote_upkeep` 在到达时长上限、空闲超过阈值（没有远程工单，也没有在跑的后台任务）、或项目结束和暂停时调用 `stop_remote`：先取回 `results/`（不含 `results/final/`），按量计费时执行关机命令，再记 `compute.lease_ended`（小时数和美元）并通知用户。花费经 `compute_spend` 计入项目花费。
- 局限：恒源云没有管理实例的开放 API，开机只能由用户在控制台操作；平台无法证明远程机器本身可信。

### 知识库（`memory`）

- 科研记忆（`memory/store.py`，需求 §10）：跨项目的条目，每条一个 JSON 文件，种类有文献、决策、失败、负面结果、基线、配置、审稿、经验。立项时检索并记进账本（`memory.recalled`），派单时附相关条目（`memory.attached`）；结题时主 Agent 起草（`memory.drafted`），用户确认后入库（`memory.accepted`），来源写成工单的账本序号和文件哈希。关键词检索用词重叠（中文按字对），不需要模型和额外依赖；它是模型挑选的候选来源和退路。读不了的条目文件跳过并记 `memory.problems` 通知用户，未知字段忽略且改写时保留。
- 研究者画像（`profile.md`）：用户写的研究方向、方法、资源、放弃过的方向。立项、每次决策和调研/设计/写作/审稿工单整份附上，不靠检索；每个用到的版本记 `memory.profile`（原文和哈希）。
- 导入（`memory/ingest.py`，`tarlab memory import`）：用户的文件、文档和代码仓库。仓库只读 README 与文档、配置、小结果文件、文件树和 Git 历史；可能含凭据的文件不读，像密钥的值打码（规则见 `ingest._SECRETS`；长随机串只在含密钥字样的行上打码，校验和与提交号保留），Notebook 去掉输出；`--dry-run` 只打印将发送的内容。主 Agent 起草条目和画像补充，存在 `imports/<导入号>/`（`import.json`：文件哈希、草稿和状态；`snapshot.txt`：模型读到的原文），用户逐条确认后入库，条目 `origin` 为 `user`，出处是文件哈希和快照。
- 挑选（`memory/recall.py`）：候选是全部条目（不超过 80 条时）或关键词前 30 条，由调度助理（没有时是主 Agent）的模型挑出会改变计划的几条并说明原因；立项一次（`memory.recalled`），一次决策的新工单合并一次（`memory.picked`，派单时附上并记 `memory.attached`）。模型失败或不可用时退回关键词结果，记下错误。挑选花费计入主 Agent 花费。
- 使用留痕：决策的 `memory_used` 写明哪几条记忆影响了决定、怎么影响（`memory.used`，并标出这条是否确实提供给过 Agent）；AI 使用声明列出提供给 Agent 的条目、画像版本和这些用法。设计者在选题报告里写“与用户以往工作的关系”，审稿人把重复已记录的失败当作主要问题。
- 记忆目录落在 Git 仓库里时，`Memory.warnings` 提醒用户，避免私人记忆被提交公开；测试一律用临时记忆目录（`tests/conftest.py`）。
- 记忆是线索，不是证据；推翻时标为过时，不删除；用户可以真正删除。
- 以后：课题组共享、按角色分权限、合并多人的记忆。

### 审批闸门与自主度（`core/autonomy.py`）

- 工单的阶段取三者中最靠后的一个：角色下限（designer 为 topic，analyst 为 analysis，engineer 为 experiment，只交付设计核查或报告的 engineer 为 topic）、类型和交付物（引擎、最终评估是实验；写 `paper/` 或 `.tex`/`.bib` 的写作工单是论文阶段）、主 Agent 标的 `stage`。所以标的阶段只能往后推；只有审稿人能标 `review`。立项书的审批点按阶段把关，没批准就拒绝工单，并唤醒主 Agent 说明原因。
- 立项书改动（`orchestration/lab.py` 的 `_classify_changes`）：只收紧约束的改动直接生效，记 `"by": "main_agent"`；放宽约束或改目标的改动记 `lab.charter_proposal`，由平台发确认问题，用户亲自同意后才生效，记 `"by": "user"`。校验与改动顺序无关：审批点按这组改动最终的档位检查。
- 自主度档位决定立项书至少带哪些审批点；“人类决策”档里，超时默认不算用户的决定。
- 用户自己给出的内容（审批时选“我自己给出”的答复或 `own=True`、`tarlab submit` 的文档）由平台自动派审稿工单；用户答复是否采纳之前，相应审批点不算通过。回复必须以“采纳”或“不采纳”选项开头，否则被拒绝；不采纳必须写理由；“人类决策”档里是否采纳不会取超时默认。
- 论文入口：交付物路径都含 `reproduction` 的工单不受 `topic` 审批拦截（其余审批照常），选题审批定改进方向。

### AI 使用声明（`core/disclosure.py`）

- 只用账本里的记录：模型和环节、人做的决定、未采纳的审查、封存核对、审稿；证据文件是相关账本事件；指纹给证据文件和论文文件，并记下证据截至的账本序号（`ledger_seq`），账本本身一直追加，不算指纹。账本里没有的内容（引用核验）明确写“未记录”。

### 自修复通道（`evolution`）

- 用户问题：工程师在工单内解决，解决不了上报主 Agent，再由主 Agent 与用户商量。
- 个性问题：主 Agent 只在当前项目内适配，小改动直接做，大改动先告知用户。
- 共性问题：主 Agent 在平台代码的独立副本中修复并测试，然后开 issue / PR 等待开发者审核；不在运行中的平台上直接生效，当前项目先以个性适配绕过。
- 底线：不得通过降低评分标准、关闭完整性检查、篡改证据、删除失败记录或扩大权限来“修复”问题。

## 研究流程

默认骨架：立项 → 调研 → 选题（选题审稿）→ 实验设计 → 实验 → 分析 → 写作 → 终审，并设置固定检查点（选题审稿、用户设定的审批节点，由平台按工单阶段强制）。入口除了想法，还有论文（先复现）、审稿意见、查新和搁置的旧课题，各自的起始阶段和交付物不同（需求 §4）。主 Agent 可以退回之前的阶段（例如发现撞题）、开多条候选分支并行小实验后择优（§5），或跳过不需要的阶段。

## 已知局限

1. CLI 执行者内部的每条命令无法逐条拦截：只能事前用其权限模式和钩子限制，事中由内核超时和限额兜底，事后以 git 快照比对做审计。API 执行者（`tar_lab/integrations/api`）逐条判定并记录每次工具调用，但允许的程序（如 `python`）内部做什么仍然拦不住。
2. 订阅制工具的花费无法精确换算成美元：预算分两种计量，API 按美元，订阅按时长和额度。
3. CLI 会话续接不一定可靠：兜底为以工单为单位重做，因此工单要切得足够小。
4. 内核、账本、工单、权限闸门需要自研；专家内部的循环可以借用现成的 CLI、SDK 或库。

## 技术选型方向

- 底座（内核、账本、工单、权限闸门）自研。
- LangGraph 等图编排框架不作为外层：主 Agent 动态派工单比固定流程图更灵活，而且自修复不应依赖框架内部的检查点格式。
- 专家内部的执行方式可以自由选择，它们都只是执行者的一种实现。
- 以上结论在最小原型对比中验证，必要时调整。

## 原型实测（2026-11-17）

已实现的最小底座：`core/ledger.py`（SQLite 账本）、`core/workorder.py`（工单、限额、结构化结果、执行者接口）、`orchestration/kernel.py`（快照、硬超时、半程提醒、重启恢复）、`integrations/cli_agents/`（Codex、Devin 执行者）、`agents/roles.py`（角色卡和工单提示词），以及命令行 `tarlab project init`、`tarlab order add|run|status|events`。

### 执行者对比

| 项 | Codex CLI（`gpt-6.1-sol` / medium） | Devin CLI（`claude-opus-5-5-medium`） |
|---|---|---|
| 非交互调用 | `codex exec --json`，提示词从 stdin 传入 | `devin -p --prompt-file` |
| 结构化结果 | `--output-schema` 强制返回 JSON | 没有 schema 约束，回复里可能先有一段文字，从输出中提取最后一个合格的 JSON 对象 |
| 会话 ID | 事件流的第一条（`thread.started`）就带有 | 运行结束前不输出；轮询 `devin list --format json`，约 4 秒后出现 |
| 续接 | `codex exec resume <id>`，可用 | `devin -p -r <id>`，可用 |
| 用量 | `turn.completed` 报告的是会话累计值 | 导出文件 `final_metrics` 里是会话累计值 |
| 被杀尝试的用量 | 可以从 `~/.codex/sessions/**/rollout-*-<id>.jsonl` 里的 `token_count` 补回 | 导出文件只在一轮结束后写入，**补不回来** |
| 最小任务（hello.py） | 18 秒，输入 5.8 万 token（其中 4.3 万命中缓存） | 11 秒，输入 3.9 万 token（其中 3.8 万命中缓存） |
| 杀内核后恢复（素数筛工单） | 成功，2 次尝试，累计 17.6 万 token | 成功，2 次尝试，累计 12.8 万 token |

两次恢复测试都是在执行者运行中途用 `kill -9` 杀掉内核：执行者随之退出（`setpriv --pdeathsig`），没有残留进程。重启后先把未完成的工单标为中断，再按会话 ID 续接，最后通过验收。

### 主 Agent 唤醒成本

用 Codex 读一份账本摘要（约 1.5 KB）并做一次验收决策：约 1.5 万 token，耗时 8 秒。同一张工单本身用了 17.6 万 token，所以“事件驱动、只在关键时刻唤醒”的成本可以接受。

### 实测发现

- **Codex 沙箱**：依赖 bwrap 和非特权用户命名空间，而 Ubuntu 24.04 默认禁止（`kernel.apparmor_restrict_unprivileged_userns=1`），连 `workspace-write` 也无法写文件。执行者默认改为 `--dangerously-bypass-approvals-and-sandbox`，由快照、硬超时和事后审计兜底。要恢复沙箱，需要用户用 sudo 调整 AppArmor 配置。
- **不加载用户配置**：用 `--ignore-user-config` 跳过用户的插件和 MCP，每次调用的固定上下文从约 11 万 token 降到约 5.8 万。
- **用量按会话累计**：两个 CLI 续接后报告的都是累计值。账本按会话记录最新累计值，订单总用量是各会话之和，不能把每次尝试的数字相加。
- **Devin 宿主环境变量**：在 Devin Desktop 或 Windsurf 里启动的进程会继承 `ACP_BACKEND` 等变量，CLI 因此切换到宿主凭据模式，报告未登录。执行者启动前要清除这些变量（见 `HOST_ENV_VARS`）。
- **Devin 修改了 `~/.bashrc`**：首次以已登录状态运行时，自动追加了一段把 `~/.local/bin` 加入 PATH 的配置块（带 `MANAGED DEVIN BLOCK` 标记）。
- **耗时统计**：恢复时，被杀尝试的耗时按其最后一条账本事件或最后一次写文件的时间计算，防止少计限额。
- **路径**：执行者在工作区内运行，传给它的所有路径都必须是绝对路径。

### 第零版项目 A：基线对比（2026-11-17）

输入相同：原版引擎目录中的 `examples/circpack`，`gpt-6.1-sol` / medium，只跑 `investigation` 阶段，最多 2 个构思轮次，使用 Docker 容器和 Codex 订阅，两边同时运行。

| | 原版引擎（直接运行 `agsci`） | TAR-Lab（内核 → `ai-scientist` 执行者） |
|---|---|---|
| 状态 | completed，2 个构思 | done（completed），2 个构思 |
| 最终得分（半径之和，n=26） | 2.63109 | 2.63304 |
| 结果正确 | 是 | 是 |
| 估算花费（按 API 牌价估算；订阅制下实际不另付费） | 0.65 美元 | 0.57 美元 |
| 耗时 | 14.9 分钟 | 11.5 分钟 |

结论：流程已跑通，TAR-Lab 能通过工单驱动引擎，并记录得分、花费和耗时。两边各只跑了一次，而且当前改造版引擎与原版相比只多了一处 TeX 修复（不影响 `investigation` 阶段），所以得分和耗时的差异属于随机波动，不能说明哪边更强。以后做量化评测，需要每边重复多次，比较均值和方差。

### 已知不足

- 同一个工作区里有多张 Devin 工单并行时，靠 `devin list` 识别新会话可能认错，需要按工单隔离工作目录。
- 被杀的 Devin 尝试用量未知，只能按耗时计入限额。
- 订阅制执行者只能按 token 和耗时计量，无法折算成美元。

## 引擎边界：AI-Scientist-v3

TAR-Lab 只用 AI-Scientist-v3 的“想法搜索”循环（investigation）：给定一个有自动打分的任务，编码 Agent 反复提出想法、改程序、调用任务的打分脚本，保留得分最高的程序。选题、调研、消融、最终评估、写论文和评审都由 TAR-Lab 自己的角色完成，所以 `engines/ai-scientist-v3/` 已精简为只含这一循环，并在本机原生运行（不用 Docker）。删除内容见 `patches/ai-scientist-v3/README.md`。

平台与引擎的契约：

- **输入**：任务目录，包含 `task.md`、`evaluate.py`、`capture.py`、`program_0/`（格式见 `engines/ai-scientist-v3/examples/circpack`），可选的任务环境 `.venv`（候选程序用它评估）。
- **调用**：`<引擎>/.venv/bin/python -m src.investigation.cli`，作为独立进程运行，传入 `paths.task_dir`、`paths.results_dir`、`run_id`、Agent 和想法轮数。Agent 通过本地的 headless CLI（`HEADLESS_BIN`）启动，使用订阅登录。
- **输出**：运行目录（`<results_root>/<task>/<run_id>/`）中的 `events.jsonl`（`finished`/`campaign_failed`、`cost_summary`）、`best_program_manifest.json`、`attempts_history.jsonl`、`conclusions.md` 和 `ideas/`。
- **约束**：平台不导入 `src.*`。引擎有独立的环境和测试。

适配器 `tar_lab.integrations.ai_scientist`：

- `task_problems(task_dir)`：检查任务目录是否完整，平台据此放行或拒绝引擎工单。
- `AIScientistEngine` + `RunRequest`：拼出命令和环境（清除宿主机 `PYTHONPATH`，把 `codex` 链接进 `PATH`，设置 `HEADLESS_BIN` 和订阅计费）。`pipeline=True` 用于未改动的上游原版，运行它自己的 `agsci run`，只跑 investigation 阶段，关闭容器。
- `AIScientistExecutor`：内核执行者，结果里写明是否超过基线、最佳分数、最佳程序位置和引擎的最新结论。
- `load_run(run_dir)` / `tarlab engine summary <run_dir>`：汇总状态、最佳程序、结局、费用和耗时；兼容原版的嵌套布局（`investigation/`）。

## Undermind 集成

- **接入方式**：远程 MCP `https://mcp.undermind.ai/mcp`，Streamable HTTP，OAuth 授权码 + PKCE。
- **授权限制**：没有 API 密钥或服务账户，必须以某个用户的身份授权。无人值守运行时，平台需要安全保存并刷新令牌。客户端 ID 需要 Undermind 预先注册，或者使用自己托管的 CIMD。
- **工具权限**：部分工具会删除数据或无法撤销，自动运行时默认只开放读取和创建类工具。
- **平台层用途**：选题、调研、新颖性检查、寻找基线方法和数据集，结果写入 `memory`。

实现（`tar_lab.integrations.undermind`）：

- **客户端标识**：默认使用 CIMD，客户端 ID 是 `https://xdkoala.github.io/TAR-Lab/oauth/client-metadata.json`。该文档的源文件是 `deploy/oauth/client-metadata.json`，发布在 `gh-pages` 分支。改用 Undermind 预分配的客户端 ID 时，设置 `TARLAB_UNDERMIND_CLIENT_ID`。
- **回调地址**：`http://127.0.0.1:47615/callback`，必须和 CIMD 文档中登记的一致。
- **凭据存储**：`~/.config/tar-lab/undermind/credentials.json`，权限 0600，原子写入。Undermind 每次刷新都会更换刷新令牌，新令牌必须立即持久化。
- **断点恢复**：SDK 重启后既不知道令牌何时过期，也不知道令牌端点。`UndermindOAuthProvider` 会从存储中恢复过期时间，并重新发现服务器的 OAuth 元数据，这样后台任务重启后能直接刷新令牌，而不是要求重新在浏览器登录。
- **非交互模式**：Agent 使用的默认模式，从不打开浏览器。凭据缺失或已被撤销时，抛出 `LoginRequiredError`，由编排层转为人工任务。
- **工具权限**：`ToolPolicy` 默认拒绝。只读模式只放行标注了 `readOnlyHint` 的工具；读写模式额外放行明确标注 `destructiveHint: false` 的工具；删除类和没有标注的工具一律拒绝，除非显式加入放行列表。
- **审计**：每次调用（包括被拒绝的调用）都追加到 `~/.config/tar-lab/undermind/audit.jsonl`。

### 实测结果（2026-11-17）

已完成真实登录（CIMD 客户端 ID 被 Undermind 接受）。服务器提供 32 个工具，工具标注齐全，默认只读策略的判定如下：

- **放行（20 个，均标注只读）**：`get_orientation`、`list_workspaces`、`search_papers`、`find_papers_by_author`、`lookup_papers_by_metadata`、`get_paper_info`、`read_pdfs`、`inspect_*`、`get_deep_search_status`、`display_*` 等。
- **拒绝，标注为破坏性**：`launch_deep_search`、`write_file`、`delete_file`、`delete_folder`、`delete_deep_search`。
- **拒绝，名称以 `remove_` 开头**：`remove_papers_from_folder`。虽然标注为非破坏性，仍按名称规则拒绝。
- **拒绝，非只读，加 `--allow-write` 后可放行**：`create_workspace`、`create_folder`、`move_*`、`add_papers_to_folder`、`star_papers`、`unstar_papers`。

对平台设计的影响：

- **深度检索需单独放行**：Undermind 的核心能力“深度检索”（`launch_deep_search`，异步运行数分钟，可同时运行的数量有限）被标注为破坏性，在读写模式下也会被拒绝。编排层需要把它作为受预算控制的动作，显式加入放行列表；结果通过 `get_deep_search_status` / `inspect_deep_searches` 轮询获取。
- **需要专用工作区**：`search_papers`、`launch_deep_search` 等工具都需要 `workspace_id`。平台应使用专用的 TAR-Lab 工作区，或者每个研究项目各用一个工作区，不要写进用户已有的工作区。
- **调用顺序**：按 Undermind 的说明，每个会话应先调用一次 `get_orientation`。

## 待定

- 主 Agent 的具体模型组合（强模型做决策、便宜模型做巡查的搭配）。单次唤醒的成本已经实测，模型搭配还要在真实项目上比较。
- Devin 订阅条款是否允许大规模自动调用，以及额度够不够用（需要用户确认）。
- 项目目录和账本的具体结构、工单与事件的数据格式。
- 原版引擎副本的具体上游提交。
- 止损和候选筛选规则的默认阈值。
