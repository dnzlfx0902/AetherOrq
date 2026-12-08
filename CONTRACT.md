# Resumption contract and invariants

Normative document for the M0 engine. If code and this document disagree, the
document is the specification and the code is the bug.

## 1. What is guaranteed, and what is not

**Guaranteed:** a task that has a recorded attempt with status `succeeded` for the
same `task_id` and the same command will not be executed again, unless you
explicitly pass `--force-task` for it (or for an upstream task, which forces it
too). This holds across process crashes, reboots and interruptions.

**NOT guaranteed:** *exactly-once* execution of processes. If the engine process
or a task process is killed mid-flight, the task is re-executed on the next run
because completion is unknown. Its external effects (files written, requests
sent, rows inserted elsewhere) may therefore happen more than once. There is no
transactional coupling to external systems, no idempotency keys and no
compensation/rollback of side effects. Tasks with non-idempotent effects must be
written to tolerate a repeated attempt.

**Explicitly out of scope:** atomicity across tasks, distributed execution,
sandboxing, concurrency (M0 is strictly sequential), and any claim of security
isolation.

## 2. Terms

- **flow** — the JSON file. Identity is its content, hashed as SHA-256 of
  canonical JSON (`runs.flow_hash`).
- **task identity for resume** — the pair (`task_id`, `command_hash`), where
  `command_hash = SHA-256(canonical JSON of argv)`. `timeout` and `retries` are
  *not* part of the identity: changing them does not re-run a completed task.
- **attempt** — one execution of one task. One `task_runs` row. A row is created
  with status `running` *before* the process starts and updated after it ends,
  so a killed process is always visible in the database.
- **run** — one invocation of `aether run`. One `runs` row.

Attempt statuses: `running`, `succeeded`, `failed`, `timed_out`, `interrupted`,
`blocked`, `skipped`. `skipped` marks "not executed in this run because it had
already succeeded with this exact command" and is *not* a new success; the
success it refers to is the earlier `succeeded` row.

One status belongs to the **run**, not to an attempt: `crashed` means the engine
died while that run was in flight and the next invocation's recovery closed it
(§6). An attempt never carries it — its rows become `interrupted` instead — and
`runs` reports it verbatim, so the difference between "the engine crashed" and
"a task failed" stays visible (§10).

## 3. Pre-execution validation (hard gate)

Before any process starts and before the database is created, the flow must pass:

1. JSON parses and the root is an object with only `name`, `description`, `tasks`.
2. `name` is a non-empty string; `tasks` is a non-empty list.
3. Every task object uses only known keys, has a unique non-empty string `id`,
   a non-empty `argv` list of non-empty strings, `depends_on` as a list of
   strings, `timeout` a positive int, `retries` an int in `0..10`, `cwd` a
   non-empty string when present, and `env` a list of variable names (an inline
   map is rejected: §12).
4. No self-dependency; every dependency names an existing task.
5. The dependency graph is acyclic (Kahn's algorithm).

Any violation: exit `2`, all problems reported, zero commands executed, zero
state written.

## 4. Execution semantics

- Order is a deterministic topological order; ready tasks are taken in
  lexicographic id order. Same flow ⇒ same order.
- `argv` is passed directly to the OS. **No shell**, no interpolation,
  no `eval`. A string `argv` is rejected at validation.
- Each attempt runs in its own process group; on timeout the whole group is
  killed with `SIGKILL`, status `timed_out`. Timeout is per attempt, not per task.
- Retries are bounded: at most `1 + retries` attempts per task per run, then the
  task is `failed`. `attempts` in the row counts the attempts made in this run.
- A task whose dependency did not end `succeeded`/`skipped` is `blocked` and not
  executed. Blocking is transitive. Independent branches still run.
- Exit code: `0` if every task ended `succeeded` or `skipped`; `1` otherwise;
  `2` invalid flow; `130` on Ctrl-C (current attempt marked `interrupted`, the
  run row marked `interrupted`).

## 5. Resume decision table

For each task in topological order, with `prior` = status of the most recent
attempt having the same `task_id` and `command_hash` **whose status is not
`skipped`**:

| prior | condition | action |
|---|---|---|
| `succeeded` | task not forced | insert `skipped` row, do not execute |
| `succeeded` | task forced (directly or as a dependent of a forced task) | execute |
| `failed` / `timed_out` / `interrupted` | — | execute |
| `blocked` | deps now `succeeded`/`skipped` | execute |
| none (new task) | — | execute |

The "most recent attempt" rule means: if a later attempt failed, an earlier
success does not resurrect the task — the newest evidence wins.

`skipped` rows are **not** evidence and are excluded from the lookup: a skipped
row only restates that this run reused an earlier success, and every skipped row
has a `succeeded` row with the same identity behind it. Counting it as the newest
status would hide that success and re-execute the task on every other run, so
repeated runs of an unchanged flow keep skipping indefinitely.

## 6. Interruption and recovery

- Engine killed (`SIGKILL`, power loss): the in-flight row stays `running` and
  the run row stays `running`. On the next invocation, before planning, the
  engine rewrites those rows to `interrupted` (run rows to `crashed`) with the
  error text `process died before the task finished; external effects may have
  happened`, prints `recovered N interrupted attempt(s)`, and then re-executes
  those tasks because their completion is unknown.
- Ctrl-C (`SIGINT`): the child process group is killed, the current attempt is
  marked `interrupted`, the run `interrupted`, exit `130`.
- Timeout: `timed_out`; it is a failure for dependency purposes and is retried
  within the run if `retries` allows.
- No task is ever reported `succeeded` without a zero exit code from its
  process. Recovery never converts an unknown outcome into success.

## 7. Flow change contract

| change | effect on next `run` |
|---|---|
| task added | executed; dependencies validated |
| task removed | its history stays in the DB; ignored by planning; any task still depending on it makes the flow invalid |
| `argv` of task T changed | T re-runs (new `command_hash`); downstream unchanged tasks are **skipped** |
| `timeout` / `retries` of T changed | T is skipped if it already succeeded — use `--force-task T` |
| `cwd` / `env` of T changed | T is skipped if it already succeeded (identity is still `task_id` + `argv`) — use `--force-task T`; kept out of `command_hash` so existing databases resume across the upgrade |
| dependency edges changed | graph re-validated; task identities are unchanged, so completed tasks stay skipped unless forced |
| `name` / `description` changed | new `flow_hash` recorded; task decisions unchanged |

Downstream freshness is **manual by design**: after changing an upstream command
run `--force-task <upstream>`, which also forces all transitive dependents. The
engine deliberately does not guess whether a downstream result is still valid.

## 8. Invariants for operators / sysadmin

1. One database per flow. Two different flows sharing a `--db` file would mix
   history; recovery and `status` are db-wide, so it is not supported. This is
   enforced, not advised: before any process starts, `run` refuses a `--db` that
   is not an AetherOrq database — a non-sqlite file, a sqlite file holding other
   tools' tables, or one whose `runs`/`task_runs` lack our columns (table names
   alone do not make it ours; §10's read-only gate applies the same test).
   Exit `2`, zero commands executed, and the file is left byte-for-byte
   unchanged: no schema and no `<db>.lock` is added. A missing, zero-byte or
   empty-sqlite file is a fresh database and runs normally. Order is validation
   (§3) first, then this gate, then the writer lock (§8.2), so a refused flow or
   a refused `--db` never takes the lock.
2. Single writer, enforced. `aether run` takes an exclusive `flock` on
   `<db>.lock` before it opens the db. A second `aether run` on the same db exits
   `2` with a clear error and touches no state (§11). The kernel drops the lock
   when the holder exits or dies, so there is no stale lock to clean up, and the
   read-only commands (`status`, `logs`, `runs`) never take it.
3. All state lives in the `--db` file (plus its `-wal`/`-shm` siblings and the
   `<db>.lock` marker). No daemons, no sockets, no network calls, no cron
   entries, no changes to environment or user config.
4. `succeeded` is terminal for a given (`task_id`, `command_hash`) until an
   explicit `--force-task`. Nothing in the engine flips it back.
5. Every executed process leaves a row with `started_at`, `finished_at`, exit
   code and capped output. Deleting the db deletes the audit trail.
6. stdout/stderr (up to 64 KiB each, keeping the first and last halves around a
   `[truncated N chars]` marker) and `argv` are stored in the database:
   treat the db as sensitive and never place secrets in commands or flow files.
7. Removing state = delete the db file. Code rollback = `git revert`; never
   delete the repository or rewrite published history.

## 9. Non-goals in M0

Parallel execution, sandboxing, secret management, remote execution, UI/TUI,
AI/LLM integration, plugin system, scheduling, retries with backoff, per-task
environment or working-directory configuration, `inspect` subcommands.

## 10. Read-only inspection (M1)

`logs`, `runs` and `status` only read the database. They add no execution
semantics and cannot change a task's status. A `--db` that is not an AetherOrq
database (another tool's sqlite file, a typo) exits `2` before any schema is
created: the file is left byte-for-byte unchanged, and is never reported as an
empty flow.

- `logs --db DB --task ID [--lines N]` reports the newest attempt that actually
  started a process (`skipped`/`blocked` rows never did) with its status, exit
  code, timing and the tail of stdout/stderr. Exit `2` if the task has no such
  attempt. A capped stream keeps its real end (§8.6) and is labelled
  `capture truncated`, so a partial tail is never mistaken for the full output.
- `runs --db DB` lists every run with status, task/success/failure counts and
  duration; a run still in flight has no duration. A run whose engine was killed
  is shown as `crashed` once the next invocation recovered it (§2, §6), so the
  run-level cause is never mistaken for a task failure.
- `status` and `runs` accept `--json`; the JSON is a single object
  (`{"tasks": [...], "runs": n}` and `{"runs": [...]}`) and parses with
  `json.loads`.
- `status` applies §5's rule to the read path: the reported row is the newest
  attempt whose status is not `skipped`, so a repeated run shows the `succeeded`
  attempt, its exit code and timestamps instead of the bookkeeping row.
  `blocked` is a real state and is reported as such.

## 11. Bounded parallelism (M2, step 1)

`run --jobs N` (default `1`) executes up to `N` *ready* tasks at the same time.
Only scheduling changes; every rule above still holds:

- A task starts only when every dependency ended `succeeded`/`skipped` in this
  run, so a dependency never starts before its parent succeeds. Ready tasks are
  taken in lexicographic id order, so the same flow schedules the same way.
- Blocking is transitive and unchanged: a failing branch blocks only its
  descendants; independent branches keep running.
- Resume (§5), retries (§4) and recovery (§6) are per task and unaffected: each
  attempt still gets a row before its process starts. `skipped` rows are still
  bookkeeping, not evidence.
- One SQLite connection per worker thread; WAL plus a 30 s busy timeout
  serialises the short writes. All state stays in the same single db file.
- Ctrl-C kills every task in flight (each has its own process group), marks those
  attempts `interrupted`, the run `interrupted`, and exits `130`. It ends the run,
  not the attempt: an interrupted attempt is **not** retried even when its task
  declares `retries`, so signalling a run never restarts work after the kill.
- Output lines of concurrent tasks interleave; `logs`, `runs` and `status` read
  the same rows as before.
- `--jobs` below `1` is a usage error: exit `2`, nothing executed, no db created.
- A `--force-task` id that names no task in the flow is a usage error too: exit
  `2`, the unknown ids printed to stderr, nothing executed, no db and no
  `<db>.lock` created.
- Single writer (§8.2): `run` holds an exclusive `flock` on `<db>.lock` for the
  whole run. A second `run` on the same db exits `2` with
  "another `aether run` is already writing …" and records nothing — no run row,
  no recovery. The lock is taken before the db is opened and dropped by the
  kernel on exit, failure or crash, so a SIGKILL leaves no stale lock.
  `validate`, `status`, `logs` and `runs` do not take the lock.
- Step 1 and step 2 are both delivered; M2 is closed.

## 12. Per-task execution context (M3)

A task may pin its working directory and the environment it inherits, so a flow
no longer depends on the shell that launched it. No other rule changes.

- `cwd` (optional, non-empty string): the directory the process starts in. A
  relative value resolves against the **flow file's directory**, not the
  engine's cwd. One absolute path is resolved once at load time, so `--db`,
  resume and `logs` are unaffected.
- A `cwd` that does not exist at execution time is a failed attempt: status
  `failed`, exit code `NULL`, error `cannot start: …`. The engine does not crash
  and does not leave a `running` row behind.
- `env` (optional, list of variable names): a **strict allowlist**. The child
  gets exactly the named variables that exist in the engine's environment;
  every other variable is absent. A named but unset variable is simply absent —
  it is never an error and never a literal placeholder.
- Values never come from the flow file: `"env": {"TOKEN": "…"}` (an inline map)
  is rejected at validation, with exit `2`, zero commands executed and no db
  written. A non-list `env`, a non-string entry or a name containing `=` is
  rejected the same way.
- Omitting `env` keeps M0 behaviour: the child inherits the engine's whole
  environment. Omitting `cwd` keeps M0 behaviour: the engine's cwd.
- `cwd` and `env` are **not** part of `command_hash` (§2), exactly like
  `timeout`/`retries`: changing them does not re-run a task that already
  succeeded — use `--force-task T` (which also forces its dependents).
- Paths and environment names are stored only in the flow file; the database
  records argv, output and status as before, so §8.6 still applies.

## 13. Distribution and version (M4)

One module (`aether.py`) and its metadata, standard library only, no runtime
dependencies. Python 3.10+ is the supported floor; CI runs the suite on every
minor from that floor upwards.

- `pip install .` installs the distribution `aetherorq` into the target
  environment and places an `aether` console script on its `PATH`. Installation
  writes nothing else: no database, no `<db>.lock`, no user config. The built
  artifacts carry the distribution metadata this document relies on: name,
  version, license expression, the supported Python floor, the project URLs and
  the `LICENSE` file itself.
- `aether --version` prints `aether <version>` and exits `0`. The number comes
  from the installed distribution metadata; from an uninstalled checkout the
  fallback reads `[project] version` in `pyproject.toml`, so the CLI cannot
  report a stale version. It opens no database and takes no other option.
- `--version` is read-only like `status`, `logs` and `runs` (§8.2, §10): it never
  takes the writer lock and works while a `run` holds it.
- The installed console script is the same entry point as `python3 aether.py`:
  every exit code in this document (`1` failed run, `2` invalid flow or usage,
  `130` interrupt) surfaces unchanged through `aether`, so a refused flow cannot
  be mistaken for a success by a caller. A flow rejected at validation (§3)
  still runs nothing and creates no database through the installed command.
