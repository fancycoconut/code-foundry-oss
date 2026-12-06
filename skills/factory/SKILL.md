---
name: factory
description: code-foundry software factory. Picks up a labelled ticket or issue (Jira at work, GitHub issues for personal projects) and runs it through plan → build → verify (real CI) → ship as staged, resumable runs with deterministic risk gates, ending in a PR (auto-merged only for very-low-risk personal work), or, for an item that needs no code, in a result comment you approve. Use when asked to run the factory, pick up the next factory ticket, resume or check a factory run, show the factory dashboard, or tune a repo's config and role prompts from past runs.
---

# Factory

Read `../factory-shared/conventions.md` first. It covers the tools, the stage protocol, gates, dry runs and untrusted input, and it applies to everything below.

## Commands
Parse the arguments. Each command also accepts `--repo <path>` (default: the current repo) and `--dry-run`.

When a row names a `commands/<name>.md` file, reading it (resolved from this skill's directory) is mandatory before running the command, even if it seems familiar from earlier in the session: summarisation may have dropped it.

| Command | Does |
|---|---|
| `next` | Lists open items with the configured label from the repo's source. Shows them and asks which one to take, unless there's only one. Then runs `run` on it |
| `run <item>` | Starts a new run for `<item>` (e.g. `PROJ-123`, `#12`) and drives it through the stages |
| `resume <run-id> [--approve] [--rerun-ci \| --skip-ci]` | Continues a paused, failed, limited or interrupted run, with your approval or a CI option where needed. Read `commands/resume.md` before running it. If the run has `closeout.followup_pending`, also read `commands/closeout-followup.md`. |
| `status [run-id]` | With no id: a table from `factory-state list` (its `followup_pending` flag marks runs with the marker). With an id: stage, status, risk, gates, CI loops, unverified items and PR, from `factory-state get <run-id> stage status risk gates ci.loops unverified pr closeout.followup_pending`. With or without an id, if a run has `closeout.followup_pending`, read `commands/closeout-followup.md` and file the follow-up before the rest. |
| `dashboard [--serve] [--all]` | `factory-dashboard`, then `open <path>`. The Runs table shows runs that need you plus the 100 most recent; `--all` lists every run (live page: `/runs?all=1`). With `--serve`, run `factory-dashboard --serve --open` in the background: the approvals page, where paused runs can be approved, rejected or answered |
| `address <run-id \| PR#> [--all-open]` | Addresses review comments on an open factory PR: triages unresolved threads, fixes the actionable ones, re-runs guards and CI, and replies per `feedback.reply`. Read `stages/address.md` before running it. Re-run it after each review round, or poll with `/loop 30m /factory address --all-open` |
| `insights [run-id] [--repo-name <name>]` | `factory-insights`: lead time, working time per stage, time waiting on gates, plan→ship escalations, top pause reasons, time stopped by limits and limit hits by kind, tokens, tool uses and cost (reported, estimated from `[insights] prices`, or unpriced; unmeasured agents, with neither tokens nor a reported cost, are counted separately). Show the summary as a short table. Dry runs are left out |
| `improve [--repo-name <name>]` | Tuning suggestions for repo config and role prompts from past runs. Read `commands/improve.md` before running it. |
| `publish [--setup]` | Publishes this machine's runs to the **Code Foundry Insights** artifact on claude.ai. Read `commands/publish.md` before running it. |
| `abandon <run-id> [reason]` | Gives up on a run: records why, closes its PR and sets `status` to `abandoned`. Read `commands/abandon.md` before running it. |
| `restart <run-id>` | Brings an abandoned run back. Its next PR is a new one. Read `commands/abandon.md` before running it. |
| `clean` | Removes the worktrees of `done` runs after you confirm. Read `commands/clean.md` before running it. For each `done` run whose `factory-state list` entry has `followup_pending` true, read `commands/closeout-followup.md` first and don't offer its worktree until the marker is cleared. |

## Driving a run
Each stage is a file, `stages/<stage>.md`. Reading it (resolved from this skill's directory) is mandatory at the start of every stage, including a re-run, even if it seems familiar from earlier in the session: summarisation may have dropped it. The same applies when a step points to another stage file's step. The `feedback` stage is `stages/address.md`.

For what the run state fields mean, see `../factory-shared/state-schema.md`. Read it only when needed.

Read and follow them in order, one at a time: `stages/intake.md` → `stages/plan.md` → `stages/build.md` → `stages/verify.md` → `stages/ship.md`. Intake takes the item, the target repo (`--repo`) and `--dry-run` from the command; later stages take the run id intake creates. A no-code run (`plan.no_code`) leaves that order after the plan: `stages/plan.md` → `stages/deliver.md`. After each one, re-read `factory-state get <run> stage status`:
- `running`, with the stage advanced: start the next stage.
- `paused`: stop. Give the user the gate reasons (`factory-state get <run> gates`) and the resume command.
- `failed`: stop and report the error event.
- `limited`: a role agent hit a usage, budget or rate limit (`factory-state get <run> limit`). Stop. Show the kind, the role, the stage, when it resets (`resets_at`, else `resets_hint`, else "unknown") and `/factory resume <run>`.
  - **Auto-resume offer:** only when `resets_at` is known, offer **once** to resume the run in this session a couple of minutes after it. Say it only fires while this session stays open. Never schedule anything without the user's explicit yes. On a yes:
    1. `factory-state set <run> limit.auto_resume '{"by":"user","via":"terminal","at":"<now>","fire_at":"<resets_at + ~2 min>"}'`.
    2. Schedule a one-shot in-session wakeup at `fire_at` whose prompt is `/factory resume <run>`: a one-shot `CronCreate`, or `ScheduleWakeup`. A single `ScheduleWakeup` delay is capped at 3600 seconds, so a longer wait needs `CronCreate` or chained wakeups.
- `in-review`: the PR is open. Give a short summary (PR link, risk level, CI loops, unverified items, from `factory-state get <run> pr risk.ship ci.loops unverified`), the dashboard path, and `/factory address <run>` for review comments. The run becomes `done` when the PR is merged or closed.
- `abandoned`: given up on (`/factory abandon`). Give the reason and `/factory restart <run>`.
- `done`: auto-merged, a delivered no-code run, a dry run, or a PR that merged or closed while a stage was still working (`stages/verify.md`, **PR guard**). Give the same summary. For a no-code run, give what the deliver stage reports instead.
