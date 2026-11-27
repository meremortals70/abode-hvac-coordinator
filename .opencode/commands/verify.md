---
description: Run this project's checks and report pass/fail
agent: build
---

Run the project checks from the repository root and report a compact pass/fail
table. Do not skip a check silently.

Decide the machine first — `environment.md` has the details:

- **Linux sandbox**: the Home Assistant venv is at `/tmp/ha` and the lint venv at
  `/tmp/rv`. Use the commands in the first block.
- **Windows**: use the `.venv` in the repository. Use the commands in the second
  block.

## Linux sandbox (verified 28 November 2026)

1. `/tmp/rv/bin/ruff check custom_components tests`
2. The same type check CI runs:
   ```sh
   rm -rf /tmp/mypywork && mkdir -p /tmp/mypywork
   cp -r custom_components mypy.ini /tmp/mypywork/
   touch /tmp/mypywork/custom_components/__init__.py
   (cd /tmp/mypywork && /tmp/ha/bin/mypy --strict --config-file mypy.ini custom_components)
   ```
3. `python3 -m unittest discover -s tests/pure -t .`
4. `python3 -m unittest discover -s tests/sim -t .`
5. `/tmp/ha/bin/python -m pytest tests/ha -q`

## Windows

1. `.\.venv\Scripts\ruff check custom_components tests`
2. `py -3 -m unittest discover -s tests/pure -t .`
3. `py -3 -m unittest discover -s tests/sim -t .`
4. `.\.venv\Scripts\python -m pytest tests/ha`
5. Types: `mypy --strict` is a CI job; if the `.venv` has it, run it the same way
   (copy `custom_components` with an `__init__.py` added, then
   `mypy --strict --config-file mypy.ini custom_components`).

## Notes

- If a tool is missing, say exactly which command failed and how to install it
  from `environment.md`; still run the rest.
- Report the first failing test and its traceback summary, not the whole log.
- Finish with one line: `READY` if everything passed, or `NOT READY: <reason>`.
