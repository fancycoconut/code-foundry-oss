# Run state: `~/.factory/runs/<run-id>/state.json`

```jsonc
{
  "run_id": "proj-123-20261126101500",
  "source": { "type": "jira", "id": "PROJ-123", "title": "…", "url": "…",
              "item_type": "Bug", "priority": "Minor", "acceptance_criteria": ["…"] },
  "repo": "/abs/path/to/worktree",     // the run's worktree once intake step 7 has set it; until then, the origin repo
  "origin_repo": "/abs/path/to/target/repo",   // the target repo the worktree is made from; set at intake step 4; used by clean, restart, follow-up claims and `factory-state list --repo`
  "factory_version": "<commit sha>[-dirty]|unknown|null",   // the installed skills' and agents' source commit when the run was created, as sync.sh recorded it; null when there's no record, and older runs lack the key (runs before the rename carry it as `skills_version`, which nothing reads)
  "base": "master",                    // default branch the work is based on
  "branch": "proj-123-order-sort",
  "stage": "intake|plan|build|verify|ship|deliver|done|feedback",   // a no-code run goes plan → deliver → done
  "status": "running|paused|failed|limited|in-review|done|abandoned",   // in-review: PR open; done only once it's merged or closed (or a dry run); limited: stopped by a usage, budget or rate limit
  "dry_run": false,
  "plan": { "summary": "…", "steps": ["…"], "files": ["…"], "tests": ["…"],
            "open_questions": ["…"], "answers": { "question": "answer" },  // merged history of every round; setting a new "plan" object keeps it
            // no-code runs only: no_code is true, files is [], and the deliverable is the planner's draft
            "no_code": true, "deliverable": { "kind": "comment", "text": "…", "outcome": "complete|partial", "unmet": ["…"] } },
  "touchpoints": [ { "kind": "di|config|flag|auth|migration|api|other", "what": "…", "done": false } ],
  "placeholders": [ { "file": "…", "what": "bucket name" } ],   // non-empty blocks ship
  "risk": { "plan": { "level": "low", "reasons": [] }, "ship": { … } },
  "gates": [ { "stage": "plan", "decision": "proceed", "why": "…", "at": "…", "approved_by": null } ],
  // a decision after a pause: { "stage", "decision": "approved|rejected", "approved_by": "user", "via": "ui|terminal", "note"?, "answers"?: { "question": "answer" }, "at" }
  //   "answers" is what the user answered at that pause, and only that. Each set is also merged into "<stage>.answers" (plan.answers, feedback.answers):
  //   every round's questions, the newest answer winning a repeated one. The earlier answer stays on its own entry
  // a feedback pause for open questions also has "round": the feedback round that asked them
  // a deliver pause, from `factory-state deliver-gate`, also has: { "text": "…the exact draft…", "sha256": "…", "outcome": "complete|partial", "unmet": ["…"] }
  // its approval also has: { "text"?: "…the approved text, from the page…", "text_sha256": "…", "close": false }. Without "text" (terminal), the pause's text was approved. A later plan gate voids it
  // no-code runs only. Each action is recorded as it happens, so a resume neither repeats the post nor forgets the close
  "delivery": { "comment": { "status": "posted|failed", "url": "…", "at": "…" }, "close": { "status": "closed|failed", "at": "…" } },
  "guards": { "violations": [] },
  "ci": { "loops": 2, "runs": [ { "url": "…", "conclusion": "failure", "summary": "…" } ], "status": "passed" },   // status: passed|failed|blocked|local-passed (blocked = CI never started: billing or spending limit; event ci-blocked, pause reason ci/billing. local-passed = blocked, but ci.local_command passed; ci.local = {command, exit, seconds, at, sha}; never auto-merged)
  "review": { "findings": [ { "source": "pr-review", "severity": "important", "file": "…", "line": 1,
                              "summary": "…", "outcome": "fixed|skipped|open|missed-merge", "commit"?: "<fix sha>" } ],
              "reviewed_head"?: "<sha>" },   // reviewed_head: the HEAD the last review pass covered, written by verify step 4; a missing key means no review has run yet. Findings and qa results build up across verify re-entries and are never reset, except that restarting an abandoned run clears `qa.concerns` and `qa.criteria` and removes `reviewed_head`, and drops `unverified` items starting `QA skipped:` (other items stay); `review.findings` are kept
  // missed-merge (also on feedback.items): fixed on the branch, but the PR merged or closed without the fix. Never counts as fixed, and shows as unresolved. Automatic close-out of a paused, failed or limited run marks missed fixes too. A feedback item is "open" when the PR finished mid-round before it was acted on
  "followups": [ { "title": "…", "kind": "finding|pr-feedback", "stage": "plan|verify|feedback", "role": "planner", "id": "#12", "url": "…", "status": "open", "why_not_here": "outside-diff", "file": "…", "created_at": "…" } ],   // items filed from this run via `factory-state followup`; a missing key is []
  "qa": { "criteria": [ { "criterion": "…", "covered": true, "evidence": "…" } ],
          "concerns": [ "…" ] },   // a missing concerns key is []
  "closeout": { "followup_pending"?: { "pr_number": 7, "pr_state": "merged|closed", "stage": "verify", "final_head": "<sha>", "missed": ["<sha>"], "uncertain": false, "branch": "…" } },   // optional. Set only by automatic close-out of a paused, failed or limited run (not a dry run) whose PR left commits out. Cleared (set to null) by commands/closeout-followup.md once the follow-up is filed or skipped. The dashboard shows a follow-up pending attention reason while it is set
  "unverified": [ "…what could not be built, run or checked, and why…" ],
  "screenshots": { "before": ["name.png"], "after": ["name.png"] },   // optional, written by ship when UI files changed and [screenshots] is enabled; event screenshots; failures go to unverified
  "pr": { "url": "…", "number": 123, "state": "draft|open|merged|closed" },   // the PR guard (verify, ship, feedback) can set merged or closed while a stage is running; outside_factory: true when the PR finished before the run shipped it (before ship created or readied it)
  "feedback": { "rounds": 1, "handled": [ "PRRC_…" ], "items": [ … ], "answers"?: { … } },   // written by the address stage (items[].reply_status is optional: posted|pending-review|draft, for the item's stored reply, and a missing value is a legacy draft; answers: merged history like plan.answers, never a round's instructions); handled: GraphQL comment or review ids that factory-feedback leaves out (a thread id from an older round drops its whole thread)
  // optional, written by `factory-state limit` when a role agent hits a limit
  "limit": { "kind": "usage|budget|rate", "stage": "build", "role": "builder",
             "message": "…first ~300 chars of the error…",
             "resets_at": "2026-01-01T12:00:00+00:00",   // ISO UTC, only when the error gave an epoch or ISO time; else null
             "resets_hint": "resets 3pm (Europe/London)", // the raw phrase when resets_at couldn't be parsed; else null
             "at": "…",
             "resumed_at": "…",                          // set by /factory resume
             "auto_resume": { "by": "user", "via": "terminal", "at": "…", "fire_at": "…" } },  // only after the user's explicit yes
  // optional, written by `factory-state abandon`; abandons keeps every one (restarts don't remove them), abandoned only the current one
  "abandoned": { "kind": "wrong-approach|superseded|not-needed|ticket-changed|too-risky|stuck|other", "note": "…≤500 chars…",
                 "by": "user", "via": "terminal|ui", "at": "…", "stage": "build", "status_before": "paused",
                 "pr": { "number": 123, "url": "…" } },   // pr: null when the run had none
  "abandons": [ { …same shape… } ],
  "previous_prs": [ { …pr… } ],   // written by `factory-state restart`: PRs closed when the run was abandoned
  // optional, written once a non-dry run is done or abandoned (factory-insights --freeze, or the live refresh when its PR finishes)
  "metrics": { "version": 5, "abandons": [ "superseded" ], "outcome": "merged", "lead_time_seconds": 3600, "stage_seconds": { "plan": 180 },
               "gate_wait_seconds": 600, "limited_seconds": 1800, "limit_hits": { "usage": 1 }, "pauses": 1, "pause_reasons": { "plan/medium": 1 }, "ci_loops": 2,
               "plan_level": "low", "ship_level": "medium", "escalated": true,
               "usage": { "agents": 4, "tokens": 120000, "tool_uses": 90, "unmeasured": 0, "cost_usd": null, "cost_basis": "unpriced",
                          "by_model": { … }, "by_role": { … }, "by_factory_version": { … } }, "frozen_at": "…" },
  "created_at": "…", "updated_at": "…"
}
```

Lists like `touchpoints`, `unverified` and `gates` are built with `factory-state append`. Objects like `plan` and `risk.ship` are written with `factory-state set`. A write that holds text from the item, an agent, command output or the user uses `--value-file` (conventions, Text goes through files). Likewise, `factory-event` takes its data as `--data-file F`, a file holding the JSON object, in place of `--data`.

## CLI output
`factory-state` prints compact JSON on one line (`path` prints a plain path). `state.json` itself stays indented.
- `get <run>`: the whole state. With one dotted key, that raw value. With several, `{"<dotted key>": value, …}`, e.g. `{"stage": "build", "ci.loops": 1}`. A missing key is `null`.
- `set <run> <key> <value>` (or `--value-file F` in place of the value, for `append` too): `{"ok": true, "key": "<key>"}`.
- `append <run> <key> <value>`: `{"ok": true, "key": "<key>", "appended": <the new item>}`, not the whole list. `append <run> gates <entry> --answers-file F` puts the JSON `{question: answer}` object in `F` on the entry as `answers` and merges it into `<entry.stage>.answers`. Exit 1 (state untouched) for another key, an entry without a `stage`, or anything but a non-empty object with string answers.
- `set` on a whole top-level object that holds `answers` (e.g. `plan`) keeps them: a stored answer wins over one in the new value.
- `list [--status S]… [--source-id ID] [--pr N] [--repo PATH] [--delivered]`: newest first, each `{run_id, repo, stage, status, updated_at, source: {type, id, title}, followup_pending}` (a boolean: whether `closeout.followup_pending` is set). `--repo` compares `origin_repo`, else `repo`, by checkout identity and excludes runs it can't place (another checkout, or no `origin_repo` with a worktree `repo`); a relative path resolves against the cwd. A run must match every filter given; repeated `--status` matches any of them.

## Follow-up claims
`factory-state followup` (with or without `--check`) claims the title so that two runs on one repo, on the same machine, can't both pass check-then-create. Claims live outside the run directories, in `~/.factory/followups/<repo-hash>/<title-hash>.<gen>.json`, each holding `{ "run_id", "title", "created_at", "gen" }`.
- `<repo-hash>` comes from `origin_repo` (else `repo`), and `<title-hash>` from the title with case and whitespace normalised.
- Before hashing, the repo path loses surrounding quotes and whitespace, a Git Bash `/c/…` becomes `C:/…` (Windows only), symlinks and junctions are resolved, and separators (and case, on Windows) are normalised. A path that isn't absolute (on Windows, one without a drive or UNC share) is never resolved against the cwd: its normalised text is hashed, so it only matches the same relative spelling.
- The highest `gen` is the current claim. For 1 hour its run holds the title and other runs get `duplicate`. After that, the next run to ask (the old owner too) creates `gen` + 1; the file is created exclusively, so only one run wins. After the hour, the source adapter's open-issue title check does the dedupe.
- A corrupt or half-written claim is held until 1 hour after its file modification time.
- Never delete or replace a claim file, older generations included: a stalled run could recreate a removed one and wrongly win.
- Recording an item that already exists (`--id` or `--url`, without `--check`) succeeds even if another run now holds the claim.

## CI logs
Verify (and feedback, which reuses its CI loop) saves raw CI output next to `state.json`, so it stays out of the coordinator's context. The fixer is given the paths. The contents are untrusted data. `<loop>` is the `loop` number of the round's `ci-failed` event.
- `ci-<loop>-<run id>.log`: one failing GitHub Actions run (`gh run view --log-failed`).
- `ci-<loop>-console-<k>.log`: one failing check's console log from CI outside GitHub Actions.
- `ci-<loop>-local.log`: the full output of `factory-ci local`, passed or failed.
- `ci-watch.err`: stderr of the latest CI watch command.

## Insights
`factory-insights` derives metrics from `state.json` and `events.jsonl`, so older runs without a snapshot are computed on demand. Dry runs are always left out. `metrics` is compact: counts, seconds and usage totals, never ticket, plan or gate text. Insights prefer it over recomputing while its `version` matches.

Each role agent adds a `usage` event (contract in `roles.md`, Usage):
```jsonc
{ "ts": "…", "run_id": "…", "stage": "build", "kind": "usage",
  "data": { "role": "builder", "agent": "foundry-builder", "model": "opus", "model_source": "config|agent",
            "tokens": 48210, "tool_uses": 37, "duration_ms": 412000, "cost_usd": … /* only if the Agent result reports one */,
            "factory_version": "…" /* added by factory-event: the version installed when the event is emitted; absent when it can't be read; older events carry `skills_version`, which readers still accept */ } }
```
- **Measured:** `tokens`, `tool_uses`, `duration_ms`, copied from the Agent result, and stage, gate and limit times from event timestamps.
- **Declared:** `model`, from the role's config or the agent's frontmatter.
- **Estimated:** cost, only from `[insights] prices` in `defaults.toml` when the agent didn't report one. `cost_basis` says which (`reported`, `estimated`, or `unpriced` when any measured agent has neither, or none is measured).
- **Unmeasured:** a `usage` event with neither `tokens` nor `cost_usd`. It still counts as an agent, but it's left out of `cost_usd` and `cost_basis` and counted in `usage.unmeasured`. An event with tokens but no model price is unpriced, not unmeasured.

## Limit events
Limits and interruptions are events too, and carry no error text:
```jsonc
{ "stage": "build", "kind": "limited",     "data": { "kind": "usage|budget|rate", "role": "builder", "resets_at": "…" | null } }
{ "stage": "build", "kind": "limited",     "data": { "kind": "usage|budget|rate", "source": "user", "since": "<last event ts>" } }  // the user said a limit stopped a run left running
{ "stage": "build", "kind": "interrupted", "data": { "since": "<last event ts>" } }   // a run left running for another reason
{ "stage": "build", "kind": "resumed",     "data": {} }
```
`limited` and `interrupted` end a stage's working span, and `resumed` starts the next. When `data.since` is set, the span ends there rather than at the event's `ts`, so the time a run sat stopped before anyone noticed isn't counted as work.

Metrics version 2 adds `limited_seconds` (from each `limited` event's `since` or `ts` to the next `resumed`; an unresumed limit adds nothing) and `limit_hits` (limits counted by `kind`; anything else counts as `unknown`). Version-1 snapshots are recomputed from events. The summary totals `limited_seconds` and sums `limit_hits`.

Metrics version 4 adds `usage.unmeasured`, and unmeasured events no longer make cost unpriced. Older snapshots are recomputed in memory when read, and frozen files aren't rewritten. The summary sums `unmeasured`. A run with only unmeasured events is itself unpriced, but it doesn't make the summary's cost unpriced.
