# System Defects and Remediation Log

AI-Scientist-v3 二次开发中的系统缺陷与修复记录。建立日期：2026-11-17，北京时间。

长期目标是让系统能够发现故障、定位原因、提出修复、验证效果并保留可追溯记录。当前尚未实现通用的自动修复能力；本文件区分单次处理、可复用修复和系统级预防。

## 记录范围和当前状态

影响实验启动、执行、评估、证据保存或论文生成的基础设施及流程问题，都纳入记录。生成程序的偶发错误，如果暴露了流程无法提前检查或自行恢复的缺口，也应记录；算法得分不理想本身不等于系统 bug。

| 编号 | 问题 | 类型 | 当前状态 |
| --- | --- | --- | --- |
| FIX-001 | 生成的插桩代码向只读候选目录写入结果 | 生成代码与执行约束不匹配，暴露流程可靠性缺口 | 本次代码已修复，通用预防与恢复待实现 |
| FIX-002 | 论文阶段所用镜像缺少 pdftotext | 环境依赖缺项及前置检查缺口 | 已实现按阶段的通用依赖预检（`tar_lab/core/preflight.py`、`tarlab doctor`），有测试 |
| FIX-003 | 合法 TeX 系统目录之间的链接被拒绝 | 项目源码兼容性缺陷 | 已提交修复（e70c595）并有回归测试，未推送上游 |
| FIX-004 | 单独续跑 posthoc 时旧任务快照检查失败 | 续跑兼容性问题，根因仍需源码复核 | 已通过联合续跑绕过，未做通用源码修复 |
| FIX-008 | 统计手写、引用不核对、基线自写 | 流程缺口，改由第三方工具把关 | 已实现 `tarlab stats`、引用核对、基线清单，有测试 |

这些都是值得保留的系统工程问题，但没有证据把它们统称为可被利用的安全漏洞。上述状态来自已经完成的本地运行，不代表其他环境均已验证。

## FIX-001 只读目录写入失败

### 现象和影响

circpack 后续消融阶段生成的插桩副本在评估器调用 solution() 的路径中尝试保存结果，目标位于只读候选目录，导致对照评估失败。先前对话曾将其简称为“日志写入”，这里更准确地记录为结果文件写入。

### 原因和已做处理

生成代码的输出方式不符合评估环境约束。本次修复限定在生成的插桩副本：仅在显式提供 results_dir 时导出结果；保留原始候选、求解逻辑及公开评估器。失败产物已归档，修复后四个标准消融配置完成。

这证明本次副本可以运行，不证明后续生成代码均能避免此错误。系统已有提示和重试机制在此路径中为何未能恢复，仍需定位，不能直接断言整个项目没有相关机制。

### 后续验收要求

明确区分只读源码目录、临时目录和持久结果目录；梳理现有接口后统一输出约定。增加与真实评估权限一致的小规模预检。覆盖不显式导出时正常返回、显式导出到可写目录、错误地写只读目录、修复预算耗尽四种情况。

如引入自动恢复，应保存原始错误与修复差异，限定次数，修后重新跑正确性检查。不得通过把源码目录改成可写、吞掉异常、绕过评估或删掉失败记录来宣称解决。

## FIX-002 PDF 工具缺失

### 现象和原因

本次使用的官方基础镜像缺少论文后续检查需要的 pdftotext，论文流程因此受阻。依赖缺项直到后续阶段才暴露，增加了前面计算完成后的中断成本。

### 已做处理与边界

安装 poppler-utils，并写入本地扩展镜像构建文件：
`deploy/local/docker/codex.Dockerfile`（2026-11-18 随 Docker 一起删除，见 FIX-005）。当时可复用镜像标签为 agentic-scientist/agent-cli:codex-0.169.0-pdf。论文随后成功编译并完成检查。

修复作用于本地扩展镜像，不能据此称官方基础镜像已修复。该 Dockerfile 的基础镜像仍使用 latest，不能保证未来重新构建完全一致。

### 后续验收要求

按照实际启用的阶段，提前检查所需工具是否可用；未启用论文阶段时避免无关依赖阻止实验。缺项应给出具体工具、失败阶段和安装或重建办法。验证缺失及具备工具两条路径，并区分临时安装与已保存到镜像的修复。

### 通用预检（2026-11-21）

`tar_lab/core/preflight.py` 列出每个阶段需要的宿主工具：git、各执行者的 CLI（Devin 还要求已登录）、TeX Live、poppler 的 pdftotext/pdffonts/pdfinfo/pdfimages/pdftoppm、绘图环境，以及可选的 Graphviz 和 arXiv 用的 TeX Live 2025。每项写明哪些角色需要它和安装办法。

- 项目运行进程启动时检查全部项目，结果记入账本（`lab.preflight`），缺项立即通知用户，不必等到用到它的阶段。
- 主 Agent 派发某个角色的工单时只检查这个角色需要的项目；有缺项就拒绝这张工单，理由里写明缺哪个工具、哪个阶段需要、怎么安装，其他阶段照常运行。可选项只警告，不拦工单。
- `tarlab doctor` 打印全部检查结果。
- 测试覆盖了缺项和齐全两条路径（`tests/test_preflight.py`）。

本机已不再使用 Docker 镜像（FIX-005），工具都装在宿主机或 `.tools/`，所以不再区分“临时安装”和“写入镜像”。

## FIX-003 TeX 路径检查误判

### 现象和原因

Debian 将 /usr/share/texmf/web2c/texmf.cnf 链接至 /usr/share/texlive/texmf-dist/web2c/texmf.cnf。两个目录均在允许范围，但原检查要求链接解析后仍属于同一个允许根目录，错误拒绝了合法输入。

### 已做处理与验证

同时修改宿主编排器和独立检查脚本：原始路径须位于允许目录，已存在路径解析后的目标也须位于允许目录集合，允许合法根目录之间的跳转，继续拒绝越界。

涉及项目文件：

- engines/ai-scientist-v3/src/orchestrator/paper_step.py
- engines/ai-scientist-v3/src/agents/skills/validate-paper/scripts/validate_compile_inputs.py
- engines/ai-scientist-v3/tests/paper/test_paper_step_evidence_latex.py

补丁曾作为提交 e70c595 应用（2026-11-18 起论文阶段已随引擎精简删除，见 FIX-005）。已补测试覆盖跨允许目录链接、链接到外部文件、从未批准位置链接到允许文件。相关测试 13 项通过；当时完整测试结果为 2207 passed、1 skipped，Ruff 和 Mypy 通过。这些是此前修复的验证记录，本次建档没有重新运行测试。

### 后续维护

保留现有改动，核查两套实现的一致性。只有在新改动影响此路径时补充验证，禁止直接关闭路径检查。

## FIX-004 旧任务续跑快照不匹配

单独续跑 posthoc 时，旧任务严格快照检查把运行环境文件计入比较，触发失败。核对任务源码一致后，使用 posthoc,paper 联合续跑路径完成任务，没有改写快照摘要。

当前只记录为绕过方案。后续应检查任务快照的文件边界及不同续跑路径的一致性，复现后再决定修复。不能通过随意排除文件、更新摘要或放松完整性检查消除报警。本轮优先处理 FIX-001 和 FIX-002，此项另行排期。

## FIX-005 引擎精简并改为原生运行（2026-11-18）

- **类别**：架构调整，不是缺陷修复。
- **原因**：平台其余部分都在本机运行，只有引擎跑在 Docker 里，而且主 Agent 实际只用得到引擎的想法搜索循环。容器还带来两个问题：容器里没有 GPU 运行时，引擎只能用 CPU；容器主目录 `.agent_home` 里有一份 Codex 登录凭据，放进工作区后差点被快照提交进 git。
- **修改**：`engines/ai-scientist-v3` 只保留 investigation 循环，删除流水线、任务起草、消融、事后分析、上游最终评估、写论文、外部评审、harness 评估、容器、并行 worker、版本快照和网页查看器，详见 `patches/ai-scientist-v3/README.md`。新增 `paths.task_python`，候选程序用任务自己的环境评估。TAR-Lab 适配器改为直接调用 `python -m src.investigation.cli`；论文编译改用本机 Tectonic。FIX-003 所在的论文阶段已删除。
- **验证**：引擎剩余 103 个测试、平台全部测试、ruff 和 mypy 通过；用真实 Codex 在本机跑通 circpack（见提交说明）；Project B 的论文副本用 Tectonic 编译成功。
- **剩余风险**：不再与上游同步；原生运行时 Agent 与本机共享文件系统和登录状态，没有容器隔离，安全边界与 TAR-Lab 其他执行者相同。
- **回退**：`git revert` 本次提交；上游原版仍在 `engines/ai-scientist-v3-original/`。

## FIX-006 论文改用本机 TeX Live 编译并增加投稿前检查（2026-11-18）

- **类别**：缺陷修复（构建环境与投稿环境不一致）。
- **原因**：FIX-005 之后论文只用 Tectonic 编译。Tectonic 基于 XeTeX，而 arXiv 和会议系统用 TeX Live 的 `pdflatex`：字体加载和断行不同（例如 IEEEtran 在 `pdflatex` 下用 Times 类字体），本地页数、溢出和字体嵌入的结果不能代表投稿时的结果；也没有任何检查能发现未定义引用、未嵌入或 Type 3 字体、超页和匿名泄露。
- **修改**：在 `../.tools/texlive/2026` 无 sudo 安装 TeX Live 2026（scheme-full，不含文档和源码，4.9 GB，清华 CTAN 镜像，安装命令见 README）。`tar_lab/tools/tex.py` 的引擎顺序改为本机 TeX Live（`latexmk -pdf -no-shell-escape`，可用 `TARLAB_TEXLIVE_BIN` 覆盖）→ `PATH` 上的 `latexmk`/`pdflatex` → Tectonic；`build.log` 第一行和 `TexBuild.engine` 写明所用引擎。新增 `tar_lab/tools/paper_check.py` 和 `tarlab tex check`：去掉编译产物后在临时副本中编译，检查日志（错误、未定义引用、缺失文件、>1pt overfull、字体替换）、`pdffonts`、`pdfinfo` 页数、`.bib` 键和字段，可选匿名检查，有 FAIL 时退出码为 1。写作和评审指南要求运行该检查。
- **验证**：ruff、mypy、全部测试通过（新增 `tests/tools/`，需要真实 TeX 的测试在无安装时跳过）。IEEEtran 小论文：10 项全部 PASS，`pdffonts` 显示 NimbusRomNo9L（Times）全部嵌入，无需额外宏包。Project B 论文副本（`/tmp` 中）：编译通过，19 个字体全部嵌入、6 页；WARN 为 3 个 bib 条目缺年份和匿名检查（作者栏、引用的第三方 GitHub 链接）。人为加入未定义引用和缺失图片的副本被判为 FAIL，退出码 1。
- **剩余风险**：arXiv 当前默认 TeX Live 2025，本机是 2026，个别宏包版本可能不同；匿名检查是关键词启发式，会把引用的第三方 GitHub 链接也报为 WARN；参考文献起始页只是尽力识别。
- **回退**：`git revert` 本次提交；删除 `../.tools/texlive` 后会自动退回 `PATH` 上的 TeX 或 Tectonic。

## FIX-007 第一版项目 B 重跑暴露的四个问题（2026-11-22）

- **类别**：通用预防（不是运行中的人工修复；运行中人工修复 0 次）。来源：`projects/v1-b-world-model`，24 小时期限内 5.4 小时跑完，44 张工单。
- **现象和原因**：
  1. 封存检查报 `eval/final/sealed-order.json` 有改动。工程师写的协议要求评估开始时在 `eval/final/` 里新建一个授权文件，平台把新文件算作封存被改动。审稿人核实它不影响分数，但这是协议设计和平台说明的缺口：说明里没禁止评估运行时写封存目录，报告也不区分新增和修改。
  2. S13 泛化测试因记录提示的代码写死了 S11 的坐标而作废；分析脚本第一次运行时序列化 NaN 崩溃，经主 Agent 裁定后对已保存结果重新分析一次。两者都只在封存之后才暴露，因为封存前没有要求在每个环境上完整试跑评估和分析。
  3. 论文只引用 7 篇文献，没有引用主要的世界模型方法；`tex check` 没有任何相关提示。
  4. 设计反复多轮（v2 到 v5.1，中途审稿 7 次），主 Agent 没有轮次上限，状态里也看不到已经做了几轮；审稿工单的 `review` 类别没有记进账本。
- **修改**：
  1. 工程师说明和最终评估工单提示：评估运行时不得在 `eval/final/` 新建或修改文件，输出只写 `results/final/<工单号>/`。`seal.change_kinds` 把改动分成新增、修改、删除，写进 `eval.verified`、`SEAL.json` 和通知。
  2. 封存前必须有通过的试跑记录 `eval/final/dry_run.json`（每个划分或环境一项 `runs`，加 `analysis`，全部 `ok: true`），并且由 `tarlab final stamp` 记下的 `eval/final/` 哈希与当前一致，否则 `seal.problems` 拒绝封存。工程师说明要求试跑时检查环境相关常量是否从各环境读取、指标是否有限、分析能否写出结果。新增 `tarlab final check|stamp`。
  3. `tex check` 新增 `citation count`：6 页及以上少于 15 篇、更短少于 8 篇时 WARN（`--min-citations` 可改）。写作和审稿说明要求相关工作覆盖最近的先行工作和领域内的标准方法与基线。
  4. 主 Agent 规则：同一方案最多两轮审稿和修改，之后冻结（剩余问题写进局限性）或换方向；状态新增 “Design rounds”（设计工单和中途审稿的数量与耗时）。中途审稿只列阻塞问题，最多 5 条，不新增实验组和指标。审稿类别记入工单参数。
- **验证**：ruff、mypy 通过，218 个测试全部通过（新增试跑缺失、失败、过期，改动分类，引用数量，设计轮次计数）。`tarlab final check` 在第一版项目 B 的工作区上正确报出缺少试跑记录。
- **剩余风险**：试跑记录由工程师自己写，平台只核对格式、结果标记和文件哈希，不能证明检查做得充分；引用数量下限是粗略经验值；轮次上限是给主 Agent 的规则，不是硬性限制。
- **回退**：`git revert` 本次提交。

## FIX-008 统计、引用和基线改由第三方工具把关（2026-11-22）

- **类别**：通用预防，对应 `docs/improvement_plan.md` 的 T1–T3（不是运行中的人工修复）。来源：第一版项目 B 的工作区和两份审稿意见。
- **现象和原因**：
  1. 统计全由 agent 手写：`code/` 里 10 个脚本各写一份 Holm 校正、bootstrap 等；封存后的分析因 NaN 崩溃。平台没有提供统计工具，也没有要求用现成的库。
  2. `tex check` 只检查 bib 条目字段是否齐全，不核对文献是否真实存在、标题和作者是否对得上、是否已撤稿。
  3. 基线和世界模型都是自写代码，没有比较或引用主要基线；S13 作废也源于自写代码的错误。说明里只要求记录复用代码的来源，不要求优先复用，封存时也不检查。
- **修改**：
  1. 图表环境加入 statsmodels（锁文件重新生成，其余版本不变）。新增 `tar_lab/figures/runtime/tarlab_stats.py` 和 `tarlab stats run`：按 `analysis/stats.toml` 计算，scipy 做检验和区间，statsmodels 做多重比较校正，以种子为单位，多个环境时用分层 bootstrap，坏数据直接报错，输出带输入哈希和库版本。原计划用 rliable，但它要求 `arch<8`，而 arch 7.x 和 pandas 3 不兼容（导入即报错），所以用 scipy 的 bootstrap 实现同样的 IQM 与分层 bootstrap。预检会发现缺 statsmodels 的旧环境。分析员和工程师说明要求用它。
  2. 新增 `tar_lab/tools/refcheck.py`、`tarlab refs check`，并作为 `tex check` 的 `references` 项（默认开启，`--no-verify-refs` 跳过）：Crossref（含 Retraction Watch 撤稿）、OpenAlex（含 `is_retracted`）、arXiv、Semantic Scholar、DBLP。处理了两个实际遇到的情况：Crossref 给撤稿论文标题加 `RETRACTED:` 前缀；OpenAlex 把 arXiv 号归到改名后的期刊版本（DreamerV3），此时再查 arXiv。arXiv API 限流严重（一次 429 等了 88 秒），所以 arXiv 论文先经 OpenAlex 按 DataCite DOI 查；同一来源在一次检查里失败两次后不再请求。本机访问 DBLP API 会被反爬页面拦下，作为可选来源自动跳过。
  3. 新增 `tar_lab/core/baselines.py`、`tarlab baselines check [--online]`：封存前必须有 `eval/final/baselines.toml`（官方仓库和完整提交号和许可证、库和确切版本和许可证，或自行实现的理由、所依据的工作和一致性复现证据，或 `none` 加理由），`seal.problems` 缺了就拒绝封存。`--online` 到 GitHub 核对仓库、提交和许可证，到 PyPI 核对版本；GitHub 匿名额度用完时（每小时 60 次，本机实测已用完）改用 `git ls-remote` 确认仓库存在，并提示设 `GITHUB_TOKEN`。设计、工程、审稿说明要求基线来自官方实现或通用库。
- **验证**：ruff、mypy 通过，229 个测试全部通过（新增 11 个）。在第一版项目 B 的真实数据上：`tarlab stats` 用配对 t 检验和 Holm 校正，复现了论文里的 p 值（0.2014、0.219、0.645）和校正后的 p 值（0.6042、0.6042、0.645），完全一致；`tex check` 的 `references` 项把 7 条引用全部核实，用时约 8 秒；`tarlab final check` 正确报出缺少 `baselines.toml`。用一组人造条目实测：撤稿论文、作者错误、编造的标题、只有网址的软件，分别判为撤稿、不一致、查不到、无法核实。
- **剩余风险**：引用核对只能证明文献存在、标题和作者对得上，不能证明论文引用它的理由正确。数据库没收录的真实文献会被判为“查不到”，需要补 DOI 或 arXiv 号。统计模块只覆盖常见的两组比较，更复杂的设计（如混合效应模型）仍需 agent 自己写，并在审稿时检查。基线清单由工程师填写，“一致性复现”是否充分要靠审稿人判断。
- **回退**：`git revert` 本次提交，并用旧锁文件重新运行 `tarlab figures setup`。

## FIX-009 投稿场所、审稿校准改用公开数据，云 GPU 接口（2026-12-04）

- **类别**：通用预防，对应 `docs/improvement_plan.md` 的 T4–T6（不是运行中的人工修复）。
- **现象和原因**：
  1. 用户说“达到 CCF B”时，主 Agent 只能凭记忆说哪些会议算 CCF B、什么时候截稿。平台有 `templates/venues/README.md` 的表格，但只给人看，agent 拿不到截稿日期。`tex check` 的页数上限只能手填，而且只按含参考文献的总页数算，不适用于“正文 9 页 + 参考文献”的会议。
  2. 两位审稿人给项目 B 打了 5 分和 6 分，用的是笼统的 1–10 分，没有会议的真实刻度作参照（ICLR 2026 实际用的是 0、2、4、6、8、10）。
  3. 本机 8 GB 显存只够 workshop 规模，但平台没有任何租用算力的接口和花费规则。
- **修改**：
  1. 新增 `tar_lab/tools/datacache.py`：公开数据下载一次，缓存在 `~/.cache/tar-lab/data/`，记下来源 URL、SHA-256 和下载时间；刷新失败时用旧副本并标明过期。
  2. 新增 `tar_lab/tools/venues.py`、`templates/venues/index.toml`、`tarlab venue list/show`：合并 ccfddl 的截稿数据（转成 UTC，AoE 即 UTC-12）和本地模板索引，CCF 等级两边不一致时以本地（第 7 版目录）为准并提示（ccfddl 把 IJCAI 记为 A 的情况已在测试中覆盖）。立项时主 Agent 拿到“未来一年 CCF A/B 人工智能方向的截稿列表”（`venue.brief`），立项书写好后平台查一次目标会议并记进账本（`venue.facts`），出现在主 Agent 每次决策的项目状态里，并给出项目自己的截止时间；目标会议改了会重查；查询失败只记录不中断。指定的年份已过截稿时给出提醒，workshop 会提醒等级只适用于主会。主 Agent 说明要求截稿和等级只用这些数据。`tex check --venue` 按索引套用页数（新增“正文页数”检查：参考文献标题必须在第 N+1 页或之前出现，正好在第 N+1 页时提醒人工确认）和匿名检查。写作者和审稿人说明已更新。新增依赖 PyYAML 6.0.4（解析 ccfddl 的 YAML）。
  3. 新增 `tar_lab/tools/calibration.py`、`tarlab review calibrate`：OpenReview API 对匿名请求一律返回 `ChallengeRequiredError`（本机实测，搜索接口除外），所以分数改用 Paper Copilot 的 paperlists（OpenReview 的公开记录，大文件走 Git LFS，先试 LFS 地址，再试 raw 地址，识别 LFS 指针）。输出打分刻度、录用率、各平均分段的录用率、最相似的投稿（标题、关键词、摘要的 TF-IDF）及其分数和结果；拒稿公开得少（如 NeurIPS）时提示录用率偏高。配了 `OPENREVIEW_USERNAME`/`OPENREVIEW_PASSWORD` 时登录后取最相似 5 篇的审稿正文、元审稿和决定。审稿人说明要求终审先校准，用会议自己的刻度打分，并说明最接近哪些投稿、这个分数对应的录用率。
  4. 新增 `tar_lab/core/compute.py`：提供方接口（报价、启动、状态、终止）、本机提供方、`compute.toml` 规则（默认不启用、单项目上限 0、单次最长 4 小时、每次都要审批）、`authorize`（最坏花费 = 单价 × 时长上限，必须同时在项目剩余预算和单项目上限之内）、账本事件 `compute.lease_started/ended`、`compute_spend`（未结束的租用按小时累计，不超过时长上限）和 `open_leases`。`project_spend` 已把租用花费算进项目花费。`tarlab compute status/quote`。
- **验证**：ruff、mypy 通过，251 个测试全部通过（新增 22 个）。真实数据：ccfddl 388 个会议，`venue show IJCAI 2027` 给出 CCF B、2027-01-12 截稿和本地模板；在第一版项目 B 的论文上 `tex check --venue ICLR` 判定“正文到第 9 页，限 9 页另加参考文献”并自动做了匿名检查；`review calibrate --venue "ICLR 2027 workshop"` 用 ICLR 2026 的 19814 篇投稿（刻度 0–10 偶数，录用率 39.1%，平均分 5–5.5 段录用 57%），找到的相似投稿包括 Sparse Imagination、PO-Dreamer 等世界模型规划论文，用时约 9 秒。用 Devin 当主 Agent 实测立项提问（“帮我完成一篇世界模型的论文，要求达到 CCF B”）：它给出的目标会议选项是 IJCAI 2027（2027-01-12 截稿，7 页 + 2 页参考文献）和 ECAI 2027（2027-04-15），都和 ccfddl 数据一致。
- **剩余风险**：ccfddl 由社区维护，可能有错或滞后，只覆盖会议；期刊只覆盖模板索引里的几种。索引里的页数和匿名规则要和 `SOURCE.md` 同步维护。Paper Copilot 的数据没有声明许可证，只在运行时下载、不随仓库分发；各会议公开的字段不同。OpenReview 登录取审稿正文的代码只用模拟响应测过，没有账号实测。TF-IDF 相似度比较粗，会混进只是用词相近的论文。云 GPU 只有接口：没有服务商适配器，工单也还不能申请算力，`machine.describe` 仍告诉 agent 只有本机。
- **回退**：`git revert` 本次提交；`~/.cache/tar-lab/data/` 可以直接删除。

## FIX-010 只用 API 模型真跑到选题审批，含一次中断（2026-12-04）

- **类别**：验收运行（§15 完整验收第 1–3 条，第一版硬性门槛 6 的前半段），运行中发现一处平台缺陷。
- **设置**：项目目录 `projects/v1-api-b-world-model`，需求沿用项目 B 原题，预算 $10、期限 24 小时（立项问题由开发者代答）。`TARLAB_MAIN=api`、`TARLAB_TIERS=high=api,medium=api,low=api`、`TARLAB_DISPATCHER=none`、`TARLAB_FALLBACK=none`，Codex、Devin 都设为不可用，只有 OpenAI `gpt-6.2-sol`（Responses 接口）一个档案。经 C4 的接口（`projects.create/advance/answer/confirm/run`）驱动。
- **过程**：立项提问 3 个 → 回答 → 立项书确认 → 调研。调研工单跑到第 2 分钟时 `kill -9` 运行进程；工单子进程随之因管道断开退出。重启后内核记 `order.interrupted`（找回了第 1 次尝试的用量），从工作区现状开第 2 次尝试并完成。之后主 Agent 并行派出候选选题设计和一次 Undermind 深搜，再并行派出选题审稿和“各组确实执行不同计算”的工程核查，最后写选题报告并发起选题审批（`q168-1`），停在审批点。
- **结果**：6 张工单全部由 `api` 执行，各完成一次，没有重复；主 Agent 调用 8 次，都记了模型名和用量；总花费 $1.36（没有未定价的调用）；用时约 40 分钟。用真实密钥值在项目目录和运行日志里检索，0 处命中。
- **发现的缺陷**：`TARLAB_CODEX_BIN`/`TARLAB_DEVIN_BIN` 指向不存在的文件时，平台仍认为该 CLI 可用。已修复（7adc618）并有测试。
- **没有覆盖的**：不是干净容器（本机装有 TeX Live，所以 C6 的降级只由测试覆盖）；本机 NVIDIA 驱动版本不匹配，平台检测不到 GPU，主 Agent 因此在方案里加了 CPU 回退；一次邮件通知因 SSL 握手失败没发出（`notify.failed`，之后的通知正常），属于外部偶发问题，平台已按设计记录并继续运行。

## FIX-011 从 wheel 安装后找不到会场模板（2026-12-06）

- **类别**：打包缺陷，通用平台缺陷。
- **触发条件**：用 `uv build` 构建 wheel 并安装到干净环境后，调用 `venues.local_venue`、`venues.facts` 或 `venues.intake_brief`。
- **错误信息**：`FileNotFoundError: .../site/templates/venues/index.toml`。
- **影响**：立项时写会场简介就会失败；写作者说明里的模板目录也指向不存在的位置。从源码目录运行不受影响，所以此前的测试和真跑都没有发现。
- **根因**：会场模板放在仓库根目录的 `templates/venues/`，不在 `tar_lab` 包里，wheel 不会带上；代码按 `parents[2]` 从仓库根目录找它。
- **修改**：模板移到 `tar_lab/templates/venues/`，在 `pyproject.toml` 里列为 package data，`venues.py` 和 `agents/guides.py` 改从包内读取。AI-Scientist 引擎本身不在包里，所以引擎示例目录不存在时，工程师说明不再给出这个路径，改为说明本副本未安装引擎、应报告 `needs_help`。
- **验证**：新增 `tests/test_wheel.py`：先构建 sdist，再从 sdist 构建 wheel，解压后在隔离的 `$HOME` 和 XDG 目录下导入解压出的包，检查会场查询、立项简介、目标会议事实、模板目录和工程师说明。修复前这个测试复现了上面的错误，修复后通过；ruff、mypy 和 278 个测试全部通过。
- **剩余风险**：从 wheel 安装时，引擎执行者（`ai-scientist`）和 `.tools/` 下的本地工具链仍然只能在源码目录里使用。

## FIX-012 主 Agent 能绕过审批闸门（2026-12-07）

- **类别**：可信与权限缺陷，通用平台缺陷。来源是外部审查意见，已在代码里逐条复现。
- **问题 1**：主 Agent 在一次决策里输出 `autonomy=autonomous` 加 `approval_points=""`，“人类决策”档的立项书就变成无审批点的全自主档。原因：`_change_charter` 逐条处理改动，校验审批点时用的已是刚改过的档位；“用户确认后才改”只写在提示词里。追加预算、延长期限同样可以绕过。AI 使用声明还把所有立项书改动都算作人的决定。
- **问题 2**：`stage_of` 只认少数交付物，其余以主 Agent 标的 `stage` 为准，没标就算 `survey`。所以不标阶段的 designer、analyst，以及只写 `code/`、自标 `survey` 的 engineer，都能绕过选题和实验方案审批；任何角色自标 `review` 也不受任何闸门约束。审查意见里“结论审批之前的分析没被拦住”不成立：`claims` 在分析之后才问，只拦论文阶段。审查意见建议的“designer 归设计阶段”也没有照搬，因为选题候选本身由 designer 在选题批准前写，那样会卡死正常流程，所以 designer 的下限定为 `topic`。
- **修改**：`orchestration/lab.py` 新增 `_classify_changes`：收紧的改动直接生效；放宽约束或改目标的改动由平台发确认问题（`lab.charter_proposal`），用户亲自同意才生效，超时默认不同意；校验与顺序无关。`charter_changed` 记录 `by`，声明里分开列。`core/autonomy.py` 的 `stage_of` 改为取角色下限、交付物和标注阶段中最靠后的一个。主 Agent 提示词同步修改。
- **验证**：新增测试复现上面的攻击（不生效并发出确认问题；同意后生效，声明记为用户的决定；拒绝或超时不生效）、收紧直接生效、顺序无关的校验、各角色的阶段下限；调整了 3 个依赖旧行为的测试。ruff、mypy 和 302 个测试全部通过。
- **剩余风险**：用户在消息里主动要求放宽时，平台还会再确认一次。designer 在选题批准前仍能写较细的方案草稿，但实验、分析和论文阶段都会被拦住。

## FIX-013 第二版的五处可信与稳健性缺陷（2026-12-07）

- **类别**：通用平台缺陷。来源是外部审查意见；第六条（审查用户决定的工单不受预算闸门约束）经测试不成立：`kernel.submit` 只登记工单，预算用完时启动工单这一步会被拦住，工单停在 pending。
- **用户是自己作答还是选了选项**：原规则是“超过 12 个字且不含任何选项原文就算自己作答”，“我选择 B，因为它更可行一些”这类回答会被误判，每次多派一张 30 分钟的审稿工单，还会卡住闸门。改为显式判断：平台给可由用户自定的审批加一个“我自己给出”选项，只有选了它（回答以它开头）或传 `own=True`（`tarlab reply --own`、`projects.answer(own=True)`）才算用户自己的内容。只选这个选项、不写内容会被拒绝。
- **是否采纳审查的问题**：这个问题没有 `point`，所以“人类决策”档下超时也会默认采纳，等于由 AI 替人拍板；改为按它审查的审批点判断，超时就暂停。直接回复“不采纳（请写明理由）”时，记下的理由就是选项文字本身；改为没写理由就拒绝这次回复，写了理由只记理由。超时默认采纳的情况在账本里注明 `auto`。
- **科研记忆**：一个条目文件写坏了或多一个字段，整个记忆就读不了，立项和派单都受影响。改为跳过读不了的文件，忽略未知字段（改写时保留），记 `memory.problems` 并通知用户；`tarlab memory` 命令把问题打印到 stderr。
- **声明里给账本算指纹**：账本一直追加，导出这一步本身也会记进账本，导出后指纹马上对不上。改为给证据文件算指纹，并记下证据截至的账本序号，可以从账本重新生成证据文件核对；证据文件按字节写出，保证和指纹一致。
- **论文入口**：复现实验也被选题审批拦住。改为交付物路径都含 `reproduction` 的工单不受选题审批拦截，选题审批改为决定改进方向；“人类决策”档的实验方案审批照常拦截。路径由主 Agent 填写，平台无法核实是否真的是复现；但项目要复现的论文是用户自己选的，花费也受预算闸门约束。
- **验证**：新增和调整的测试覆盖了以上各点，包括复现原来的误判、从账本重新生成证据文件并比对指纹。ruff、mypy 和 306 个测试全部通过。

## FIX-014 设计核查的阶段豁免过宽，是否采纳审查只认原文（2026-12-07）

- **类别**：通用平台缺陷。来源是对 FIX-012、FIX-013 的复审意见。
- **设计核查的豁免**：工程师工单的交付物“都在 `design_check` 下或都在 `reports/` 下”就算选题阶段，而选题阶段不受审批拦截。`{"role": "engineer", "deliverables": ["reports/ablation_results.md"]}` 因此能在选题批准前跑实验。改为只认每个交付物路径都含 `design_check` 的工单（如 `reports/design_check.md`），主 Agent 的提示词同步改了。
- **是否采纳审查**：原来只有一字不差地回复“采纳审查意见”才算采纳，回复“采纳”“好的，按审查改”“adopt”都被记成不采纳，回复本身还被当作理由写进 `user.override`，最后出现在 AI 使用声明的“未采纳的 AI 审查意见”里。终端界面点选项不受影响，`tarlab reply` 和 `projects.answer` 的自由文本会出错。改为显式判断：以不采纳选项开头的算不采纳（必须写理由）；以采纳选项、“采纳”或“adopt”开头的算采纳；两者都不是就拒绝这次回复，提示用户选一个。
- **剩余风险**：写作者把论文正文写成 `reports/` 下的 Markdown（如 `reports/paper_draft.md`）时判为调研阶段，不受“结论和主张”审批拦截。真正的论文（`paper/`、`.tex`、`.bib`）照样会被拦住；写作者在选题批准前本来就要写 `reports/topic_summary.md`，不能把它的 `reports/` 产物一律归为论文阶段。

## FIX-015 导入时 Bearer 令牌漏遮，批量目录里的汇总文件读不到（2026-12-08）

- **类别**：通用平台缺陷（`tarlab memory import`，0.2.1）。来源是对 0.2.1 的复审意见。
- **Bearer 令牌**：通用的“名字: 值”规则先于 Bearer 规则执行，把 `Bearer` 这个词当成值遮掉，令牌本身原样留下：`Authorization: Bearer abcdef1234567890abcd` 变成 `Authorization: [masked] abcdef1234567890abcd`。32 位以上的令牌和 JWT 被别的规则遮住，8 到 31 位的不会；README 和脚本里的 curl 示例正是这种写法。改为先处理 `Authorization` 头里的 Bearer、Basic、token（值一律遮），再处理别处带数字的 Bearer/Basic/token 值；通用规则不再把这三个词当成值。顺带修了误遮：原来正文里的 “token embeddings” 会变成 “token [masked]”，现在不带数字的值保留（“Basic authentication” 同理）。
- **汇总文件**：文件超过 8 个的目录整个当作批量输出，只读一个样本，“先读文档和汇总”的规则只用在其他目录。`results/` 下有 12 个 `run_XX.json` 和一个 `summary.json` 时只读了 `run_00.json`。改为批量目录里以 README 开头或文件名（不看目录名）含汇总词的文档和数据文件照常读，样本另选；这样的文件超过 2 个时（如每次运行都写的 `task_result_XX.json`）仍按批量输出处理。
- **验证**：`tests/test_memory.py` 新增上述写法的遮蔽用例、不误遮的正文用例、批量目录里的汇总和 README、多个汇总名按批量处理；全部检查通过。
- **剩余风险**：遮蔽只按常见写法匹配，不能保证遮住所有密钥；导入私人材料前用 `--dry-run` 看一遍发给模型的内容。

## FIX-016 平台补丁获批后仍要求用户手动安装（2026-12-13）

执行工单只能写研究工作区，原先主 Agent 缺少发布已批准平台补丁的入口。现在工程师在隔离副本制作并测试补丁，主 Agent 通过 `ask_user.kind=platform_patch` 提交 Python 源文件补丁。审批显示工作区相对路径、受影响文件和 SHA-256。运行器在收到该问题的明确人工同意后，按保存的前后内容安装，并用独立解释器校验导入和安装路径。基线变动会阻止安装，安装验证失败时恢复原文件。事件和复核材料保存在项目账本及 `maintenance/blobs`。默认答案为拒绝。

已记录的同一补丁审批可由维护入口 `tarlab apply-approved-patch PROJECT QID` 重试。服务重载由项目根据工单和租约单独安排。回归见 `tests/orchestration/test_platform_patch.py`。

## 自动修复能力的建设顺序

1. 先让错误可复现、可分类，并有明确的输入输出约定。
2. 增加廉价预检，在正式计算前发现常见问题。
3. 对明确且局部的问题开放有限次数的自动修复，保留原始程序和差异。
4. 在隔离副本中验证功能、结果正确性和现有边界，失败则停止或回退。
5. 将通过验证的案例沉淀成回归测试和修复记录，再考虑扩大自动处理范围。

自动修复不能以改变科学目标、降低评分标准、篡改证据或扩大权限为代价。新增修复规则也需有适用条件，不能把某次实验的特殊处理无条件推广。

## 后续记录字段

每项记录应包含：编号、日期、类别、触发条件、错误信息及证据位置、影响、已确认根因或待验证假设、修改文件及差异、验证结果、修复作用范围、剩余风险、恢复或回退办法、执行者和版本标识。敏感凭据不得写入记录。只有本次运行成功时，状态应写“单次修复”，不能写“系统级预防完成”。

## 依据与交接

- [本次运行报告](../../deliverables/2026-11-17_circpack26/report/circpack-run-report.txt)（仓库外，仅本地可用）
- [交给其他 agent 的提示词](maintenance/fix-task-prompt-2026-11-17.txt)
- [原运行证据](../../runs/circpack/codex/20261116_143042/)（仓库外，仅本地可用）

交接人员应先检查当前工作区及已有改动，不要默认以上历史状态就是交接时的最新状态。
