# Project Instructions

- `과제계획서.md` is the initial statement of project intent and goals.
  Treat it as a draft, not as a final specification or TODO list.

- For non-trivial development work, use `/deep-interview-and-go`.

- During deep interview, read `과제계획서.md` first, inspect the repository,
  and clarify ambiguities before planning or implementation.

- Do not treat items in `과제계획서.md` as completed, approved, or implementation-ready
  unless they have been clarified through the workflow.

- Keep implementation aligned with the agreed scope.

- Jira is no longer used in this project. Do not require a Jira connection or
  create/update Jira issues as part of the workflow. This overrides Jira stages
  in `/deep-interview-and-go`, bundled skills, and historical plans. Historical
  Jira IDs are references only, not active work tracking or prerequisites.

- Record agreed scope, acceptance criteria, implementation progress, and
  verification evidence in local repository documents.

- Agent structure (owner rules, 2026-12-11: "앞으로 codex는 liveprobe 구동에만
  쓰고 검토는 claude로 하라. sol이 하던 것은 sonnet 5.5 xHigh로 처리하라";
  2026-12-12: "운영은 Claude가"; replaces the 2026-12-08 structure). There are exactly three levels:
  - Orchestrator: Claude. It plans, designs, writes briefs, dispatches
    agents, decides on reviews and merges, and reports to the owner. Code
    changes are made by Claude directly (owner exception 2026-12-11 "이번 수정
    작업은 너가 직접 빠르게 고치고"), not by Codex.
  - Work agents: Claude subagents (Agent tool, `model: opus`, i.e. Opus 5.5,
    `effort: high`) operate LiveProbe: deploys, gates, smokes, diagnosis
    readbacks, cleanup and their records (owner 2026-12-12, "운영은 Claude가",
    to keep the Codex weekly limit for LiveProbe's own runtime). Codex CLI is
    used only by LiveProbe itself at runtime. The Codex launcher
    (`scripts/agents/codex-agent.sh`) is no longer used for ops or implementation.
    At most two heavy work agents at a time; each brief is self-contained.
  - Verification agent: one Claude subagent (Agent tool, `model: sonnet`,
    i.e. Sonnet 5.5, `effort: xhigh`), read-only, that inspects the work. Only
    one runs at a time. It replaces the Codex sol evaluator; do not use
    `scripts/agents/review.sh` any more. It inherits the evaluator's F9 access
    (it may read sealed material by exact path but never copies it into a
    report).
  - NO agent spawns subagents. Work agents and the reviewer must never call
    `collaboration.spawn_agent`, the Agent tool or any other subagent
    mechanism. When work can run in parallel, Claude dispatches several work
    agents itself, each with a disjoint set of files.
  - Do not use any other model or effort.
  - Scope (owner clarification, 2026-12-08): the model rule covers only the
    agents Claude dispatches to improve, operate and test LiveProbe. It does
    NOT apply to the models LiveProbe itself uses at runtime. LiveProbe
    chooses models freely through its decided workflow (router, team roles,
    evaluation arm, provider `codex_cli`). Never change LiveProbe's model
    configuration, settings or frozen evaluation inputs because of this rule.
  - Each agent's brief is self-contained. It states the task, the files, the
    acceptance checks, and every rule that applies: answer-key isolation, no
    live cluster writes unless the role allows them, no commits from
    implementers, and the API-key ban.
  - An agent's claim is not accepted until Claude has checked it, or the
    reviewer has checked it where a review is required.
  - Refusals (owner rules, 2026-12-08: "그럼 문제되는 부분만 예외적으로 너가
    직접 처리하라"; "토큰 사용량을 아끼기 위해 subagent를 3턴 정도 설득하라").
    - When a work agent refuses a step, Claude continues the SAME session
      through the launcher's resume path. It explains why the step is
      legitimate, quoting the owner's instruction and the facts, for up to
      about 3 turns.
    - Claude does not open fresh sessions to retry. A fresh session re-reads
      the whole context and wastes tokens.
    - If the agent still refuses, Claude executes ONLY the refused step
      directly, for example launching an evaluation series command detached.
      Everything else stays with the agents.
    - Claude records each such step in the plan doc.

- Persistent Codex sessions per work bundle (owner rule, 2026-12-08).
  - Claude may keep one Codex session open for one bundle of related work and
    continue it turn by turn. Examples: one implementer session for a closing
    round and all of its fix rounds; one ops session for one deploy or one
    phase. (Since 2026-12-11 only ops sessions are Codex sessions.)
  - Claude closes the session when the bundle ends and never resumes a
    closed session.
  - Continue a session only through the launcher's resume path, never by
    calling `codex exec resume` directly.
    - A resumed turn keeps the conversation, but the CLI resets the sandbox to
      its default unless the launcher re-applies it. Verified 2026-12-08 with
      codex-cli 0.172: a plain resume came back read-only.
    - The launcher must re-apply the opening turn's model, effort, sandbox
      mode, writable roots, network setting and working directory on every
      resume. It must refuse a resume that differs from the opening turn.
  - Never resume the same session from two processes at the same time.
  - Every turn's brief still states the rules that apply to it. A resumed
    agent's reasoning model and rules are the same as in its opening turn.

- Sealed evaluation answer material (F9). Only the case author and the evaluator may read it.
  - Never open, print, diff or search `evaluation/compound/answer_keys*.json` or
    `evaluation/compound/reference_hooks_ab.py`.
  - Search `evaluation/compound/` only by passing the directory to plain `rg`
    (`rg <pattern> evaluation/compound`), so `.rgignore`/`.ignore` apply.
  - Never pass globs or explicit file lists that could expand to those files.
    Explicit file arguments bypass the ignore files: a 2026-12-08 near-miss
    passed the sealed hook to `rg` through a glob.
  - Never use `rg -uu`, `--no-ignore` or `grep -r` there.

- Host memory: avoid OOM (owner rule, 2026-12-03). The host has 16 GiB of
  RAM and runs the Rancher Desktop VM.
  - Run `scripts/agents/mem-check.sh` (or `memory_pressure -Q` and
    `sysctl vm.swapusage`) before each of these:
    - Claude dispatching another work agent;
    - starting heavy work, such as full test suites, Maven, Gradle or
      Docker builds, browsers, PostgreSQL containers, or large data
      processing;
    - every live run.
  - When the check reports `warn` or `critical`, do not start new heavy work
    or new agents. That means system-wide free memory below 25%, free swap
    below 1 GiB, or system disk below 15 GiB, since swap files grow on that
    disk. First finish or stop your own heavy processes, then run the work one
    step at a time. Exception: a `warn` caused only by low free swap while
    free memory is at least 35% is advisory, because macOS keeps swap
    allocated after pressure ends. In that case heavy work may continue
    with only one heavy step at a time across all running agents.
  - Claude runs at most two heavy work agents at a time. Read-only and light
    agents do not count toward this limit.
  - Prefer targeted tests over full suites while iterating. Run a full suite
    once, at the end.
  - Clean up every process and container you started: pytest workers, JVMs,
    browsers, and temporary databases. Do not touch processes you did not
    start.

<!-- omh:agent-instructions:begin -->
- 인터뷰에서 합의한 범위·완료 기준과 구현 진척·검증 근거는 저장소의 로컬 작업 문서로 관리한다.
<!-- omh:agent-instructions:end -->
