# TAR-Lab 改进方案

本文记录已经决定要做、分步推进的平台改进。每项写明依据、做法和状态；做完后在状态里写上提交号，验证细节写进 `docs/system_defects_and_remediation_log.md`。

## 一、借助第三方的工作

**原则**：容易出错、出错后又难以发现的环节，交给成熟的工具或权威的数据源；agent 负责调用和判断。选题、假设、实验设计和结果解读仍由 agent 负责，并由不同模型交叉审稿。外部工具只提供事实、计算和规范，不替 agent 下科学结论。

**已经借助第三方的**：文献检索（Undermind、OpenAlex、Semantic Scholar、arXiv），图表（matplotlib、Graphviz），排版和投稿检查（TeX Live、poppler、arXiv 用的 TeX Live 2025）。

### 优先：已在项目 B 中出过问题

| 编号 | 内容 | 依据 | 做法 | 状态 |
|---|---|---|---|---|
| T1 | 统计检验改用现成的统计库 | 第一版项目 B 的 `code/` 里有 10 个脚本各自手写统计（Holm 校正、bootstrap 置信区间等）；封存后的分析因 NaN 崩溃 | 平台提供统一的统计模块 `tarlab_stats` 和声明式的 `tarlab stats run`，底层用 scipy.stats 和 statsmodels（多重比较校正），种子少时用 IQM 与分层 bootstrap；以种子为统计单位，缺数据或非有限值默认直接报错。rliable 与 pandas 3 不兼容，改用 scipy 实现同样的方法 | 已完成（FIX-008） |
| T2 | 参考文献逐条和权威数据核对 | `tex check` 原来只检查 bib 字段是否齐全；编造或张冠李戴的引用是 AI 论文的常见硬伤 | 用 Crossref（含 Retraction Watch 撤稿数据）、arXiv、OpenAlex、Semantic Scholar、DBLP 核对每条文献的存在性、标题、作者和年份，作为 `tex check` 的一项，也可单独运行 `tarlab refs check` | 已完成（FIX-008） |
| T3 | 基线优先用官方或成熟实现 | 项目 B 的世界模型和训练代码全部自写，论文没有比较或引用主要基线；S13 作废也源于自写代码的错误 | 设计、工程和审稿说明要求主要基线来自官方仓库或通用库，自行实现须说明理由并做一致性复现；封存前必须有 `eval/final/baselines.toml` 记录每个基线的来源、提交和许可证，`tarlab baselines check --online` 通过 GitHub 和 PyPI 核实 | 已完成（FIX-008） |

### 其次：实现“CCF B”这类目标时需要

| 编号 | 内容 | 做法 | 状态 |
|---|---|---|---|
| T4 | 投稿场所信息改用公开数据 | ccfddl（ccf-deadlines）的截稿数据加上 `tar_lab/templates/venues/index.toml`（CCF 第 7 版等级、页数、匿名、模板）；`tarlab venue list/show`；立项提问拿到真实截稿列表，目标会议的事实记进账本给主 Agent；`tex check --venue` 套用页数和匿名规则 | 已完成（FIX-009） |
| T5 | 用 OpenReview 校准审稿 | OpenReview 对匿名请求要求人机验证，所以分数改用 Paper Copilot（papercopilot/paperlists）整理的 OpenReview 公开记录：打分刻度、各分数段录用率、最相似投稿及其分数和结果；配了 OpenReview 账号时再取这些投稿的审稿正文。`tarlab review calibrate`，终审必须先校准 | 已完成（FIX-009）；审稿正文需要账号，未实测 |
| T6 | 云 GPU | 接口已就绪（`tar_lab/core/compute.py`：提供方接口、最坏花费闸门、单项目上限、默认每次审批、按小时计入花费、未结束租用的清单）；还没接任何服务商，也没有让工单申请算力的流程。接入时要你定平台和预算上限 | 接口完成（FIX-009）；接入已列为 §15 C11，服务商和预算待用户决定 |

### 可选：有收益但不紧迫

| 编号 | 内容 | 做法 | 状态 |
|---|---|---|---|
| T7 | 语言和 LaTeX 检查 | 本机自部署 LanguageTool 查英文语法，chktex 查 LaTeX 常见问题，作为 `tex check` 的警告项 | 待做 |
| T8 | 实验记录 | 本地 MLflow 统一记录每次运行的配置、指标和产物；平台已有账本和 `results/` 规范，先观察是否需要 | 观察 |
| T9 | 成果发布 | 项目结束后把代码和数据发布到 Zenodo（获得 DOI）、GitHub 或 Hugging Face | 待做 |
