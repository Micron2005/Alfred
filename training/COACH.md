# Coaching Alfred (or any model) in the practice lab

The lab trains a model by letting it fail and learn. Alfred's own crew (writer, tester,
reviewer, fixer) does the work, all on his own model. A coach, whether Claude or a person,
steps in only from outside, between runs, when he is stuck on the same thing again and again.

## How to coach

1. See where he is: `python run_lab.py report`
2. Read his recent failures: `~/.alfred/cadlab/attempts.jsonl` (one JSON object per line:
   `task`, `stage`, `errors`, `notes` from his reviewer, and the `code`).
3. Find a failure that repeats across runs, the kind a single short note would have prevented.
4. Write one lesson for it:

   ```
   python run_lab.py lesson --track coding --title "Few words" --advice "One or two sentences he can act on." --tags "a,b" --example example.py
   ```

   It is saved with `source: coach`, kept apart from the lessons he writes himself (`own`).
   It counts as `proven` only after an attempt that was shown it passes.

## Rules

- **Never give away a challenge's answer.** A lesson teaches a technique ("weighted paths need
  Dijkstra, not BFS"), not the solution to a task. Examples stay short and general.
- **Never read out or copy the hidden tests** (`training/coding/*/hidden_test.py`) or the
  reference answers (`tests/cadlab_reference/`). A pass has to be his.
- Don't edit his `own` lessons. If one is wrong, write a coach lesson that corrects it.
- One lesson per repeated mistake. Fewer, sharper notes beat a long list: only four are shown
  per attempt.
- The same rules apply to any model taking the course, including the Micron OS workbench's.
  Each model's attempts are recorded under its own name.
