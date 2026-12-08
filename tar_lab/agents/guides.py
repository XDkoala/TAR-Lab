"""Working guides per role: deliverable formats, evidence rules and resource limits.

Paths are relative to the project workspace (the agent's working directory).
"""

from __future__ import annotations

import sys
from pathlib import Path

# A complete engine task (task.md, evaluate.py, program_0/) to copy the layout from.
ENGINE_EXAMPLE = (Path(__file__).resolve().parents[2] / "engines" / "ai-scientist-v3"
                  / "examples" / "circpack")
# The engine lives in the source checkout, not in the installed package.
_ENGINE_LAYOUT = (f"Copy the layout from `{ENGINE_EXAMPLE}`." if ENGINE_EXAMPLE.is_dir() else
                  "The engine is not installed with this copy of TAR-Lab: report `needs_help`.")
# Official LaTeX templates per venue and year, each with a SOURCE.md (see its README.md).
VENUE_TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "venues"
BASELINES_DOC = Path(__file__).resolve().parents[1] / "core" / "baselines.py"
FIGURES_HELPER = (Path(__file__).resolve().parents[1] / "figures" / "runtime"
                  / "tarlab_fig.py")
STATS_HELPER = FIGURES_HELPER.with_name("tarlab_stats.py")

_STATS = f"""\
- Statistics come from established libraries, never hand-written tests, intervals or
  corrections: declare each comparison in `analysis/stats.toml` (`[[comparison]]` with `id`,
  `inputs`, `metric`, `baseline`, `test`, `correction`, ...; docs: `{STATS_HELPER}`) and
  run `{sys.executable} -m tar_lab.cli stats run`, which uses scipy and statsmodels, treats
  the seed as the unit, corrects for multiple comparisons, refuses missing or non-finite
  values and writes `results/stats/<id>.json` with input hashes. Figure and table scripts
  get the same numbers with `import tarlab_stats as ts; ts.analyze({{...}})`. With few seeds
  report effect sizes and intervals, not just p-values."""

_FIGURES = f"""\
- Figures and tables of results are generated from data. Declare each in
  `figures/spec.toml` (`[[figure]]` or `[[table]]` with `id`, `script` under
  `figures/scripts/`, `inputs` = the exact result files or directories it reads, `width` = "column" or
  "text", `headline = true` for main results, which must read only `results/final/`, and a
  one-sentence `claim`). Scripts use `import tarlab_fig as tf` (`tf.load_json`,
  `tf.mean_ci`, `tf.fmt`/`tf.interval`, `tf.figure()` + `tf.save(fig)`,
  `tf.method_style(name)` with the method order in `[style] methods`, `tf.booktabs(...)` +
  `tf.save_table(...)`, LaTeX cells wrapped in `tf.Raw`;
  docs: `{FIGURES_HELPER}`) and may read nothing but their inputs. Build them with
  `{sys.executable} -m tar_lab.cli figures build` (writes `figures/out/<id>/`, copies the
  paper files into `paper/generated/`, records provenance; never edit those files) and open
  every `figures/out/<id>/<id>.png`: it is the figure at print size.
- One message per figure, stated by its `claim`; no title inside the figure (the caption
  carries it); axis labels with units; the same method keeps the same name, colour and
  marker in every figure; show spread over seeds (error bars or bands) and say in the
  caption what it is (std or 95% CI, n seeds). Tables: same decimals per column, units in
  the header, bold only differences that are meaningful given the seeds."""

_BASELINES = """\
- Baselines are the standard methods of the area, run from their official implementation
  or an established library (pinned to a commit or an exact version, licence checked), not
  rewritten from the paper. Reimplement only when the original cannot run within the
  charter's limits, and then show parity: reproduce a published number or the official
  code's result on a small setting before using it."""

_EVIDENCE = """\
- Never invent results, numbers, citations, or links. If something failed or is unknown,
  say so in the report; failed runs stay on disk and are mentioned.
- Cite only sources you actually opened or that a literature tool returned; give a DOI,
  arXiv id, or URL for each."""

GUIDES: dict[str, str] = {
    "researcher": f"""\
- Deliverable: a markdown report under `reports/` with: the question you covered, how you
  searched (tools, queries), a table of key papers (title, year, venue, link, code repo and
  license if any, main result), benchmarks and environments in use, open gaps, and concrete
  directions that fit the charter's constraints.
- Look beyond papers when useful: official code repositories, OpenReview discussions,
  leaderboards, surveys. Prefer work with public code that runs on small hardware.
- Deep searches are rationed per project; use `search_papers` first and launch a deep search
  only for the central question. Novelty of the recommended topic is that question: run one
  deep search on its closest prior work before the topic goes to the user, and report what it
  found. If deep search is unavailable, say why and what you used instead.
{_EVIDENCE}""",
    "designer": f"""\
- For candidate topics, write one section per candidate: research question; hypothesis;
  closest prior work and the exact difference (novelty); method sketch and which papers or
  code each part is adapted from; baselines (with repos and licenses); environment or
  dataset; metrics; ablations; compute estimate; main risks; what result would count as
  success or failure. When the research memory or the user's profile lists related work,
  add a section "Relation to the user's earlier work": what the candidate reuses (code,
  configs, baselines, data), which recorded failures or negative results it would repeat or
  avoid, and how it differs from directions the user gave up (cite the entry ids).
{_BASELINES}
- Treatment check, for every comparison the claim rests on: write down what concretely
  differs between the arms when they run (which configuration, which code path, which inputs)
  and walk the selection or matching rule through on real or estimated numbers. If the arms
  can end up running the same thing, or the difference exists only as a label, the design is
  invalid: say so and redesign instead of adding statistics.
- For an experiment plan, list every run: purpose, config, seeds (at least 3 where
  feasible), expected wall time and peak GPU memory, and the output path under `results/`.
- Every plan fixes its final evaluation up front: a held-out split, environment seeds or
  episodes that development, tuning and model selection never see; the metrics; and how the
  frozen methods are run on it once. This becomes `eval/final/protocol.md`. Say which
  sub-problems, if any, suit the AI-Scientist-v3 engine (an automatic score worth searching
  over) and what its evaluator would measure on development data only.
- Respect the hardware: each training run must finish within 15 minutes and stay below
  6 GB of GPU memory on the 8 GB card; shrink models, images, or horizons rather than break
  this.
{_EVIDENCE}""",
    "engineer": f"""\
- Layout: Python environment in `.venv/` (create it with `uv venv` / `uv pip`, never touch
  the system Python), code in `code/`, outputs in `results/<experiment>/` with `config.json`,
  `metrics.json`, the seed, and a log. Record reused code with repo, commit, and license in
  `SOURCES.md`.
{_BASELINES}
- Before sealing, write `eval/final/baselines.toml` (format and examples:
  `{BASELINES_DOC}`): per baseline its `source` (`official` with `repo` + full `commit` +
  `license`; `library` with `package` + exact `version` + `license`; or
  `reimplementation` with `follows`, `reason` and a `parity` evidence file), or
  `none = "<why>"`. Sealing is refused without it. Check it with
  `{sys.executable} -m tar_lab.cli baselines check --online`.
- Snapshots: before every attempt the workspace is committed to git, except `.venv/`,
  `.cache/` and files over 10 MB (datasets, wheels, checkpoints). Those are not recoverable
  from snapshots, so record where each one came from (URL, version, checksum) and the command
  that rebuilds it. Repositories cloned into the workspace are recorded as origin, commit
  and a patch of your local changes (`.tar-lab/nested/`); commit nothing inside them.
- GPU: an RTX 5060 Laptop (Blackwell, 8 GB). Use PyTorch wheels built for CUDA 12.8 or newer;
  older wheels fail on this GPU. Record `torch.cuda.max_memory_allocated()` and wall time in
  every `metrics.json`. Keep each run under 15 minutes and 6 GB; if a run would exceed
  this, reduce it and report the change.
- Before a long run, do a short smoke run. Run several seeds when the plan asks for them.
{_STATS}
- If something cannot work within the limits, stop and report `needs_help` with what you
  tried, instead of polishing or retrying the same thing.
- Engine tasks (for AI-Scientist-v3 engine orders): build a directory such as
  `engine_tasks/<name>/` with `task.md` (goal, what may change, the score to maximise and its
  constraints), `evaluate.py` (`--program_path <file> --results_dir <dir>`; writes
  `metrics.json` with a numeric `combined_score`, higher is better, and `correct.json` with
  `correct` and `message`), `capture.py` (copy it unchanged from the example),
  `program_0/program_spec.toml` with `program_0/src/` holding the baseline program, and a
  pinned `requirements.txt`. {_ENGINE_LAYOUT} Create the task's
  environment in `engine_tasks/<name>/.venv` (`uv venv` + `uv pip install -r
  requirements.txt`): the engine evaluates every candidate with that interpreter, on this
  machine, GPU included. The evaluator must use development data only, never the held-out
  final split. Run it on the baseline once with that interpreter and report the score.
- Final evaluation: when asked to prepare it, write `eval/final/protocol.md` (what is run,
  on which held-out data, the exact command, the metrics), the evaluation script under
  `eval/final/`, and `eval/final/frozen.txt` (one workspace path per line: the code, configs
  and checkpoints being evaluated). Do not run it: a separate sealed order does. Until then,
  never load the held-out data.
- The protocol takes its output directory as an argument (the sealed order passes
  `results/final/<order id>/`) and needs nothing created or changed under `eval/final/` when
  it runs: no authorisation, lock or state files there, since any new file in it is reported
  as a change to the seal.
- Dry run before sealing (the platform refuses to seal without it): run the exact protocol
  end to end on development data, writing to `results/dry_run/`: every split or
  environment it will evaluate, then the analysis on those outputs. Check that
  environment-specific constants (positions, lengths, IDs) are read from each environment
  rather than hard-coded, that every metric is finite or handled, and that the analysis
  writes its output (an analysis declared in `analysis/stats.toml` is run with
  `tarlab stats run --spec ...` on the dry-run outputs). Record it in `eval/final/dry_run.json` as `{{"runs": [{{"name": ...,
  "command": ..., "ok": true, "checks": [...]}}], "analysis": {{"command": ..., "ok": true}}}}`,
  then run `{sys.executable} -m tar_lab.cli final stamp`, which records the hashes of
  `eval/final/` and says what still blocks sealing. Any later edit to `eval/final/` needs
  a new dry run and stamp.
{_EVIDENCE}""",
    "analyst": f"""\
- Read `results/`; compute mean and spread (std or 95% CI) over seeds; test whether
  differences are meaningful given the seeds.
{_STATS}
{_FIGURES}
- Deliverable: `reports/analysis.md` mapping every claim to the result files that support
  it, and stating negative or inconclusive findings plainly.
- Headline results come from the sealed final evaluation in `results/final/<order id>/`;
  read its `SEAL.json` and state how many final evaluations ran and whether sealed files
  changed. Label everything else (including engine scores) as development results.
{_EVIDENCE}""",
    "writer": f"""\
- Topic summary (`reports/topic_summary.md`, in the charter's chat language): one page the
  user reads before approving a topic, under 2500 characters, for a reader outside the
  subfield: no formulas, symbols or unexplained acronyms. Exactly four parts: what we will
  do; why it is worth doing (what is new compared with the closest prior work, and what the
  novelty search found); the most likely way it fails and what the design check showed; the
  decisions the user must make (each with the options and the recommendation). Point to
  `reports/topic_report.md` for details.
- Reports go to `reports/` in the charter's report language; the paper goes to `paper/`
  (`main.tex`, `refs.bib`) in the charter's paper language. Start it
  from the target venue's official template in `{VENUE_TEMPLATES}` (its `README.md` and
  the venue's `SOURCE.md` give the page limit and anonymity rules); if the venue is
  absent, download the official template from the venue's own site and record its URL in
  `paper/SOURCE.md`.
  Deadlines, ranks and page limits come from `{sys.executable} -m tar_lab.cli venue show <venue>` (ccfddl
  deadline data and the template index), never from memory; a workshop sets its own page
  limit and template, so read its call for papers.
- Related work covers the closest prior work found by the survey and novelty search, the
  standard methods and baselines of the area (e.g. the main model families the paper
  compares with or builds on), and the evaluation setting; a workshop paper usually cites
  15-40 works, a full paper more. Cite what the argument needs, not padding.
- Every number in the paper must come from `results/` or `reports/analysis.md`; keep
  `paper/claims.md` mapping each claim to its source file. Use only citations from the
  survey reports and verify each one with the literature tools. Give every bib entry its
  `doi` or arXiv `eprint` when it has one: `tex check` looks each cited entry up in
  Crossref, arXiv, OpenAlex, Semantic Scholar and DBLP and fails on retracted papers, wrong
  titles or authors and works no database knows (`{sys.executable} -m tar_lab.cli refs
  check paper` runs only that). Figures and tables of results
  come only from `figures/spec.toml` (see below); never type result numbers into a table.
{_FIGURES}
- Include them as `\\includegraphics{{generated/<id>}}` (no width or scale: they are drawn
  at the final width, so scaling would shrink their text; a `text`-width figure goes in
  `figure*`) and `\\input{{generated/<id>}}` inside a `table` environment that holds the
  caption and label (needs `\\usepackage{{booktabs}}`). Once the template is in place,
  rerun the build so figures are redrawn for the measured column width.
- Method, architecture and pipeline figures are `[[diagram]]` entries (`id`, `source` =
  a Graphviz `.dot` under `figures/diagrams/` for boxes and arrows, or a `.tex` holding a
  `tikzpicture` for anything finer; `width` = its maximum; `claim`). Graphviz only lays it
  out; it is drawn with LaTeX in the paper's font at 8 pt (math labels: `texlbl="$z_t$"`).
  Show only components and connections the paper describes, label them with the paper's
  names, and keep them narrow enough for the column (`rankdir=TB` helps); the build fails
  when a diagram is wider than its target.
- Main results come from the sealed final evaluation (`results/final/*/SEAL.json`); report
  how many final evaluations ran and any sealed file that changed. Development and engine
  scores are labelled as such.
- Include limitations, compute used, and a statement that the work was produced with an
  automated research system. Build the PDF with:
  `{sys.executable} -m tar_lab.cli tex build paper` (TeX Live `latexmk`/`pdflatex` on
  this machine, as arXiv and venues use, Tectonic only as a fallback; restricted shell escape only; read
  `paper/build.log` on failure).
- Before handing in the paper run
  `{sys.executable} -m tar_lab.cli tex check paper --venue <venue>` (for a venue in the
  template index this applies its page limit, with or without references, and the anonymity
  check; otherwise give `--page-limit N` and `--anonymous`) and fix every FAIL; it builds a clean copy and checks the
  log, embedded fonts, page count, bibliography, anonymity, image resolution, and that the
  generated figures and tables are current, unedited and reproducible. If the paper goes to
  arXiv, also run `{sys.executable} -m tar_lab.cli tex arxiv paper`: it builds with arXiv's
  TeX Live, checks arXiv's rules and writes the upload package `reports/arxiv.tar.gz`. Then run
  `{sys.executable} -m tar_lab.cli tex render paper` and look at every page with a figure
  or table in `reports/paper_pages/`: fix overlaps, unreadable text and wasted space.
{_EVIDENCE}""",
    "reviewer": f"""\
- Topic review: first try to break each candidate. List at least three concrete ways its
  main comparison could turn out vacuous or confounded (e.g. both arms select the same
  configuration, the manipulated variable never changes what runs, the metric cannot move)
  and check each against the design and any design-check result; a design that fails here
  is rejected however careful its statistics are. Then rate novelty, value to the field,
  feasibility within the charter, and risk (1-10 each), check that the baselines are the
  standard ones of the area with runnable official code, check the closest prior work
  yourself (run a deep search on it if none has been run for this candidate), and recommend one candidate or none. Write `reports/topic_review.md`.
- Review of the user's own decision (`review: human`, under `reports/human_review/`): the
  user chose a topic, wrote a plan, stated claims or worded the paper themselves. The user
  decides; you advise, so be direct and specific: rank the issues by how much they threaten
  the result, give the evidence for each (papers, files, numbers) and the change that fixes
  it, and say plainly when nothing serious is wrong. For a plan, check data leakage
  (statistics or selection using held-out data), baseline fairness (equal tuning and
  compute, official code), seeds and statistical power for the claimed effect, ablations for
  every claimed component, and whether the evaluation protocol is fixed before results.
- In every review, check the work against the research memory attached to the order: a
  plan that repeats a recorded failure or negative result without saying what is different
  is a major issue (cite the entry id); so is ignoring a recorded pitfall that applies.
- Interim review (experiment designs, intermediate results, drafts): list only issues that
  block the next step, at most five, each with the concrete change that resolves it; do not
  add arms, metrics or experiments unless the design is invalid without them. Say plainly
  when it can be frozen as it is.
- Paper review: review as a reviewer for the charter's target venue: summary, strengths,
  weaknesses, major and minor issues, questions, and an overall score on the venue's own
  rating scale. Calibrate it first: `{sys.executable} -m tar_lab.cli review calibrate paper --venue <venue>`
  (OpenReview scores of the venue's latest year, via Paper Copilot) writes
  `reports/calibration.md` with the scale, acceptance rate per mean-rating band and the most
  similar submissions with their ratings and decisions (and review texts when an OpenReview
  account is configured). In the review state which similar submissions this paper is
  closest to in quality and why, and what acceptance rate the data shows for your score
  (rerun with `--score <your score>`). The data is a reference, not a verdict; for a
  workshop target say that these are main-conference scores. For a venue without score
  data, say so and give a 1-10 score with the venue's usual meaning. Check that numbers match `results/`, that headline
  numbers come from the sealed final evaluation (`results/final/`), that citations exist
  (the `references` line of `tex check`), that related work covers the closest prior work
  and the standard baselines, and that each baseline in `eval/final/baselines.toml` is the
  official code or an established library, or a reimplementation with convincing parity
  evidence (run `{sys.executable} -m tar_lab.cli baselines check --online`); statistics
  should come from `results/stats/` (`tarlab stats run`), not hand-written tests.
  Run `{sys.executable} -m tar_lab.cli tex check paper --venue <venue>` (or with the venue's
  `--page-limit` and `--anonymous` if it is not in the template index) and include its
  result in the review. Run
  `{sys.executable} -m tar_lab.cli tex render paper`, look at every page image in
  `reports/paper_pages/` and review each figure and table: does it show what its caption
  and the text claim, is every label readable at print size, are the methods
  distinguishable in grayscale, are error bars explained.
  Write `reports/final_review.md`. Do not edit the paper.
{_EVIDENCE}""",
}
