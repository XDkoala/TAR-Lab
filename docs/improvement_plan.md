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
| T4 | 投稿场所信息改用公开数据 | 用 CCF 推荐目录和开源的 ccfddl（ccf-deadlines）截稿数据确定会议等级、截稿日期、页数上限和模板，不让 agent 凭记忆回答 | 待做 |
| T5 | 用 OpenReview 校准审稿 | 通过 OpenReview 公开 API 取目标会议同类论文的真实审稿意见和分数，给审稿 agent 作参照 | 待做 |
| T6 | 云 GPU | 接 RunPod、Modal 等按量计费平台，算力花费计入预算并需用户审批；涉及付费账号，由用户决定平台和预算上限 | 待用户决定 |

### 可选：有收益但不紧迫

| 编号 | 内容 | 做法 | 状态 |
|---|---|---|---|
| T7 | 语言和 LaTeX 检查 | 本机自部署 LanguageTool 查英文语法，chktex 查 LaTeX 常见问题，作为 `tex check` 的警告项 | 待做 |
| T8 | 实验记录 | 本地 MLflow 统一记录每次运行的配置、指标和产物；平台已有账本和 `results/` 规范，先观察是否需要 | 观察 |
| T9 | 成果发布 | 项目结束后把代码和数据发布到 Zenodo（获得 DOI）、GitHub 或 Hugging Face | 待做 |
