# Notes for coding agents

- Checks: `env -u PYTHONPATH .venv/bin/ruff check . && env -u PYTHONPATH .venv/bin/mypy tar_lab tests && env -u PYTHONPATH .venv/bin/pytest -q`.
  This machine's shell exports a ROS `PYTHONPATH` whose pytest plugins break the suite; always clear it.
- A project may be running (`tarlab run`) while you work. Its Undermind proxy is started fresh per order as
  `python -m tar_lab.cli undermind serve`, so `tar_lab/cli.py` must stay importable at all times; import optional
  subsystems (e.g. `tar_lab.tui`) lazily.
- Never modify `engines/ai-scientist-v3-original`; it must stay byte-identical to upstream.
- New dependencies: versions released at least 7 days ago (`[tool.uv] exclude-newer` enforces this).
- `engines/ai-scientist-v3` is a trimmed fork (investigation loop only, native, no Docker) and no longer tracks upstream.
  Its checks: `cd engines/ai-scientist-v3 && env -u PYTHONPATH .venv/bin/ruff check src tests && env -u PYTHONPATH
  .venv/bin/mypy src tests && env -u PYTHONPATH .venv/bin/pytest -q -n 8 -p no:cacheprovider tests`.
- Engine agents launch through `../.tools/headless/dist/cli.js`; PDFs build with the TeX Live in
  `../.tools/texlive/<year>` (`latexmk`), falling back to `../.tools/tectonic/bin/tectonic`.
  `../.tools/texlive-arxiv/2025` is arXiv's frozen TeX Live for `tex check --arxiv`; never `tlmgr update` it.
- Paper figures/tables run in their own env `../.tools/figures/venv` (`tarlab figures setup`, pinned by
  `tar_lab/figures/requirements.lock`). `tar_lab/figures/runtime/` runs in that env, not the platform's: keep it
  free of `tar_lab` imports, and keep the table helpers in `tarlab_fig.py` stdlib-only (tests import them).
- Executors are built in `tar_lab/orchestration/executors.py` (not `cli.py`); front ends other than the terminal use
  `tar_lab/orchestration/projects.py`. Tests of API models use the local fake service in `tests/fake_openai.py`, never
  the network.
- TAR-Lab is the owner's independent personal project. Do not shape it around the Huawei ICT competition or any
  copy derived from it; competition requirements are handled in that copy's own repository. Requirements here
  (e.g. `docs/requirements.md` §15) are driven by TAR-Lab's own needs only.
- The research memory (`$TARLAB_MEMORY_DIR`, default `$XDG_DATA_HOME/tar-lab/memory`) holds the owner's private
  research and lives outside the repository; never copy entries, the profile or imports into the repo. Tests get a
  temporary memory directory from `tests/conftest.py`; evaluations use versioned synthetic cases and anonymized public incident records. Never read the live store for evaluation.
  A group's shared memory (`$TARLAB_GROUP_MEMORY_DIR`) is a second directory read beside it; who may read and write
  is the file system's business, so never present the store's author rules as access control.
- Remote GPU machines (`tar_lab/remote`, `remote.toml`): tests drive the same transport through `bash -c` against a
  local directory (`tests/test_remote.py`), never real SSH. Hosts log in with SSH keys only; never store passwords.
