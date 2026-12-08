# AetherOrq

Persistent local task-flow engine. One Python file, standard library only.

AetherOrq reads a JSON flow (a DAG of tasks), validates it completely, runs each
task as an explicit `argv` list (never through a shell), and records every
attempt in SQLite. If a run is interrupted, re-running the same command resumes:
tasks that already succeeded with the same command are not executed again.

Version 1.0.0 (tag `v1.0.0`, declared in `pyproject.toml`, merged into `develop`)
is the closed product scope: the kernel plus operator visibility, bounded
parallelism and per-task execution context. No UI, no AI, no agent framework. No
GitHub Release has been published for this tag; publishing one is a pending
decision of the repository owner.

## Requirements

Python 3.10+ (stdlib only; developed and tested on 3.14). Supported and CI-tested
on Python 3.10–3.14. No runtime dependencies.

The engine is POSIX-only (Linux, macOS, BSD), not `OS Independent`: the
single-writer lock is `fcntl.flock` and Ctrl-C/timeout handling uses `os.killpg`
and `signal.pthread_sigmask`. Windows is not supported — `aether --help` works
there, `aether run` dies on the lock.

## Install

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install .
aether --help
aether --version
```

That installs the `aether` console script from the `aetherorq` distribution. In a
clean venv `pip install .` yields a working `aether` (`--version` prints
`aether 1.0.0`). `aether --version` reports the
installed distribution's version; from a checkout `python3 aether.py --version`
reads the number `pyproject.toml` declares instead. From a checkout you can also
run `python3 aether.py --help` with no install step.

## Flow format

```json
{
  "name": "demo",
  "tasks": [
    {"id": "compile", "argv": ["make", "build"], "timeout": 120, "retries": 1},
    {"id": "test", "argv": ["python3", "-m", "unittest", "discover"],
     "depends_on": ["compile"], "timeout": 60}
  ]
}
```

| field | required | meaning |
|---|---|---|
| `name` | yes | flow name, stored with every run |
| `tasks` | yes | non-empty list of task objects |
| `tasks[].id` | yes | unique non-empty string |
| `tasks[].argv` | yes | non-empty list of non-empty strings, executed without a shell |
| `tasks[].depends_on` | no | list of task ids that must succeed first (default `[]`) |
| `tasks[].timeout` | no | seconds per attempt, positive int (default `300`) |
| `tasks[].retries` | no | extra attempts after a failure, `0..10` (default `0`) |
| `tasks[].cwd` | no | working directory for the task (relative = next to the flow file; default: the engine's cwd) |
| `tasks[].env` | no | list of variable **names** to inherit from the caller's environment; everything else is absent in the child (default: inherit everything). An inline map is rejected |

`env` carries names only, never values: a flow file is committed and hashed into
the database, so inline values would be inline secrets. A task with
`"env": ["PATH", "HOME"]` sees only those two variables.

Unknown keys are rejected, so typos fail loudly instead of being ignored.
Validation covers: JSON syntax, types, duplicate ids, self-dependencies,
unknown dependencies and cycles — all before any command runs. On an invalid
flow nothing is executed and no database is written (exit code `2`).

## Usage

```bash
python3 aether.py validate examples/flow.json
python3 aether.py run examples/flow.json --db demo.db
python3 aether.py run examples/flow.json --db demo.db --jobs 4
python3 aether.py status --db demo.db
python3 aether.py logs --db demo.db --task write_artifact --lines 20
python3 aether.py runs --db demo.db
python3 aether.py status --db demo.db --json
```

`status` and `runs` accept `--json`. `logs` prints the tail of the newest stored
attempt (stdout and stderr, `--lines` default 40); `skipped`/`blocked` rows never
ran a process and are not counted as attempts. A stream over 64 KiB keeps its
real end and is labelled `capture truncated`. `runs` lists each run with its
status, task/failure counts and duration.

`run` exit codes: `0` every task succeeded (or was already done), `1` at least
one task failed/blocked, `2` invalid flow, unreadable file, a `--db` that is not
an AetherOrq database, a `--force-task` id absent from the flow, or another
`aether run` already writing that db, `130`
interrupted by Ctrl-C.

Each run prints one line per task:

```
running  write_artifact (attempt 1/2)
succeeded write_artifact (exit=0)
skipped  greet (already succeeded with the same command)
```

`--force-task ID` re-runs a task even if it already succeeded, and re-runs
everything downstream of it (repeatable). Use it after changing something the
task depends on outside the flow file.

`--jobs N` runs up to `N` *independent* ready tasks at the same time (default
`1`, strictly sequential). Dependencies still gate starts, a failing branch still
blocks only its descendants, and the resume contract is unchanged; the output
lines of concurrent tasks interleave. Ctrl-C kills every task in flight and
exits `130`.

Only one `run` writes a db at a time: `run` holds an exclusive lock on
`<db>.lock` for its whole duration, so a second `run` on the same db exits `2`
with a clear error and records nothing. The lock dies with the process, so a
crashed run leaves no stale lock, and `status`/`logs`/`runs` stay readable while
a run is in flight.

Failed tasks block their descendants (transitively) but do not block unrelated
branches: the engine keeps going and exits `1`. Blocked tasks get a row with
status `blocked` and are never silently dropped.

## State

One SQLite database per flow (`--db`). Schema: `runs` (one row per invocation)
and `task_runs` (one row per attempt, with status, exit code, attempts, stdout,
stderr, timestamps; output capped at 64 KiB per stream, keeping the first and
last halves). WAL mode.

Skip decisions use the last attempt for the same `task_id` **and** the same
command hash (SHA-256 of the canonical `argv`), ignoring rows that only record a
skip: an unchanged flow keeps skipping on the 3rd, 4th and every later run, not
just the second. Changing a task's command makes it run again; changing an
unrelated task does not. Changing an upstream command
does **not** invalidate downstream tasks automatically — pass `--force-task` for
that. Full contract, invariants and limits: [CONTRACT.md](CONTRACT.md).

Resetting everything is `rm flow.db` (or point `--db` elsewhere); nothing else
lives outside that file.

## Security boundary

AetherOrq runs **trusted local commands that you wrote or explicitly approved**.
`argv` is passed straight to the OS with no shell, so there is no quoting or
metacharacter surface, but there is also **no sandboxing**: tasks run with your
user's permissions. Do not feed it flows from untrusted sources, and do not put
secrets in flow files or in commands — they are stored in the SQLite database
(including stdout/stderr).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

76 end-to-end tests (18 for the engine, 15 for M1 visibility, 10 for `--jobs`, 6 for
the writer lock, 6 for per-task `cwd`/`env`, 19 for packaging, 2 for `status`). They drive the real CLI in subprocesses
and inspect the real database: cycle rejected before execution, unknown/duplicate
ids, shell string rejected, dependency order, failure propagation, bounded retries,
process-tree kill on timeout, resume without re-running completed tasks across
four consecutive runs, flow change semantics, forced re-run, SIGKILL recovery,
`status` output, `logs` tail of the last attempt, `runs` history, `--json`,
concurrent wall-clock, dependency gating and Ctrl-C under `--jobs`, and the
writer lock (second run refused, release after success/failure/SIGKILL,
`--version` read-only under the lock).

## Roadmap

Short, milestone-based, each with verifiable acceptance. Details in
[ROADMAP.md](ROADMAP.md). M0–M4 are delivered; v1.0.0 closes
the agreed scope (kernel, operator visibility, bounded parallelism, per-task
execution context, packaging). Nothing outside that scope is committed without an
explicit decision at this point.

## License

MIT — see [LICENSE](LICENSE).
