# Built-in skill packs and Alfred's own helpers: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Built-in know-how packs plus Alfred's own helpers (planner, writer, tester, reviewer, fixer, security) on real jobs, a read-only PC security check, and a code-setup job.

**Architecture:** `alfred/skills/` holds the pack loader and picker, the code security scan, the job track and the helper pipeline; it reuses `alfred.cadlab.crew.Crew` and `alfred.cadlab.coding.run_tests`. Two new handler modules add `security.check` and `code.setup`; `code.write` runs through the helpers for Python.

**Tech Stack:** Python 3 stdlib, unittest, PowerShell (read-only) on Windows.

**Spec:** `docs/superpowers/specs/2026-12-18-skill-packs-design.md`

## Global Constraints

- At most 2 packs per job, 1,500 characters of pack text in total.
- Stdlib only, nothing installed; non-Windows checks report "not checked on this system".
- Writes stay inside `[core] artifact_dir`.
- A result from his own tests must still read "unverified" in `verify()`.
- Secrets are never printed: show at most the first 4 characters then `…`.
- No sound, no panel edit, no commits unless the owner asks.

## Review Focus

- A job prompt that matches no pack: the job runs with no pack text and the card says "Packs: none".
- A pack file with a broken header: skipped with a log line, other packs still load.
- The model returns no usable code three times: `code.write` still saves its last text and fails honestly.
- `security.check` on a machine without PowerShell or without Defender: those checks say "not checked", the rest still run.
- A secret-looking string in a test fixture or in the scanner's own patterns: the folder scan skips `tests/` folders and `.git`, and masks every value.

---

### Task 1: Packs, loader and picker

**Files:** Create `alfred/skills/__init__.py`, `alfred/skills/packs.py`, `alfred/skills/builtin/{superpowers,debugging,security,code-setup,onshape}/pack.md`. Test `tests/test_skills.py`.

**Produces:** `Pack(name, title, when, capabilities: list[str], steps: str, folder: Path)`; `load_packs(extra: Path | None = None) -> list[Pack]`; `pick(packs, capability: str, prompt: str, limit=2, budget=1500) -> list[Pack]`; `guidance(picked) -> str`.

Header format: first lines `key: value` until a blank line (`name`, `title`, `when`, `capabilities` comma-separated, `*` and prefixes like `code.` allowed), then the steps.

- [ ] Tests: `test_builtin_packs_load` (5 packs, each has when and steps, each under 900 chars); `test_pick_by_capability_and_words` (`code.write` + "build a parser with tests" picks superpowers first; `security.check` picks security; `cad.generate` picks onshape); `test_pick_respects_budget_and_limit`; `test_no_match_gives_nothing` (capability `hw.mqtt`, prompt "turn on the lamp" → []); `test_broken_pack_is_skipped`; `test_user_folder_adds_packs`.
- [ ] Implement; score = 5 for exact capability, 3 for prefix, 1 for `*`, plus word overlap with `when` and `title`; a pack with capability score 0 is never picked.
- [ ] Run `python -m unittest tests.test_skills` → OK.

### Task 2: Mechanical security scan of code

**Files:** Create `alfred/skills/codescan.py`. Test in `tests/test_skills.py`.

**Produces:** `Finding(level: "block"|"warn", rule: str, line: int, text: str)`; `scan_code(code: str) -> list[Finding]`; `mask(secret: str) -> str`.

Block: hard-coded secrets (`AKIA[0-9A-Z]{16}`, `sk-[A-Za-z0-9]{20,}`, `ghp_[A-Za-z0-9]{30,}`, `xox[bp]-…`, `-----BEGIN … PRIVATE KEY-----`, `password|secret|api_key|token = "<8+ chars>"`), `shell=True`, `verify=False`, `rm -rf /`. Warn: `eval(`, `exec(`, `os.system(`, `pickle.loads(`, `yaml.load(` without `SafeLoader`. Lines that are comments are ignored.

- [ ] Tests: `test_clean_code_has_no_findings`; `test_blocks_secret_and_masks_it` (finding text contains no full key); `test_blocks_shell_true`; `test_warns_on_eval`; `test_comment_is_ignored`; `test_yaml_safe_loader_is_fine`.
- [ ] Implement, run, OK.

### Task 3: Helpers on real jobs

**Files:** Create `alfred/skills/helpers.py`. Modify `alfred/worker/handlers/code.py` (`code.write`), `alfred/core/planner.py` (`verify` for `code.write`). Test in `tests/test_skills.py`.

**Consumes:** `Crew`, `Task as LabTask`, `Outcome` from `alfred.cadlab.crew`; `run_tests` from `alfred.cadlab.coding`; `Notebook`; Task 1 and 2.

**Produces:** `class JobTrack` (Track protocol, `name = "job-code"`); `async def run_helpers(prompt: str, ask, model: str, workdir: Path, notebook: Notebook, guidance: str, budget=3, log=...) -> JobReport` with `JobReport(code, passed_own: bool, own_tests: int, attempts: int, security: list[Finding], helpers: list[str], contract: str, errors: list[str])`.

Flow: planner helper (role "planner") writes the contract; `LabTask(id, title, brief=prompt + contract)`; `Crew(JobTrack, notebook, ask, model, budget)` solves it. `JobTrack.run`: write solution, run the tester's own tests if any (else an import check), then `scan_code`; blocking findings fail with stage "security".

`code.write`: when language is Python, run the helpers and save the final code; summary `Packs: … Helpers: … Passed his own N tests on attempt K; security clean|N warning(s)|blocked: …`; data adds `packs`, `helpers`, `own_tests`, `passed_own`, `security`. Other languages: one call with the pack guidance added. `verify("code.write")`: "code produced; passed his own N tests, unverified by an independent suite" when `passed_own`, else "code produced, not yet tested".

- [ ] Tests (fake ask, real subprocess): `test_helpers_pass_with_own_tests`; `test_security_block_fails_then_fixer_removes_it`; `test_contract_reaches_writer_and_tester_but_tester_never_sees_code`; `test_verify_keeps_unverified`; `test_no_usable_code_fails_honestly`.
- [ ] Implement, run, OK.

### Task 4: `security.check`

**Files:** Create `alfred/worker/handlers/security.py`; modify `alfred/worker/handlers/__init__.py`, `alfred/capabilities.py`, `alfred/core/planner.py` (`verify`, `INPUT_HINTS`). Test `tests/test_skills.py`.

**Produces:** `Check(name, status: "ok"|"warn"|"problem"|"unchecked", detail, fix)`; pure parsers `firewall(json)`, `defender(json)`, `listening(json)`, `updates(days)`, `uac(value)`; `scan_folder(path, limit=2000) -> list[Check]`; handler `security.check` with inputs `{"folder": str}` optional.

PowerShell is run read-only with `-NoProfile -NonInteractive -Command … | ConvertTo-Json`; any failure → "unchecked". Ports: listening on `0.0.0.0` or `::` is a warning naming the program. Updates older than 45 days → problem, 20–45 → warn. Defender signature age over 7 days → warn.

- [ ] Tests on the pure parsers with sample JSON; `test_folder_scan_masks_and_skips_tests`; `test_handler_off_windows_says_unchecked` (patch platform); `test_verify_security_check`.
- [ ] Implement, run, OK. Run the real check once on this PC (read-only) and read the result.

### Task 5: `code.setup`

**Files:** Create `alfred/worker/handlers/codesetup.py`; register as in Task 4. Test `tests/test_skills.py`.

**Produces:** handler `code.setup` with inputs `{"name": str, "venv": bool}`; `make_project(root: Path, name: str) -> list[Path]`.

Creates `<artifact_dir>/projects/<slug>/`: `README.md`, `.gitignore`, `pyproject.toml`, `<pkg>/__init__.py`, `tests/test_smoke.py`; `git init` if git is on PATH; `python -m venv .venv` only when `venv` is true. Refuses an existing non-empty folder.

- [ ] Tests: `test_makes_a_project_whose_smoke_test_passes`; `test_refuses_existing_folder`; `test_slug_cannot_escape_the_folder` (name `../../x`).
- [ ] Implement, run, OK.

### Task 6: Whole suite

- [ ] `python -m unittest discover -s tests` → same 13 old failures as main and nothing new.
- [ ] `python check_pc.py --quick --no-sound` → passes.
