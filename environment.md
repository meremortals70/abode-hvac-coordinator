# Environment

What the machine an agent is running on has, and what it therefore cannot check.
`AGENTS.md` says *what* to run; this says what is possible where.

Two environments are used. **Confirm which one you are on before trusting a
command.** The Windows machine is `C:\Users\jason\Nextcloud\opencode\projects\`;
the Linux sandbox mounts the same folder at `/projects/`.

## The Windows machine

The one the project was developed on. Has the `.venv` described in
`AGENTS.md` (ruff 0.17.3, mypy 2.4.0, pytest-homeassistant), `py -3`, and the
`GITHUB_TOKEN` user environment variable that the PowerShell publishing snippets
expect.

Runs `ruff`, the pure suite and the simulation. It has the `.venv` with
`pytest-homeassistant-custom-component`, but `tests/ha` has not run reliably
there in practice — **CI is the runner for the Home Assistant suite on both
machines.**

## The Linux sandbox (from 17 November 2026)

Alpine 3.24, running as `www-data`, home `/opencode/home`.

| | |
| --- | --- |
| Python | **3.14.10** |
| git | **2.54.1** — `git push` is blocked, publish through the API |
| **`ruff`** | installable into a temporary venv: `python3 -m venv /tmp/rv && /tmp/rv/bin/pip install "ruff==0.17.3"` |
| **`tests/ha`** | **runs** from a temporary venv: `python3 -m venv /tmp/ha && /tmp/ha/bin/pip install "pytest-homeassistant-custom-component==0.13.375" pytest-cov` (Home Assistant 2026.10.4). Verified 24 November 2026 |
| **`mypy --strict`** | **runs**, from the same venv: `/tmp/ha/bin/pip install "mypy==2.4.0"`, then the CI workaround below. Verified 28 November 2026: *no issues found in 40 source files* |
| `sqlite3` | absent — the recorder database is on the HA host, not here |
| `gh` | absent |
| `jq`, `node`, `perl` | absent; `awk`, `sed`, `grep` (busybox) only |

**Existing venv (check this before claiming HA/mypy/pytest is missing):**
`/opencode/home/reviewvenv` exists in this sandbox. Verified 29 November 2026:
Python 3.14.10, Home Assistant 2026.10.4, pytest 9.0.3, ruff 0.16.3,
mypy 1.18.2, `pytest-homeassistant-custom-component==0.13.375`. It runs
`tests/ha`, `mypy --strict`, and `ruff` here. Its ruff/mypy versions differ
from the CI pins above (ruff 0.17.3, mypy 2.4.0); use the pinned `/tmp/rv`
and `/tmp/ha` venvs when you need CI-equivalent versions or when
`.githooks/pre-commit` is run as configured (it expects `/tmp/ha/bin/mypy`
and `/tmp/ha/bin/python`).

**So here: every check runs, including the types.** Lint, `mypy --strict`,
pure, simulation and `tests/ha`, the last two with coverage. Earlier notes said
otherwise twice — first that the HA suite could not run, then that mypy could
not — and both were false: the HA venv ran the setpoint tests in seconds on
24 November 2026 and caught two of my own tests asserting nothing, and mypy
2.4.0 installed into the same venv on 28 November 2026 and passed 40 files.

**Run `/verify` before pushing, not CI afterwards.** CI is still the only place
both Home Assistant versions are exercised, and it runs `hassfest` and the
per-module coverage gate.

### The exact commands

```sh
# once per sandbox
python3 -m venv /tmp/rv && /tmp/rv/bin/pip install "ruff==0.17.3"
python3 -m venv /tmp/ha && /tmp/ha/bin/pip install \
  "pytest-homeassistant-custom-component==0.13.375" pytest-cov "mypy==2.4.0"

# every time
/tmp/rv/bin/ruff check custom_components tests
mkdir -p /tmp/mypywork && cp -r custom_components mypy.ini /tmp/mypywork/ \
  && touch /tmp/mypywork/custom_components/__init__.py \
  && (cd /tmp/mypywork && /tmp/ha/bin/mypy --strict --config-file mypy.ini custom_components)
python3 -m unittest discover -s tests/pure -t .
python3 -m unittest discover -s tests/sim -t .
/tmp/ha/bin/python -m pytest tests/ha -q
/tmp/ha/bin/python -m pytest tests/pure tests/ha -q \
  --cov=custom_components/abode_hvac_coordinator --cov-branch
```

`mypy` needs the copy because `custom_components` is a namespace package; with an
`__init__.py` added, the relative imports resolve exactly as CI's job does.

Timings, so a timeout can be chosen sensibly: pure suite ~112 s, simulation
~490 s (three tests). Both fit comfortably in a ten-minute timeout.

**No access to the HA host.** `/config/export_window.sh` and the recorder
database live on that machine. Recorder data reaches the agent only as a tarball
the user uploads to `tools/`.

### Line endings — read this before any git command

The worktree files and the blobs are **both LF** now (checked with
`git ls-files --eol` on 24 November 2026: `i/lf w/lf` for every file touched
that day), so a plain `git status` shows only real changes. Add with
`git -c core.autocrlf=false add <files>` and verify with `--numstat` before
committing: additions and deletions should be the same
count on files nobody touched.

`.opencode/memory/*.md` are LF, so they are unaffected.

### Credentials

`GITHUB_TOKEN` is in the environment. It is never printed — see the Credentials
section of `AGENTS.md` for the rules and for the two leaks of 17 November 2026.
The old Windows route (`[Environment]::GetEnvironmentVariable`) does not exist
here; read it from the environment inside the program instead.

### Tools that live here

- `tools/_rev17/review.py` — per-room review of an export: time in band, rule
  timelines, plan decisions, commands, learned curves.
- `tools/_rev17/timeline.py` — a 10-minute cross-entity timeline for a window.
- `tools/_rev17/release_0_10_13.py` — `issues`, `publish`, `release` stages; the
  release stage refuses to run unless CI is green for that commit.
- `tools/` is git-ignored, so all of the above are scratch, not shipped.
