# TAR-Lab：可信自主科研实验室

TAR-Lab（Trusted Autonomous Research Lab）的目标是做成一个全自动科研平台：由多个 Agent 协作完成选题、文献调研、实验、分析和写作，并且能自我修复、自我迭代。关键节点保留人工审批。

[SakanaAI/AI-Scientist-v3](https://github.com/SakanaAI/AI-Scientist-v3)（Apache-2.0）的“想法搜索”循环作为平台的一个实验引擎，放在 `engines/ai-scientist-v3/`：只保留这一部分，在本机原生运行（不用 Docker），其余阶段已删除。未改动的上游原版放在 `engines/ai-scientist-v3-original/`，只用于基线对比。架构设计见 [docs/architecture.md](docs/architecture.md)。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `tar_lab/` | 平台本体：领域模型、多 Agent、编排、工具/MCP、外部集成、自修复、记忆 |
| `tests/` | 平台测试 |
| `engines/ai-scientist-v3/` | 精简后的 AI-Scientist-v3 想法搜索引擎（独立的 Python 环境和测试） |
| `engines/ai-scientist-v3-original/` | 上游原版，保持与上游逐字节一致，只用于基线对比 |
| `deploy/` | 邮件通知配置模板、Undermind OAuth 元数据 |
| `docs/` | 架构设计、缺陷修复记录、维护记录 |
| `patches/ai-scientist-v3/` | 引擎精简的说明（已不再与上游同步） |

## 本地工作区布局

```
Trusted-Autonomous-Research-Lab/
├── TAR-Lab/        本仓库
├── runs/           实验运行结果（不进 Git）
├── deliverables/   交付快照（论文、报告、图表）
└── .tools/         本地工具：node/、gh/、headless/（引擎启动 Agent 用）、texlive/（编译论文）、tectonic/（备用）
```

## 开发

```bash
uv sync                                               # 平台环境（仓库根目录 .venv）
uv run ruff check . && uv run mypy . && uv run pytest -q

cd engines/ai-scientist-v3 && uv sync --frozen        # 引擎环境（独立 .venv）
uv run ruff check . && uv run mypy src tests && uv run pytest -q -n auto
```

本地工具（都在 `../.tools/`，不需要 sudo）：
- `headless/`：引擎用它启动 Codex 等 Agent。安装：`git clone https://github.com/RobertTLange/headless-cli.git headless && git -C headless checkout 93cd9b06b85f848af1308c41e018991b33907c5e && cd headless && npm ci --ignore-scripts && npm run build && npm prune --omit=dev`（用 `.tools/node` 里的 Node）。
- `texlive/2026/`：编译论文 PDF 的首选，TeX Live 2026（scheme-full，不含文档和源码，安装后 4.9 GB；pdfTeX 1.40.29、latexmk 4.89）。arXiv 和各会议的投稿系统都用 TeX Live 的 `pdflatex`，本地用同一套才能得到一样的字体和排版（arXiv 目前默认 TeX Live 2025，也支持 2023）。`tarlab tex build` 在论文目录里运行 `latexmk -pdf -interaction=nonstopmode -halt-on-error -shell-restricted -file-line-error main.tex`（受限 shell-escape：只允许 TeX Live 白名单里的工具，如把 EPS 图转成 PDF 的 `repstopdf`），BibTeX/Biber 的重跑由 latexmk 负责。用 `TARLAB_TEXLIVE_BIN` 可以指定别的 `bin/<arch>` 目录；没有本地安装时用 `PATH` 上的 `latexmk`/`pdflatex`。安装（不需要 sudo，清华 CTAN 镜像，tlmgr 会校验每个包的校验和，约 30 分钟）：

  ```bash
  T=/path/to/Trusted-Autonomous-Research-Lab/.tools/texlive   # 改成实际的绝对路径
  cd /tmp && curl -fsSLO https://mirrors.tuna.tsinghua.edu.cn/CTAN/systems/texlive/tlnet/install-tl-unx.tar.gz
  tar xzf install-tl-unx.tar.gz && cd install-tl-2*/
  cat > texlive.profile <<EOF
  selected_scheme scheme-full
  TEXDIR $T/2026
  TEXMFLOCAL $T/2026/texmf-local
  TEXMFSYSVAR $T/2026/texmf-var
  TEXMFSYSCONFIG $T/2026/texmf-config
  TEXMFVAR $T/2026/texmf-var
  TEXMFCONFIG $T/2026/texmf-config
  TEXMFHOME $T/texmf-home
  binary_x86_64-linux 1
  instopt_adjustpath 0
  instopt_letter 0
  tlpdbopt_autobackup 0
  tlpdbopt_install_docfiles 0
  tlpdbopt_install_srcfiles 0
  EOF
  ./install-tl --no-interaction -profile texlive.profile \
    -repository https://mirrors.tuna.tsinghua.edu.cn/CTAN/systems/texlive/tlnet
  ```

  不建立 `/usr/local/bin` 符号链接，也不改 `PATH`；TAR-Lab 直接调用 `.tools/texlive/<年份>/bin/x86_64-linux`（有多个年份时用最新的）。
- 投稿前检查：`tarlab tex check paper [--page-limit 8] [--anonymous] [--json]` 把论文目录（去掉 `.aux`、`.log`、`.bbl`、`main.pdf` 等编译产物）复制到临时目录重新编译，确认源码自包含，再检查：日志里的 LaTeX 错误、未定义的引用和交叉引用、缺失文件、超过 1pt 的 overfull \hbox、字体替换；`pdffonts` 是否全部嵌入、有没有 Type 3 字体；`pdfinfo` 页数（含参考文献）；`\cite` 的键是否都在 `.bib` 里、条目是否缺标题或年份；引用的文献太少时给 WARN（6 页及以上少于 15 篇、更短的少于 8 篇，用 `--min-citations N` 改）；每条被引用的文献按 DOI 查 Crossref（含 Retraction Watch 撤稿数据）、按 arXiv 号查 OpenAlex 和 arXiv、按标题查 OpenAlex、Semantic Scholar 和 DBLP，核对标题和第一作者：已撤稿、标题或作者对不上、所有数据库都查不到的为 FAIL，只有网址的网页或软件、数据源全部失败的为 WARN（离线时加 `--no-verify-refs` 跳过；`tarlab refs check paper` 只做这一项；查到的结果缓存 30 天）；`--anonymous` 时查作者、邮箱、`github.com/<用户>` 链接和致谢。每项 PASS/WARN/FAIL/SKIP，有 FAIL 时退出码为 1；没装 poppler（`pdffonts` 等）时对应项为 SKIP。
  在论文目录的上一级（工作区）有 `figures/spec.toml` 时，还会检查生成的图表：是否都已生成；脚本和输入数据自上次生成后有没有改动；`paper/generated/` 里的文件有没有被手改；在临时目录重新生成一遍能否逐字节复现；主要结果的图表是否只读了 `results/final/`（以上任一不满足为 FAIL）。另外检查图是否按论文实际栏宽绘制且没有被缩放、手写表格里有没有直接敲进去的小数、位图分辨率是否低于 300 ppi（这几项为 WARN）。
- `texlive-arxiv/2025/`：arXiv 用的 TeX Live 2025，取自 texlive.info 的每日存档，冻结在 arXiv 采用的 2025-08-03 状态（scheme-full，不含文档和源码，4.5 GB；pdfTeX 1.40.28、latexmk 4.87、BibTeX 0.99d、biber 2.21），只给 `tex check --arxiv` 和 `tex arxiv` 用。不要对它运行 `tlmgr update`。安装（不需要 sudo，约 1 小时）：

  ```bash
  T=/path/to/Trusted-Autonomous-Research-Lab/.tools/texlive-arxiv   # 改成实际的绝对路径
  R=https://texlive.info/tlnet-archive/2025/08/03/tlnet
  mkdir -p $T && cd /tmp && curl -fSLO $R/install-tl-unx.tar.gz
  tar xzf install-tl-unx.tar.gz && cd install-tl-20250803
  cat > texlive.profile <<EOF
  selected_scheme scheme-full
  TEXDIR $T/2025
  TEXMFLOCAL $T/2025/texmf-local
  TEXMFSYSVAR $T/2025/texmf-var
  TEXMFSYSCONFIG $T/2025/texmf-config
  TEXMFVAR $T/2025/texmf-var
  TEXMFCONFIG $T/2025/texmf-config
  TEXMFHOME $T/texmf-home
  binary_x86_64-linux 1
  instopt_adjustpath 0
  instopt_letter 0
  tlpdbopt_autobackup 0
  tlpdbopt_install_docfiles 0
  tlpdbopt_install_srcfiles 0
  EOF
  ./install-tl --no-interaction -profile texlive.profile -repository $R
  ```
- arXiv 检查：`tarlab tex check paper --arxiv` 用 `texlive-arxiv/2025`（arXiv 现在默认的 TeX Live 2025，冻结在 arXiv 采用的 2025-08-03 状态）先编译一遍，再按 latexmk 的记录文件（`main.fls`）只挑出编译时实际读到的文件，加上 `.bbl` 和 `.bib`，单独再编译一次，确认上传包自包含。另外按 arXiv 的 TeX Live 2025 说明检查：`\input` 等用了绝对路径或 `..`、hyperxmp 先于 hyperref 加载、minted 缺 `_minted` 目录、上传包超过 50 MiB（这些为 FAIL）；cleveref 配 `\newtheorem`、把 `\doublespace` 当命令用、隐藏文件、文件名含特殊字符（这些为 WARN）；论文目录里没用到的文件会列出来，不放进包。`tarlab tex arxiv paper [-o reports/arxiv.tar.gz]` 检查通过后写出可直接上传的 `.tar.gz`（文件顺序、时间戳固定）。没装 TeX Live 2025 时用本地 2026 编译并给出 WARN。用 `TARLAB_ARXIV_TEXLIVE_BIN` 可以指定别的目录。
- 页面渲染：`tarlab tex render paper [--dpi 110]` 把已编译的 PDF 每页渲染成 PNG，放到 `reports/paper_pages/`，供写作者和审稿人看图检查。
- `figures/venv`：画论文图表和做统计专用的 Python 3.11 环境（matplotlib、numpy、pandas、scipy、statsmodels，版本和哈希锁在 `tar_lab/figures/requirements.lock`），用 `tarlab figures setup` 创建，可用 `TARLAB_FIGURES_PYTHON` 指定别的解释器。`tarlab figures build` 按工作区的 `figures/spec.toml` 逐个运行图表脚本：
  - 脚本只能读自己声明的输入文件和 `figures/` 下的代码，只能写自己的输出目录，不能启动子进程（Python 审计钩子强制执行）；
  - 图按目标模板实测的 `\columnwidth`/`\textwidth` 绘制（测量结果按导言区哈希缓存），字体与正文接近（默认 Times 风格的 STIX，可选 Computer Modern 或无衬线），字体以 TrueType 嵌入，没有 Type 3；
  - 输出写到 `figures/out/<id>/`（PDF、300 dpi 的 PNG 预览、表格 `.tex` 片段），论文用到的文件复制到 `paper/generated/`；脚本、输入、输出的哈希记在 `figures/out/provenance.json`。输出逐字节确定，所以 `tex check` 能重新生成并比对。
  - 结构图和方法图用 `[[diagram]]`：源文件是 Graphviz 的 `.dot`（只用它算布局，再转成 TikZ）或直接写 `tikzpicture` 的 `.tex`，用 pdfLaTeX 按正文字体、8 pt 编译成 PDF，保持自然大小，超过目标宽度就报错。编译在只含源文件和声明输入的临时目录里进行（`openin_any=p`），PDF 元数据固定，输出逐字节确定。
  规格格式和脚本辅助函数见 `tar_lab/figures/build.py` 和 `tar_lab/figures/runtime/tarlab_fig.py` 的文档字符串。
- `tectonic/bin/tectonic`：备用引擎，只在找不到 TeX Live 时使用。Tectonic 0.17.0（`tectonic-0.17.0-x86_64-unknown-linux-gnu.tar.gz`，SHA-256 `1a715688baf591e650c8aeb160ae934e181685eecbb38b317de30b269ac5d606`），基于 XeTeX，字体和断行可能与会议用的 `pdflatex` 不同；第一次编译会自动下载用到的宏包。可用 `TARLAB_TECTONIC` 指定路径。

平台和引擎使用各自独立的环境。平台通过命令行和运行目录里的文件调用引擎，不导入引擎的 Python 代码。

凭据不入库：`.env`、`engines/ai-scientist-v3/.env`、`deploy/local/env/*.env` 都已被 Git 忽略，只提交 `*.env.example` 模板。引擎里的 Agent 用你本机已登录的 Codex 订阅（`HEADLESS_BILLING=subscription`），不用 API 密钥。

## 交互界面

```bash
tarlab                      # 选择或新建项目，进入对话界面
tarlab projects/<项目>      # 直接打开某个项目
```

界面风格参照 Claude Code：消息、工单结果和审批写进终端自己的滚动记录；底部常驻子 Agent 面板、输入行和状态栏（阶段、按 API 标价估算的花费、时间、深度检索次数、GPU）。界面只读账本、写入用户事件，不负责运行项目；关掉界面，后台的 `tarlab run` 照常运行。输入 `/help` 查看全部命令。

| 按键 | 作用 |
|---|---|
| Enter | 发给主 Agent（当前工单完成后读到） |
| Esc，或消息末尾加 `!` | 紧急发送，立刻叫醒主 Agent |
| Ctrl+A | 回答待审批的问题（方向键选择） |
| Ctrl+O | 展开/收起子 Agent 的最近步骤 |
| Ctrl+J，或 `\` + Enter | 换行 |
| `/` 和 `@` | 补全命令、工单号、报告和工作区文件 |

界面语言：`tarlab --lang en` 或环境变量 `TARLAB_LANG=en`；不指定时跟随项目的对话语言。界面里也可以用 `/lang en`、`/lang zh` 切换。

## 后台常驻与非交互调用

```bash
tarlab service install projects/<项目>   # 装成 systemd 用户服务：崩溃、被杀后 30 秒自动重启，登录后自动运行
tarlab service status|stop|start|uninstall projects/<项目>
tarlab -p "进展如何？" projects/<项目>          # 发一条消息，等主 Agent 回答后打印（给脚本用）
tarlab -p "进展如何？" projects/<项目> --json   # 回答和项目状态一起输出 JSON
tarlab status projects/<项目> --json
```

- 每个项目同时只能有一个运行器，第二个会直接退出（退出码 4）。
- 项目完成退出码为 0，暂停为 3；这两种情况服务都不会重启。
- 想在注销后也保持运行，执行一次 `loginctl enable-linger $USER`。
- 服务不继承 shell 里的环境变量。要给服务设 `TARLAB_FALLBACK`、`TARLAB_TIERS`、`TARLAB_MAIN` 等，写进 `~/.config/tar-lab/runner.env`（每行 `KEY=VALUE`，遵循 `XDG_CONFIG_HOME`），改完执行 `tarlab service stop` 再 `start`。
- `-p` 的退出码：拿到回答为 0；没有运行器为 2，此时消息留在队列里；超时（默认 900 秒，用 `--wait` 修改）为 124。

## 项目运行规则

- **预算**：花费按 API 标价估算（订阅不另外扣钱）。花到 80% 发邮件提醒；花到 100% 新工单暂停，正在跑的工单跑完，同时问你要不要追加。回答里写一个更高的金额（如“追加到 $45”）就直接生效。
- **并行**：最多同时跑 3 张工单；工程师工单可能占用 GPU，一次只跑一张。
- **快照**：每张工单开始前给工作区做 git 快照。克隆进工作区的仓库，记录来源、提交号和本地改动的补丁（`workspace/.tar-lab/nested/`）。
- **AI-Scientist-v3 引擎**：子问题有自动打分、值得反复搜索改进时（方法变体、结构或超参数搜索、在基准上超过基线），主 Agent 可以派“引擎工单”。先由工程师在工作区里建好引擎任务目录（`task.md`、`evaluate.py`、`capture.py`、`program_0/`，以及任务自己的 `.venv`），平台检查完整后才放行。引擎在本机原生运行，候选程序用任务的 `.venv` 评估，可以用 GPU；结果放在 `workspace/engine_runs/`，大约每 10 分钟跑一个想法。
- **封存的最终评估**：实验方案一开始就定好留出数据和评估协议，开发、调参、选模型时都不碰。候选方法定下来后，工程师写好 `eval/final/protocol.md`、评估脚本和 `eval/final/frozen.txt`（要评估的代码、配置和权重），再用开发数据把整个协议完整试跑一遍（每个划分或环境，再加上分析脚本），结果记进 `eval/final/dry_run.json`，用 `tarlab final stamp` 记下 `eval/final/` 当前的哈希；`eval/final/baselines.toml` 写明每个基线的来源（官方仓库和完整提交号、库和确切版本，或自行实现的理由和一致性复现证据），用 `tarlab baselines check --online` 到 GitHub 和 PyPI 核实；没有通过的试跑记录、或试跑之后又改过 `eval/final/`，平台拒绝封存（`tarlab final check` 显示还差什么）。之后主 Agent 再派最终评估工单。评估运行时不能在 `eval/final/` 里新建或修改文件，输出只写 `results/final/<工单号>/`。平台在派单时给这些文件算指纹，工单结束后再核对一遍，记录写进 `results/final/<工单号>/SEAL.json`，改动按新增、修改、删除分别列出，有改动就通知你。论文里的主要结果只能来自这里。
- **统计检验**：不手写检验、置信区间和多重比较校正。在 `analysis/stats.toml` 里声明比较（输入、指标、基线、检验、校正），`tarlab stats run` 用 scipy 和 statsmodels 计算，以种子为统计单位（同一种子的多个 episode 先平均），多个环境时用分层 bootstrap（每个环境内重抽种子），缺字段、非有限值或种子不足直接报错，结果连同输入哈希和库版本写进 `results/stats/<id>.json`；图表脚本用 `import tarlab_stats as ts; ts.analyze({...})` 得到同样的数字。再跑一次最终评估要经过你同意，并在论文里披露。
- **执行者分工**：高难度角色（选题设计 designer、审稿 reviewer）默认交给 Devin（`claude-opus-5-5-medium`），其余角色用 Codex。主 Agent 负责和用户沟通（立项提问、立项书、审批、回复消息）和全程决策，默认也用 Devin，`TARLAB_MAIN=codex` 可改；它以只读权限运行（`--permission-mode auto`），回答按 JSON Schema 校验，不合格时在同一会话里纠正一次。例行步骤交给调度助理（默认 Codex，`TARLAB_DISPATCHER=none` 关闭）：只有调研、工程、写作工单正常完成时才由它决定下一步；它不能向用户提问、请求审批、改立项书、取消工单、派最终评估或结束项目，遇到这些或拿不准时上报（`escalate`），作废它的回答，改由主 Agent 决策（账本记 `pi.escalated`）。其余情况（立项、用户消息和回复、工单失败、选题设计/审稿/分析/最终评估完成、预算和期限）都由主 Agent 处理。审稿工单分三类（`review`）：选题审稿（topic）和终审（final）用 Devin，中途审稿（interim，实验设计、中间结果、草稿）降一档用 Codex；用户批准选题之前、或交付物是 `topic_*`/`final_review` 的审稿，一律按高难档。用 `TARLAB_TIERS=high=codex`（可写多项，如 `high=devin,low=codex`）改分工；找不到 Devin CLI 时高难档自动改用 Codex 并给出警告。Devin 工单的 MCP 服务器写在工作区的 `.devin/mcp_config.local.json`（只含命令和参数，不含任何环境变量值；不进快照），各服务器从环境变量 `TARLAB_ORDER_ID` 读取自己属于哪张工单。Devin 的花费按 `devin models` 列出的价格估算。
- **API 模型（兼容 OpenAI 接口）**：在 `~/.config/tar-lab/models.toml`（遵循 `XDG_CONFIG_HOME`，或用 `TARLAB_MODELS_CONFIG` 指定）里配一个或多个模型档案，每个档案成为执行者 `api:<档案名>`，`default` 指定的档案也叫 `api`。格式和示例见 `tar_lab/integrations/api/config.py` 开头。每个档案必须写价格（每百万 token 的输入、缓存输入、输出价格，可以用人民币标价，在 `[exchange_rates]` 里写汇率），没有价格的档案不能用，平台不会把它的调用按 $0 计费；账本只记美元。密钥不写进这个文件，用 `key_env`（环境变量名）或 `key_file`（权限 0600 的文件）指定。`TARLAB_MAIN=api`、`TARLAB_DISPATCHER=api:cheap`、`TARLAB_TIERS=high=api:strong,low=api:cheap` 都可以指向 API 档案。`wire` 选接口：默认 `chat`（Chat Completions，DeepSeek、通义、MaaS 等兼容服务都用它），`responses` 走 OpenAI 的 Responses 接口（`gpt-6.2-sol` 这类模型在 Chat Completions 上不能同时推理和调用工具，必须用它；多轮之间用 `previous_response_id` 衔接）。主 Agent 用 API 模型时按 JSON Schema 校验回答（`json_mode` 可选 `json_schema`、`json_object`、`none`），不合格时纠正一次；服务拒绝所配的 `json_mode`（HTTP 400）时自动降一级并在本进程内记住，回答照样按 Schema 校验。`json_strict = false` 用于不支持严格模式的服务（如华为云 MaaS），`replay_reasoning = true` 把模型返回的 `reasoning_content` 随工具调用发回（个别思考模型要求），`extra_body` 可传服务特有的参数（如 MaaS 的 `chat_template_kwargs`）。新接一个服务时先运行 `tarlab api smoke [--profile 名字]`：真实发三次小请求（普通回复、按 Schema 回答 JSON、两轮工具调用），并检查每次都返回了 token 用量，花费几美分。有忙闲时价格的服务（MaaS）按忙时价格配置，花费只会高估不会低估。做工单时，平台自己跑工具循环（在独立进程里，计时、取消和崩溃恢复和其他执行者一样）：读写文件、列目录、执行命令，以及工单配置的 MCP 服务器（文献、Undermind）。每次工具调用都先判定权限，记进尝试目录的 `tools.jsonl`：文件只能在工作区内读写，不能碰 `.git`；命令不经过 shell（不支持管道和重定向），程序必须在允许列表里（按路径给出的程序必须在工作区内，例如 `.venv/bin/python`；唯一例外是平台自己的 Python 运行 `-m tar_lab.cli`），命令行不能命中禁止规则（`[policy]` 里可以增加），参数里的绝对路径和 `..` 必须在工作区内。这只是防误操作，不是沙箱：允许的 `python` 仍然能做任何事，兜底靠快照和时限。执行命令时去掉所有名字里带 KEY、TOKEN、SECRET、PASSWORD 的环境变量。API 工单不支持会话续接，中断后从工作区现状重做。没有 Codex 或 Devin 时，它们的角色和主 Agent 自动改用可用的执行者（会给出警告）；`tarlab doctor --online` 会给每个 API 档案发一次最小请求。
- **额度用完**：某个执行者报额度不足或限流时，它的工单暂停 30 分钟后自动重试；主 Agent 也按同样的 `TARLAB_FALLBACK` 切换（Devin 用完时由 Codex 接着决策），每次调用用的模型记在账本里，花费按各自的价格算。默认 `TARLAB_FALLBACK=devin=codex`：Devin 额度用完时，工单改由 Codex 接着做（账本里记录切换）。`codex=devin` 默认不开，因为 Devin 超出套餐额度后另外收费。设成 `TARLAB_FALLBACK=none` 则一律等额度恢复。`tarlab devin usage` 显示 Devin 套餐额度还剩多少（读取交互界面的 `/usage` 面板，不调用模型）。
- **运行环境预检**：`tarlab doctor` 检查每个阶段需要的宿主工具（git、Codex/Devin CLI 及登录状态、API 模型档案、TeX Live、poppler、绘图环境，以及可选的 Graphviz 和 arXiv 用的 TeX Live 2025）。项目运行时也会先检查一遍，缺项立即通知；派发某个阶段的工单前再查这个阶段需要的工具，缺了就拒绝该工单并说明缺什么、怎么装，其他阶段照常进行。论文工具链（TeX Live、poppler、Graphviz）属于“论文”阶段而不是某个角色：只有交付物在 `paper/` 下、是 `.tex`/`.pdf`/`.bib`，或者是终审的工单才需要它，所以没有 TeX 时选题审稿、Markdown 报告照常进行。每次项目启动时，平台把这台机器跑不了的阶段告诉主 Agent（例如“不能写 LaTeX 论文，改写 Markdown 报告”），它就不会派这些工单；工具装好后重新启动项目即恢复。没有 GPU 时，机器说明里写着“GPU: none detected”，主 Agent 只设计 CPU 实验。
- **自主度和审批闸门**：立项书里的 `autonomy` 有三档：`autonomous`（全自主，只有预算、大改动等原有规定要问你，可以由系统选题）、`checkpoints`（默认，加上选题审批）、`human`（人类决策：选方向、核心实验设计、结论和主张、最终措辞和投不投都由你定，系统不自己选题；超时不会替你采用默认答案，而是暂停等你）。每档自带的审批点不能删，可以再加。审批点由程序强制：主 Agent 给每张工单标阶段（`stage`），平台按阶段把关，`topic` 未批准时设计、实验、分析、论文工单一律拒绝，`experiment_plan` 管实验、分析和论文，`claims`（结论和主张）管论文；选题的设计核查不算实验，但它的每个交付物路径都要含 `design_check`（如 `results/design_check/`、`reports/design_check.md`）。阶段还按角色设下限（designer 不早于选题，analyst 为分析，engineer 为实验），主 Agent 标的阶段只能往后推。立项书改动按方向分级：只收紧约束的直接生效；调低档位、删审批点、追加预算或时间、改目标和会场这类改动，由平台问你，你亲自同意才生效，超时不算同意。查新项目只能调研，实验和论文阶段关闭。每个审批都附决策材料：证据、风险、主 Agent 的推荐和它最强的反对意见，缺推荐或反对意见的审批会被扣下重写。
- **AI 审查你自己的决定**：审批时你选了“我自己给出”并写下自己的方案（`tarlab reply` 时在回答前写“我自己给出：”或加 `--own`；只是点名某个选项、附上理由的回答不算），或者用 `tarlab submit <项目> experiment_plan plan.md` 交了自己的文档，平台自动派一张审稿工单（高难档）：选题查撞题和可行性，实验方案查数据泄漏、基线公平、种子数、统计功效、消融和评估协议是否先定，结论和论文查是否超出数据。审完问你是否采纳；不采纳也可以，但必须写明理由，理由记进账本（`user.override`），并写进 AI 使用声明。“人类决策”档里这个问题超时不会默认采纳，项目会暂停等你。审完之前，它把关的阶段不会开始。审稿人和写作者的模型属于同一家族时，平台启动时提醒你，审稿工单里也会要求审稿人注明。
- **科研记忆**：放在 `$TARLAB_MEMORY_DIR`（默认 `$XDG_DATA_HOME/tar-lab/memory`），每条一个 JSON 文件，独立于项目目录；目录落在某个 Git 仓库里时平台会警告，因为条目可能被提交公开。
  - **研究者画像**（`profile.md`，`tarlab memory profile [--set 文件]`）：你的方向、方法、算力和数据、目标会场、放弃过的方向和原因。立项时和每次决策都整份交给主 Agent，调研、设计、写作和审稿工单也会附上；每个用到的版本连同哈希记进账本（`memory.profile`）。
  - **导入你自己的材料**：`tarlab memory import <文件或目录>... --note "这是什么"`，可以是笔记、报告、论文 PDF（需要 `pdftotext`）和代码仓库。代码仓库只读说明性的部分：README 和文档、配置、小的结果文件、文件树和 Git 历史，不读源码；可能含凭据的文件（`.env`、`*secret*`、`*token*`、私钥等）不读；像密钥的值先打码再交给模型（`name=value` 和 JSON 里的密钥字段、`key=` 参数、Bearer/Basic 凭据、URL 里的密码、常见令牌前缀、JWT、私钥，以及写在这类字段旁的长随机串；校验和与提交号保留），Notebook 只读代码和文字、不读输出。打码按规则做，不能保证认出所有写法：私人材料先用 `--dry-run` 看一遍。材料会整段发给主 Agent 所用模型的服务商，导入前可以先用 `--dry-run` 看会发出去哪些文件和打码后的全文（不调用模型）；导入的花费不进任何项目账本，只在命令输出里显示，并记在 `imports/<导入号>/import.json`（模型和 token 数）。主 Agent 起草条目和画像补充，`tarlab memory drafts` 查看，`tarlab memory accept <草稿号> [--title/--text]` 或 `reject` 逐条确认；入库的条目注明来自你的材料，出处是文件路径和哈希，以及模型读到的原文快照（`imports/<导入号>/snapshot.txt`）。
  - **挑选**：立项时平台把记忆（条目不多时是全部，多时先按关键词取一批）交给模型，选出真正会改变计划的几条并说明原因，所以中文条目也能被英文想法找到；模型不可用时退回关键词检索。一次决策派出的几张工单合在一次调用里挑（`memory.picked`）。`tarlab memory recall "<想法>"` 可以直接看模型会挑哪些。
  - **是否用上**：主 Agent 每次决策写明哪几条记忆影响了决定、怎么影响的（`memory.used`），选题报告要有“与你以往工作的关系”一节，审稿人对照附带的失败和负面结果检查方案；AI 使用声明列出提供给 Agent 的条目和主 Agent 说明的用法。
  - **课题组共享的记忆**：把 `TARLAB_GROUP_MEMORY_DIR` 指到课题组共用的目录（共享服务器上的目录，或挂载到本机的共享盘），你就同时有两份记忆：自己的（`TARLAB_MEMORY_DIR`，只有你能看到）和课题组的（组里每个人都能看到）。不设这个变量时一切照旧。
    - 条目默认存在自己的记忆里。`tarlab memory share <条目>` 把一条移进课题组记忆，`unshare` 移回来；确认草稿时加 `--share` 直接存进课题组记忆。每条都记作者（`TARLAB_USER`，默认是登录名）。
    - 共享出去的只是条目本身。它的出处（项目文件、导入时的快照）留在作者那里，条目里写明由谁保管，别人要核对就找作者。导入记录和快照始终是私人的。
    - 课题组的条目谁都可以标记过时（记下是谁、为什么），只有作者能删除或收回。
    - 课题组画像：`tarlab memory profile --group [--set 文件]`，写组里的方向、共用的资源、放弃过的方向。它排在你自己的画像后面，一起交给 Agent。
    - 共享服务器可用 `TARLAB_MEMORY_ROSTER` 指定 TOML 成员表。命令行采用操作系统账号，已认证的程序调用方可用 `Memory.configured(user)`。学生可读自己、所在组和公开目录；导师还可只读组员的个人条目。各目录的系统权限应与这些身份一致。跨系统账号部署时，可将学生的个人目录设为该学生所有、导师专属组可读且带 setgid（2750），新条目将继承该组的读取权限。直接访问文件仍由操作系统控制。
    - 成员表样例见 [memory-roster.toml](deploy/local/memory-roster.toml)。单用户模式可设 `TARLAB_PUBLIC_MEMORY_DIR`。`memory share ID --public` 或确认草稿时的 `--public` 可公开一条记忆。新增条目分别记录撰写者与确认人；旧条目缺失的撰写者保留为空。
  - **入门简报**：`tarlab memory onboard "<方向>" [--out 文件]`，给刚接手一个方向的人（新入组的同学，或隔了很久回来的你）。模型从记忆里挑出相关条目，写出做过什么、放弃过什么及原因、能复用什么、踩过的坑、先读什么、从哪里开始。每条采用原条目的整句、标题或全文，附记忆编号；程序逐条核对原文，丢弃无依据的陈述；末尾列出这些条目和作者，方便去问。模型不可用时按原样列出相关条目。简报和记忆一样只是线索。花费不计入任何项目，命令结束时显示。
  - **离组交接**：`tarlab memory handoff [<你的项目或放项目的目录>...] [--draft] [--archive]`，给要离开课题组的人（比如毕业前）。列出每个项目还没写回记忆的东西：等你确认的记忆草稿、没有任何条目记下的失败工单、还没有条目引用的本人决定（不采纳 AI 审查、改立项书）、从来没起草过记忆的项目；再列出仍在个人目录的条目（该共享的用 `share`），以及证据只在你手里的课题组条目。`--draft` 让主 Agent 给有遗漏、又没有草稿在等的项目补写草稿，仍由你逐条确认；`--archive` 把你的课题组条目所依据的项目文件和导入快照复制进课题组目录（`evidence/`），哈希和记录不符的文件不复制，条目里改记由课题组保管。平台不会替你共享或确认任何条目。
  - **并入另一份记忆**：`tarlab memory absorb <另一份记忆的目录，或 export 导出的文件> [--share]`，把里面的条目原样并进来（编号、作者、日期不变，所以重复并入不会多出条目）。编号相同而内容不同的保留你这边的，并列出来。画像、导入记录和使用统计不并入。适合换机器、离线工作后回到课题组，或两个组的记忆合到一起；并入后可以用 `tarlab memory tidy` 找重复和矛盾。
  - **周期交换和整理**：`tarlab memory maintain --exchange <交换目录> --tidy` 将本人明确共享的条目导出、并入其他成员的共享包，再准备待确认的合并建议。使用同一交换目录的所有成员须属于同一课题组。已收到的副本由接收方管理，撤回原条目不会删除已导出的备份。要按周执行，可安装 `deploy/systemd/tarlab-memory-maintain.{service,timer}` 到用户 systemd 目录，在 `~/.config/tar-lab/memory-maintenance.env` 指定 `PATH`（含 tarlab）、记忆目录或成员表，以及 `TARLAB_MEMORY_EXCHANGE`，再运行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now tarlab-memory-maintain.timer`。整理会调用配置的模型。
  - **条目很多时的检索**：超过 80 条后不再把全部条目交给模型挑。平台先让模型把这项工作的关键词用中英文各写一遍（带同义词和方法、任务、数据集的名字），再用原文和这些关键词分别做关键词检索，合起来作为候选，最后由模型挑选。每次决策多一次很小的调用；这一步失败时只用原文检索。 可选向量检索使用本地 sentence-transformers 模型。在运行 TAR-Lab 的 Python 环境安装 `sentence-transformers`，将 `TARLAB_VECTOR_MODEL` 指向已下载的模型目录。关键词和向量候选交错取前 30 条，最后由主模型精选。
  - **保养**：记忆越积越多，要靠这三件事保持有用。
    - **用了多少**：`tarlab memory stats` 列出每条记忆被交给 Agent 看过几次、被主 Agent 在决策里写明用上几次、涉及几个项目。从这个版本开始计数。计数存在记忆目录的 `usage.jsonl` 里；课题组那份只记是谁、哪一条，不记项目名称和怎么用的。关键词排序按上次采用时间计算，尚未采用过的条目从创建时算。180 天后权重逐步衰减，最低保留一半。
    - **被新结果推翻**：项目结束起草记忆时，如果这个项目的结果和某条给它看过的旧记忆相反，主 Agent 会在新条目的草稿上注明“推翻 <旧条目>”。你确认这条草稿时，旧条目同时被标记为过时，并指向新条目；只想存新条目、不动旧的，加 `--keep-old`。只有给这个项目的 Agent 看过的条目才能被这样推翻，其他编号由程序去掉。
    - **合并重复、找出矛盾**：`tarlab memory tidy` 让模型通读有效的条目，提出哪几条记的是同一件事并写出合并后的条目，另外列出互相矛盾的条目。合并要你逐条确认（`tarlab memory accept <草稿>`）；确认后新条目带上原条目的全部出处，原条目留在磁盘上但不再出现（`tarlab memory list --all` 能看到），删掉新条目它们就恢复。矛盾只列出来，不由模型裁决，你用 `tarlab memory retire` 处理。自己的和课题组的条目不会互相合并。花费不计入任何项目，命令结束时显示。
  - 立项时相关的旧课题、失败经验和可复用的东西先告诉你，也交给主 Agent 起草问题和立项书；派工单时附上和工单相关的几条。项目结束时主 Agent 起草记忆条目（失败和中止的项目用 `tarlab memory draft` 补写），你用 `tarlab memory drafts/accept/reject` 逐条确认后才入库；每条都写明来自哪个项目、哪些工单的账本事件、哪些文件（带哈希）。记忆只是线索：论文里的数字和引用必须来自本项目的结果和真实文献。被后来的结果推翻的条目用 `tarlab memory retire <id> --reason ...` 标为过时，`delete` 真正删除。手工改坏的条目文件会被跳过，不影响其余记忆，平台会告诉你哪些文件要修；多出来的字段会被忽略并保留。从一篇论文出发的项目，复现工单（交付物路径都含 `reproduction`）不等选题审批，选题审批定的是改进方向。
- **AI 使用声明和决策简报**：`tarlab disclose <项目> [--format generic|paper|thesis]` 只从账本生成声明：每个模型做了哪些环节、多少工单和 token、哪些决定是你做的（含超时默认）、哪些 AI 审查你没采纳及理由、封存核对和审稿；同时写出 `ai_disclosure.json` 和证据文件 `ai_disclosure_evidence.jsonl`（相关账本事件）。指纹列的是证据文件和论文文件的 SHA-256，并注明证据取自账本第几条事件为止，可以从账本重新生成证据文件核对；账本本身一直在追加，所以不给它算指纹。引用核验不记入账本，声明里会说明要附上 `tarlab refs check` 的输出。立项书的 `digest_hours`（默认 24，0 关闭）控制决策简报：到时间就汇总进展、花费、异常和等你决定的事发给你，没有新内容也没有待决事项就不发。
- **不只从一个想法开始**：`tarlab new <目录> "<说明>" --from paper|review|novelty|shelved --input <文件、目录、URL 或 arXiv 号>`。`paper` 先复现再改进（`reports/reproduction.md`），`review` 按审稿意见补实验、改论文（`reports/review_response.md`），`novelty` 只做查新（`reports/novelty_report.md`，是给查新员的草稿），`shelved` 把旧项目目录整理成 `inputs/shelved_project.md`（立项书、工单和结果、结束原因、它的记忆条目），先写复盘和继续或放弃的建议。输入文件复制到 `workspace/inputs/`。
- **延续以前的项目**：`tarlab new <目录> "<说明>" --parent <旧项目目录>`（可以写多个，也可以和 `--from` 一起用，比如拿着审稿意见接着原来的项目改：`--from review --input 审稿意见.txt --parent <原项目>`）。
  - 继承什么：旧项目的摘要（立项书、怎么结束的、每张工单的结果、它的记忆条目），以及工作区里可读的小文件（报告、代码、配置、论文源文件、小的结果文件），放在新项目的 `workspace/inputs/parents/<名字>/` 下，只读。每个文件的哈希记在 `manifest.json` 里，没复制的文件和原因也列在里面：超过 1 MB 的（数据、检查点）、可能含密钥的、旧项目自己继承来的。
  - 怎么用：要用的代码和配置复制到新项目自己的目录里再改。旧项目的数字是“以前的结果”，不是这个项目的结果：只能注明出处后引用；数据、划分、指标、种子和代码版本都相同才能和新数字直接比较，否则在新项目里重跑。这几条写给了主 Agent 和每张工单。
  - 回复审稿意见时，`tarlab tex diff <投稿版论文目录> <修改后的论文目录>` 用 latexdiff 生成标出增删的对照稿（`diff.pdf`，放在修改后的目录里，不改动论文本身）；需要 TeX Live 和 Perl。主 Agent 在审稿意见入口下会安排写作者生成它。
  - 原项目结题后收到审稿信时，用 `tarlab revise <项目> <UTF-8 审稿信> --hours 24` 在同一账本开启返修，再用 `tarlab run <项目>` 继续。每轮保留投稿版和来信，既有封存记录保留。默认沿用剩余预算，需要追加时显式填写 `--extra-budget`（美元）。
  - `tarlab lineage <目录> --svg lineage.svg` 生成多父项目谱系图（使用 Graphviz）。派生时附带有哈希的完整 BibTeX、RIS、CSL JSON 文献库，以及自此版本起文献工具记入账本的题录。旧账本中只记录条数的服务调用无法还原全文献记录。
  - 逐条回复的检查：审稿意见入口的项目先把审稿意见拆成要点写进 `reports/review_points.json`（编号、审稿人、原话、要求的是实验、分析、澄清、写作还是结论），再在 `reports/review_response.md` 里每个要点一节，写明 `Status`（addressed、partly、declined、clarified）、`Changes`（改了哪些论文文件）和 `Evidence`（依据的结果文件）。`tarlab rebuttal check <项目或工作区> [--submitted 投稿版目录]` 检查：每个要点都有回复；要求实验或分析、又说已处理的，要有结果文件，而且不能是从旧项目继承来的；写到的文件都存在；说改了的论文文件和投稿版确实不同；回复里的数字能在它的结果文件里找到（找不到给警告）；拒绝或部分处理的要写理由。没通过时平台不让项目结束，把问题交给主 Agent 补（最多两次，之后结束确认里写明还有哪些没通过）。检查只看文件，回复是否有说服力仍由审稿人和你判断。
  - 新项目的账本记下它延续自哪些项目，AI 使用声明里也会写。`tarlab lineage <项目或放项目的目录>...` 列出哪些项目延续自哪些项目（`--json` 输出数据）；旧项目目录被删掉时标为 missing。
- **可信功能评测集**：`tarlab eval trust [--only seal|refs|novelty|rigor] [--out 结果.json]`。`seal` 离线改动封存和未封存文件，`refs` 用真实文献混入虚构的、张冠李戴的、题目是真的但 DOI 或 arXiv 编号指向另一篇论文的条目，`novelty` 把已发表论文的想法当新想法检索、看能否找到原文，`rigor` 用平台给审稿人的同一段要求审查植入缺陷的实验方案（用主 Agent 的模型），`memory` 评测记忆的检索、是否避免重蹈覆辙，以及整理时能否找出重复和矛盾。各套案例数：封存 8、引用 53、撞题 26、严谨性 49（8 类缺陷，10 份无缺陷）、记忆 25 个查询和 10 个想法。案例只增不改；0.2.3 之后扩充过，和 0.2.3 及更早版本的结果不能直接比。文献服务限流时相应条目记为“无结论”，不算漏检。数据在 `tar_lab/evals/data/`。
- **审稿和真人评审差多少**：`tarlab eval review --venue ICLR [--n 20] [--papers 目录]`。从会议公开的评审数据里抽一批论文（一半录用、一半拒稿；不带 `--papers` 时只列出抽到的论文和下载地址），你把论文放进目录（`<OpenReview 编号>.pdf`、`.txt` 或 `.md`），模型按平台审稿人的要求逐篇打分并给出录用或拒稿，再和真人评审比较：打分与真人平均分的等级相关、平均偏高或偏低多少、录用拒稿判断一致的比例、把拒稿论文判成录用的比例。审稿前会去掉标题和作者、会议状态行、致谢。注意：录用论文公开的是终稿，已经按评审意见改过，所以结果偏乐观，只能当上限看；用主 Agent 的模型，每篇要读全文，花费比其他评测高。
- **可复现包**：`tarlab repro pack <项目> <新目录>` 把别人核对最终数字需要的东西打成一个目录：工作区（代码、配置、封存的评估、结果、论文）、每个文件的哈希、账本里关于封存评估的记录（封存了哪些文件、运行期间有没有被改动）、评估协议原文。超过 100 MB 的文件（`--max-file-mb` 可调）和可能含密钥的文件不复制，只列出名字和哈希；账本本身不放进去，因为里面有你和 Agent 的对话。`tarlab repro verify <包>` 核对哈希；`tarlab repro rerun <包> <工作目录> --command "<协议里的命令>"` 在包的副本里重跑（命令必须原样出现在协议里），再逐个数字比较 `results/final/` 里的 JSON（相对误差默认 1e-6）。数字对得上，说明包里的代码和数据在这台机器上能得到这些数字；它不能证明当初的运行是诚实的。
  - 含最终评估协议和结果目录的项目在结题时自动导出到项目内的 `artifacts/reproduction-<决策序号>/`，包路径写入结题事件。跨机复现也可手工运行 `tarlab repro pack PROJECT PACKAGE --portable`。先在项目工作区准备 `eval/final/reproduction.json`，指定协议中的 `command`、已有锁文件 `environment_lock`，以及 `datasets`（各项含 `path`、`source`、`sha256`）；模拟生成的数据填写空数组及 `data_generation`。在第二台机器按锁文件安装环境，运行 `tarlab repro rerun PACKAGE EMPTY_DIR`。单独传输的大数据可由 `--data-dir DIR` 按同一相对路径提供，执行前核对哈希。
  - 可信评测新增 `--only rigor-reviews`（28 个脱敏改写的公开 ICLR 审稿案例，按已知问题计算召回）和基于故障记录的 `--only memory`（10 条记录、11 个查询、4 个应用场景）。旧的虚构记忆和重复/矛盾案例保留在 `--only memory-synthetic`。三组结果分别报告。[公开评审来源](https://github.com/allenai/PeerRead/tree/master/data/iclr_2017/train/reviews)


- **远程 GPU 机器（例如恒源云）**：实验需要比本机更大的显卡时，工程师和最终评估工单可以在远程机器上执行，Agent 仍在本机。
  - 配置：`~/.config/tar-lab/remote.toml`（格式见 `tar_lab/remote/config.py`）写机器的 SSH 别名、工作目录（恒源云用 `/hy-tmp/...`）、显卡、每小时价格（可用人民币，按 `[exchange_rates]` 折算）、计费方式（`hourly` 按量 / `prepaid` 包日包周）、空闲多久关机和单次时长上限。只用 SSH 密钥登录：先 `ssh-keygen -t ed25519`，用控制台给的密码执行一次 `ssh-copy-id -p <端口> root@i-N.gpushare.com`，再在 `~/.ssh/config` 里写 `Host hy-4090` / `HostName` / `Port` / `User root`；密码不交给平台，也不写进任何文件。`tarlab remote check hy4090` 检查能否连上。配了多台机器时，平台用正在运行的那台；都没开时，先筛出“单价 × 时长上限”不超过剩余预算的机器，再取小时单价最低的；同价时按配置顺序。
  - 运行：主 Agent 给要用 GPU 的工单标 `compute: remote`。机器没开时平台先按“单价 × 时长上限”检查预算，再通知你去控制台开机，你回复“已开机”、平台连上后才派工单；连不上会再问一次。工单只能通过平台的 `remote` 工具操作机器（上传、短命令、后台任务、取回 `results/`），每次调用记进账本。
  - 计费和关机：用机时长 × 单价计入项目花费。按量计费时，没有远程工单、也没有在跑的后台任务超过 `idle_minutes`，或到了 `max_hours`，或项目结束、暂停，平台先取回 `results/`，再执行 `shutdown` 关机并通知你；再次开机仍要你在控制台操作。`idle_minutes = 0` 表示空闲不关机，只在时长上限或项目结束、暂停时关机。时长上限和空闲关机都由本机的项目进程执行；为了防止本机休眠、断网或进程被杀后机器一直计费，平台开始用机时会在机器上留一个看门狗：平台失联、同时没有后台任务在跑超过 `watchdog_minutes`（默认 60，设 0 关闭）时，机器自行关机。它不会打断正在跑的任务；它关机时没来得及取回的结果留在机器上，要重新开机才能取回。包日包周不关机，也不计入花费。恒源云按量实例关机 24 小时后会清空 `/hy-tmp`，所以结果一定要取回。
  - 封存的最终评估：只能用 `remote_final`。命令必须原样写在 `eval/final/protocol.md` 里；平台上传封存文件并核对哈希，以一次批处理运行，结束后再核对一次，只取回 `results/final/<工单>/`。远程改动了封存文件、回传里夹带封存文件、或没有经过 `remote_final` 收尾，都按封存被破坏记录和披露。平台无法证明远程机器本身可信（需求 §15“远程执行与封存”第 6 条）。
  - 选机器、排队和续跑：工单可以写 `host` 点名用哪台（比如要大显存），否则按上面的规则选；一个项目同一时间只用一台，别的机器正在用或正在等开机时，点名另一台的工单会被退回并说明原因。后台任务默认独占显卡：前一个还在跑时，后一个排队等（状态 `queued`，用 `flock`），轻量任务可以设 `exclusive: false` 并行。每个任务有 `TARLAB_CHECKPOINT_DIR`（`checkpoints/<任务>/`）和 `TARLAB_RESUME`；到时长上限被停掉的任务，账本记下它的编号和命令，主 Agent 下次能看到，机器再开时用 `remote_job_resume` 以同样的命令续跑，任务自己从检查点接着训练（机器的磁盘要还在）。
  - Slurm 集群：`scheduler = "slurm"`、`start = "always_on"` 的机器是集群的登录节点，后台任务用 `sbatch`（加上 `slurm_options`，如 `--gres=gpu:1`）提交，在集群的队列里排队，`scancel` 取消。平台不关这类机器；租用结束时还没跑完的任务会被取消并记下，可以续跑。真实集群上还没测过。
- **状态放在哪里（服务器、容器）**：项目的全部状态（账本、工单、尝试记录、快照、工作区）都在项目目录里，位置由你指定（`tarlab new <目录>` 或 `projects.create(root, ...)`）。平台自己的其余文件都跟随 XDG 变量：配置（`models.toml`、`literature.env`、`compute.toml`、Undermind 凭据）在 `XDG_CONFIG_HOME`，缓存（文献、引用核验、会场数据、Matplotlib）在 `XDG_CACHE_HOME`，限速器和终端历史在 `XDG_STATE_HOME`，科研记忆在 `XDG_DATA_HOME`（或 `TARLAB_MEMORY_DIR`）。在容器里运行时，把项目目录和这三个变量都指到持久存储上，就不会往 `$HOME` 写任何东西（有测试覆盖）；变量要在进程启动前设好。进程被杀或机器重启后，对同一个项目目录重新运行 `tarlab run`（或 `projects.run(root)`）就从账本续跑：已完成的工单不会重做，中断的工单按执行者的方式续接或重做（API 工单从工作区现状重做）。
- **程序调用接口**：`tar_lab/orchestration/projects.py` 提供不经过终端界面的项目操作：`create`（新建项目并提交想法）、`advance`（让主 Agent 写立项问题或起草立项书）、`intake`/`pending`（待回答的问题和待确认的立项书）、`answer`（立项问题和运行中的提问、审批都用它）、`confirm`/`reject`（确认或驳回立项书；驳回时附意见就按意见重写，不附就重新提问）、`say`、`status`、`events`（某个序号之后的账本事件）、`pause`/`stop`/`resume` 和 `run`（驱动项目，立项阶段也会等待回答）。返回值都能直接序列化成 JSON。立项是事件驱动的：问题写进账本就返回，回答是下一次调用；进程重启后从账本接着走。终端里的 `tarlab new` 和交互界面用的是同一套步骤。

## 平台命令

```bash
uv run tarlab undermind login          # 浏览器授权 Undermind（一次性；之后自动刷新令牌）
uv run tarlab undermind status         # 查看凭据状态（不联网）
uv run tarlab undermind tools          # 列出工具及权限判定（默认只读）
uv run tarlab undermind call <tool> --args '{"key": "value"}'
uv run tarlab engine summary ../runs/circpack/codex/20261116_143042   # 汇总一次引擎运行
uv run tarlab figures setup            # 创建论文图表专用环境（一次性）
uv run tarlab figures build --workspace <工作区>   # 按 figures/spec.toml 生成图表
uv run tarlab venue list --ccf B --sub AI  # 未来一年的 CCF A/B 截稿日期（ccfddl 数据，缓存一天）
uv run tarlab venue show IJCAI 2027        # 某个会议或期刊的等级、截稿、页数、模板
uv run tarlab review calibrate paper --venue ICLR --score 6   # 按会议真实审稿分数校准
uv run tarlab compute status               # 云 GPU 的提供方和花费规则（compute.toml）
uv run tarlab submit <项目> experiment_plan plan.md   # 交自己的方案，AI 审查后才开始实验
uv run tarlab memory search "门钥匙 世界模型"           # 关键词检索科研记忆；list/show/retire/delete/export
uv run tarlab memory recall "小型世界模型的规划预算"     # 模型挑选的条目及原因（与立项时相同）
uv run tarlab memory profile --set profile.md          # 研究者画像；不带参数是查看
uv run tarlab memory import ~/code/old-project notes.md --note "去年的门钥匙实验"
uv run tarlab memory drafts [<项目>]                   # 记忆草稿（不带项目是导入的）；accept/reject/draft
uv run tarlab memory share <条目>                      # 移进课题组记忆（需要 TARLAB_GROUP_MEMORY_DIR）；unshare 收回
uv run tarlab memory onboard "轻量世界模型" --out 入门简报.md
uv run tarlab memory stats                             # 每条记忆被看过、被用上几次
uv run tarlab memory tidy                              # 找重复和矛盾；合并要逐条 accept
uv run tarlab memory handoff projects/                 # 离组前：还没写回记忆的东西；--draft 补草稿，--archive 存证据
uv run tarlab disclose <项目> --format thesis          # 从账本导出 AI 使用声明和证据
uv run tarlab eval trust --out trust.json              # 可信功能评测集
uv run tarlab eval review --venue ICLR --n 20          # 列出抽到的论文；加 --papers <目录> 开始评测
uv run tarlab repro pack projects/<项目> 包目录         # 可复现包；verify 核对，rerun 重跑并比较数字
uv run tarlab lineage projects/                       # 哪些项目延续自哪些项目
uv run tarlab tex diff 旧论文目录 新论文目录            # 标出增删的对照稿 diff.pdf
uv run tarlab rebuttal check projects/<项目>            # 逐条检查对审稿意见的回复
```

- **投稿场所信息**：会议等级、截稿日期来自 ccfddl/ccf-deadlines（MIT，社区维护），页数、匿名要求和模板来自 `tar_lab/templates/venues/index.toml`（由各 `SOURCE.md` 整理，CCF 等级按第 7 版目录；两者不一致时以本地为准并给出提醒）。立项时主 Agent 拿到真实的截稿列表来出题；立项后平台查一次立项书里的目标会议，记进账本（`venue.facts`），之后每次决策都能看到，目标会议改了会重查。`tex check --venue ICLR` 直接套用该会议的页数（区分是否含参考文献）和匿名检查。
- **审稿校准**：`tarlab review calibrate` 读取 Paper Copilot（papercopilot/paperlists）整理的 OpenReview 公开记录，给出该会议最近一年的打分刻度、各平均分段的录用率和最相似的投稿及其分数和结果，写进 `reports/calibration.md`。目前有数据的会议：ICLR、NeurIPS、ICML、CVPR、ICCV、ECCV、AAAI、IJCAI、CoRL、RSS、ICRA、IROS、ACM MM（各会议公开的字段不同，没有打分或拒稿记录的会说明）。OpenReview 对匿名请求要求人机验证，所以审稿正文要在 `literature.env` 里配 `OPENREVIEW_USERNAME` 和 `OPENREVIEW_PASSWORD` 才能取到。
- **云 GPU（只有接口）**：`tar_lab/core/compute.py` 定好了提供方接口、花费闸门和账本记录：每次租用按“单价 × 时长上限”算最坏花费，必须同时在项目剩余预算和 `~/.config/tar-lab/compute.toml` 的单项目上限之内，默认每次都要你批准；租用中的机器按小时计入项目花费。目前没有接任何云服务商。

## 文献检索密钥

Undermind 不可用时，Agent 用 `literature` 工具查 OpenAlex、Semantic Scholar 和 arXiv（`tarlab literature search "world models"` 可以手动试）。不配密钥也能用，但 Semantic Scholar 的匿名额度是所有匿名用户共享的，经常返回 429。

- **Semantic Scholar 密钥**：在 <https://www.semanticscholar.org/product/api> 点 “Request an API Key” 申请（免费）。密钥给你独享的 1 次/秒（所有接口合计）。
- **放在哪里**：后台服务（systemd 用户服务）和每张工单启动的文献服务进程不一定继承你 shell 里的环境变量，所以建议写进 `~/.config/tar-lab/literature.env`（遵循 `XDG_CONFIG_HOME`；也可用 `TARLAB_LITERATURE_ENV` 指定别的路径），格式和 `email.env` 一样，每行 `KEY=VALUE`，`#` 开头为注释，值可以加引号：

  ```bash
  mkdir -p ~/.config/tar-lab
  cat > ~/.config/tar-lab/literature.env <<'ENV'
  TARLAB_S2_API_KEY=你的密钥
  # TARLAB_OPENALEX_API_KEY=...      # 可选，OpenAlex 密钥
  # TARLAB_OPENALEX_MAILTO=you@example.org
  ENV
  chmod 600 ~/.config/tar-lab/literature.env
  ```

  支持的键：`TARLAB_S2_API_KEY`（或 `SEMANTIC_SCHOLAR_API_KEY`）、`TARLAB_OPENALEX_API_KEY`（或 `OPENALEX_API_KEY`）、`TARLAB_OPENALEX_MAILTO`，以及审稿校准用的 `OPENREVIEW_USERNAME`、`OPENREVIEW_PASSWORD`（只用来登录后读取公开审稿）。同名环境变量优先于文件。文件对其他用户可读时会在 stderr 提醒你 `chmod 600`；密钥本身不会写进日志。
- **限速**：最多 3 张工单并行，各有自己的文献服务进程，所以本机所有进程共用一个限速器（`~/.local/state/tar-lab/rate/`，遵循 `XDG_STATE_HOME`）：Semantic Scholar 两次请求至少间隔 1.05 秒（有没有密钥都一样，可用 `TARLAB_S2_MIN_INTERVAL` 调整），arXiv 至少间隔 3 秒（`TARLAB_ARXIV_MIN_INTERVAL`）。遇到 429/503 时按服务器的 `Retry-After` 等待（最多 60 秒），没有这个头就指数退避。
- **检查配置**：`tarlab literature status` 显示密钥文件路径与权限（不是 0600 会警告）、Semantic Scholar / OpenAlex 密钥和 mailto 是否已设置及来源（环境变量名或文件，密钥最多只显示末 4 位）、各来源的最小请求间隔和距上次请求的时间。加 `--online` 会对每个来源发一次最小请求（走同一套请求头、密钥和限速器），报告 OK / HTTP 状态 / 错误和延迟；带密钥时 401/403 表示密钥无效，全部失败时退出码为 1。加 `--json` 输出 JSON。

## 引擎与上游

`engines/ai-scientist-v3/` 只保留了上游的想法搜索循环（investigation），任务起草、消融、上游自带的最终评估、事后分析、写论文、外部评审、网页查看器、容器支持和并行 worker 都已删除，所以不再从上游合并更新。删了什么、为什么删，见 [patches/ai-scientist-v3/README.md](patches/ai-scientist-v3/README.md)。需要和上游完整流程对比时，用 `engines/ai-scientist-v3-original/`（工单执行者 `ai-scientist-original`，同样原生运行）。

## 版本

- **未发布**：
  - 新增：远程机器上的看门狗（`watchdog_minutes`）。平台失联且没有后台任务在跑超过设定时间，机器自行关机；不打断正在跑的任务。
  - 科研记忆：课题组共享的记忆（`TARLAB_GROUP_MEMORY_DIR`，逐条共享，记作者）和课题组画像；入门简报（`tarlab memory onboard`）；使用统计（`memory stats`）、新结果推翻旧条目、合并重复和列出矛盾（`memory tidy`）；并入另一份记忆（`memory absorb`）；超过 80 条时先由模型写中英文关键词再检索；离组交接（`memory handoff`）。
  - 项目：延续以前的项目（`tarlab new --parent`，`tarlab lineage`）；审稿意见入口可生成对照稿（`tarlab tex diff`），逐条回复要通过检查（`tarlab rebuttal check`）才能结束；可复现包（`tarlab repro`）。
  - 远程机器：多台时在预算内选小时单价最低的，工单也可以点名（`host`）；后台任务默认排队独占显卡；被时长上限停掉的任务可以从检查点续跑（`remote_job_resume`）；支持 Slurm 集群（`scheduler = "slurm"`，未在真实集群上测过）。
  - 评测：可信评测集扩充（引用 53、撞题 26、严谨性 49、记忆 25 个查询和 10 个想法，新增整理功能的评测）；审稿与真人评审的对比（`tarlab eval review`）。
  - 修复：FIX-016（题目真实但 DOI 或 arXiv 编号指向另一篇论文的引用被判为已核实）。
  - 以上涉及模型的部分只用假模型测过；引用核验的评测实跑过一次。
- **0.2.3**：远程 GPU 机器在真实实例上通过冒烟测试后的修正。
  - 修复：项目结束或暂停时，由 `step()` 负责结束远程租用并关机。此前只有 `run()` 会关机，逐步调用 `step()` 的调用方会让按量计费的机器一直开着（终端和程序调用接口用的是 `run()`，不受影响）。
  - 新增：`remote.toml` 里 `idle_minutes = 0` 表示空闲不关机，只在时长上限或项目结束、暂停时关机；负数会报配置错误。
  - 验证：在恒源云 RTX 5070 按量实例上通过了连接检查、上传、短命令、后台任务、终止任务、取回与哈希核对，以及一次租用流程（开机通知、工程师工单、取回、关机、记账；主 Agent 由脚本代替），记录见需求 §15。远程封存的最终评估和完整项目还没在真实实例上跑过。
- **0.2.2**：
  - 修复：FIX-015（导入时 `Authorization: Bearer` 后 8 到 31 位的令牌漏遮，批量目录里的汇总文件和 README 读不到），详见 [缺陷记录](docs/system_defects_and_remediation_log.md)。
  - 新功能：远程 GPU 机器（需求 §15 C10、C11 第一版）。工程师和最终评估工单可以经 SSH 在远程机器上执行；需要用户在服务商控制台开机的机器（如恒源云），由平台通知开机、记账，空闲或到时长上限时取回结果并关机；封存的最终评估在远程只能通过 `remote_final` 运行一次，前后核对封存文件。还没在真实实例上跑过完整项目。
- **0.2.1**：科研记忆用于实际科研。
  - 新功能：研究者画像（`tarlab memory profile`，立项、决策和相关工单整份附上）；导入自己的笔记、文档、论文和代码仓库（`tarlab memory import`，可 `--dry-run`，用户逐条确认）；由模型跨语言挑选相关条目并说明原因；主 Agent 写明用了哪几条记忆（`memory_used`），选题报告写与以往工作的关系，审稿对照已记录的失败；记忆效果评测（`tarlab eval trust --only memory`）。
  - 修复：记忆起草和挑选的花费计入主 Agent 花费；导入按文档、汇总表优先读取，支持 GBK；导入时的密钥遮蔽覆盖更多写法，Notebook 不读输出；记忆目录在 Git 仓库里时提醒。
- **0.2.0**：第二版（需求文档 §16）。
  - 新功能：可调自主度（`autonomous` / `checkpoints` / `human`，新增 `claims` 审批点，审批点由程序强制）；AI 审查用户自己的决定；跨项目科研记忆；从账本导出 AI 使用声明；决策简报；新入口（论文、审稿意见、查新、搁置课题）；可信功能评测集（`tarlab eval trust`）。
  - 修复：FIX-011（wheel 缺会场模板）、FIX-012（主 Agent 放宽立项书、标错阶段绕过闸门）、FIX-013（“自己作答”判断、审查采纳超时、记忆容错、声明指纹、复现入口）、FIX-014（设计核查豁免过宽、采纳回复只认原文），详见 [缺陷记录](docs/system_defects_and_remediation_log.md)。
- **0.1.0**：第一版。
