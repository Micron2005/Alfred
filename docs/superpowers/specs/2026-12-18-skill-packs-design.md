# Built-in skill packs and Alfred's own helpers

## Why

The owner wants Alfred to have what Claude gets from its plugins, built in so
nothing has to be installed: know-how packs (superpowers, security, code setup)
and his own agents that help him work with himself: plan, test, review, check
security and fix his own work. The goal is that Alfred gets a real job right on
his own, without the owner checking every step.

## Goals

- A folder of built-in packs. Each is a short "when to use" note plus steps,
  picked automatically for a job and given to the model doing it.
- His own helpers on real jobs, all on his own model: a planner, a writer, a
  tester who can't see the code, a reviewer, a fixer, and a security check.
  This reuses the practice lab's crew, including the rule that a fix which
  changes nothing means changing course.
- Packs keep lessons from his real jobs, so he gets better at each kind of job.
- A read-only security check of the PC he runs on.
- A code-setup job that starts a new project properly.
- Every job card says which packs and helpers took part.

## Non-goals

- No marketplace and nothing downloaded. Packs ship with Alfred; the owner can
  drop extra ones in `~/.alfred/skills/`.
- No automatic changes to PC security settings in this version.
- No change to approvals, permissions or what needs the owner's OK.

## Anti-goals (a failure even if it works)

- Packs so long they crowd out the job for an 8B model.
- A job reported "verified" because Alfred's own tests passed. His tests are
  his opinion; the card must still say "unverified" until a real suite passes.
- A security check that changes anything, or that prints a secret it found.
- Sound or voice from any of this.

## Constraints

- Local model (llama3.1 8B): at most two packs per job, about 1,500 characters
  of pack text in total.
- Stdlib only, nothing installed. Windows first (the desktop); other systems
  report "not checked on this system".
- Work stays inside the artifact folder unless the owner approves otherwise.
- The new-look panel is on another branch, so cards get their pack and helper
  line through the job summary text, not a panel edit.

## Approaches

1. **Packs as prompt text only.** Cheap, but nothing checks the work, which is
   the main thing the owner asked for.
2. **Packs plus his own helpers on real jobs, reusing the lab's crew** (chosen).
   The crew already has the writer, tester, reviewer, fixer and stuck rule, and
   it is tested.
3. **A separate agent per pack, each with its own loop.** More moving parts,
   more model calls, and duplicates the crew.

The owner approved approach 2 and asked for both kinds of security: his code
and the PC.

## Design

**Packs** (`alfred/skills/builtin/<name>/pack.md`): a header with `name`,
`title`, `when` (one line), `capabilities` (the job kinds it applies to), then
short steps. A loader reads the built-in folder and `~/.alfred/skills/`. A
picker scores packs by capability match and word overlap with the job prompt
and returns the best one or two, trimmed to the size budget.

Built-in packs: `superpowers` (plan first, test first, prove it before saying
done), `debugging` (find the line that is wrong before changing anything),
`security` (what unsafe code looks like), `code-setup` (how a project is laid
out), `onshape` (FeatureScript rules from the lab).

**Helpers on `code.write`** (Python): a planner helper writes a short contract
(functions, what they take and return, the awkward cases). The writer and the
tester both get the contract; the tester still never sees the code. The lab's
crew then runs it with a job track whose run step is his own tests plus a
mechanical security scan. A blocking security finding fails the attempt so the
fixer must remove it. The budget is 3 attempts. Other languages get the pack
text only.

**Security scan of code** (mechanical, no model): blocks hard-coded secrets,
`shell=True`, `verify=False`, `rm -rf /`; warns on `eval`, `exec`,
`os.system`, `pickle.loads`, `yaml.load` without a safe loader.

**`security.check`** (new, read-only): firewall profiles, Defender real-time
protection and signature age, ports listening to the whole network (with the
program's name), days since the last Windows update, UAC, and a secret scan of
a folder (default: Alfred's own folder). Each result is pass, warning, problem
or not checked, with a plain fix. Secret values are masked.

**`code.setup`** (new): makes a project under the artifact folder: README,
`.gitignore`, `pyproject.toml`, a package, a smoke test, and `git init` when git
is available. A virtual environment only when asked.

**Job cards:** the summary starts with the packs and helpers used, then the
result, for example "Packs: superpowers, security. Helpers: planner, tester,
reviewer, fixer, security. Passed his own 6 tests on attempt 2; security clean.
Unverified by an independent test suite."

**Lessons:** real-job attempts and lessons go to `~/.alfred/skills/notebook`,
apart from the practice lab's.

## Left to the builder

Exact pack wording, scoring weights, PowerShell commands per check, and how
`verify()` words the result (it must keep "unverified").
