# Rename Alfred to Flint (short design and plan)

## Intent
The owner doesn't want the name "Alfred" out in public. The assistant becomes **Flint: Fast Local Intelligence, No Tethers**. The rename covers everything the owner chose ("Rename everything"): what people see, the code, the tests, and his saved data.

## Approaches
- **Only what people see:** quick, but "Alfred" stays in the code and the repo. Rejected by the owner.
- **Everything, with a safe carry-over of saved data:** chosen.

## Rules
- Nothing he has saved may be lost.
  - The data folder `~/.alfred` moves to `~/.flint` the first time Flint starts. If the move fails, for example because a file is still open, he stops with a clear message and doesn't start empty.
  - Past chats stored with the label "Alfred" are relabelled "Flint".
- Old settings keep working: any `ALFRED_*` setting is read as `FLINT_*` when the new one isn't set.
- Pi: the worker service becomes `flint-worker@`. `install.sh` switches off the old `alfred-worker@` so two workers don't run.
- Left as they are, and listed for the owner:
  - The network names of the real machines (`alfredpi.local`, `alfreddesktop.local`). They're the machines' own names, and renaming them is the owner's call.
  - The GitHub address, until the owner renames the repo. GitHub then redirects the old address.
  - Old commits. Rewriting history is destructive.
  - The project folder on the PC, which only he sees.
- His personality is unchanged. Mentions of the film butler are replaced with a description of the same manner, so no character names remain.
- Untouched: `faceshell/`, `kdp/`, `reports/`, `research_notes/`, `.handoff/`, and the owner's `CLAUDE.md` and `AGENTS.md`.
- Every device has to run the same version, because the names they use to talk to each other change (`alfred.task` becomes `flint.task`).

## Steps
1. Make a new branch `claude/flint` from the current work.
2. Use `git mv` for the code folder, `alfred/core/alfred.py`, `alfred_launch.py` and `alfred-worker.service`.
3. Use a script to replace Alfred/alfred/ALFRED with Flint/flint/FLINT in tracked text files and the sphere files, skipping the protected names above.
4. Add the carry-over: move the data folder and copy old settings (`flint/__init__.py`), and relabel chats (state setup).
5. Rewrite the personality lines by hand. Add tests for the carry-over.
6. Run the full suite. Check it matches the 13 old failures, and that no "alfred" is left apart from the protected names. Check his page with sample data.
