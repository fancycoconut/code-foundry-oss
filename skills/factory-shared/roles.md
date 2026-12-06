# Role agents and their output contracts

The factory's stages don't do the heavy work themselves. They resolve a role from config (`factory-config --repo <repo> roles.<role>`) and launch it with the **Agent** tool:

- `subagent_type`: the role's `agent` value. The defaults are `foundry-planner`, `foundry-builder`, `foundry-reviewer`, `foundry-fixer` and `qa-review`. Any agent name works as an override.
- `model`: the role's `model`, if one is set.
- `effort`: the role's `effort` (`low`, `medium`, `high`, `xhigh`), if one is set. Never `max`: config rejects any effort outside `low`, `medium`, `high`, `xhigh`. Without `model`/`effort` in config, the agent's own frontmatter defaults apply (planner: opus, high; builder: opus, medium; reviewer: sonnet, high; fixer: sonnet, medium). Profile overrides are in `docs/configuration.md`.
- The prompt is built from these sections, in order:
  1. `Run: <run-id>  Repo: <repo>  Branch: <branch>`
  2. `Load these skills first: <role.skills>`
  3. Just the inputs the role needs (listed below). Never pass the builder's reasoning to a reviewer.
  4. `Repo instructions: <role.extra_prompt>`, if one is set
  5. The output contract below, verbatim, ending with "Reply with only that JSON."

The coordinator parses the JSON reply and writes it into state. If the reply isn't valid JSON matching the contract, ask the same agent once to resend it (SendMessage). If it fails again, fail the stage.

## Limits
When the Agent tool, or a SendMessage that continues an agent, returns an error instead of a reply (the one exception is a QA agent that isn't installed, see qa):
1. Still emit the `usage` event (below) with whatever numbers the result shows.
2. Save the error text, unchanged, to `<run dir>/limit-message.txt` with the Write tool (`<run dir>` is `~/.factory/runs/<run-id>/`), then run `factory-state limit <run> <stage> --role <role> --message-file <run dir>/limit-message.txt`.
3. Exit 0: it was a usage, budget or rate limit, and the run is now `limited`. Emit `factory-event <run> <stage> limited --data '{"kind": "<kind>", "role": "<role>", "resets_at": <resets_at or null>}'` (no message text in events). Don't resend, don't fail the stage, and **stop**. The factory skill tells the user how to resume.
4. Exit 2: not a limit. The resend-once-then-fail rule above applies.

## Usage
After **every** role agent returns (including a resend, each parallel reviewer, and each round of an agent continued with SendMessage), emit one `usage` event for it (an agent that never launched, see qa, gets none):
```
factory-event <run> <stage> usage --repo <worktree> --data '{"role": "builder", "agent": "foundry-builder", "model": "opus", "model_source": "config", "tokens": 48210, "tool_uses": 37, "duration_ms": 412000}'
```
- `role`, `agent`: the role name and the `subagent_type` you launched.
- `model`, `model_source`: the role's `model` with `"config"` when it's set, otherwise the agent's frontmatter model with `"agent"`.
- `tokens`, `tool_uses`, `duration_ms`: copy the numbers **exactly** from the Agent tool's result (its total tokens, tool uses and duration), or for a continued agent, from that round's result. A background role agent's hand-back message has no usage numbers: wait for its task notification before emitting the event, and copy them from there. Leave a key out only when no result or notification shows it. Never estimate or round. `factory-insights` counts an event with neither `tokens` nor `cost_usd` as unmeasured.
- `cost_usd`: only if the Agent result reports a cost. Never work one out yourself: `factory-insights` estimates cost from `[insights] prices`, or shows it as unpriced.
- `factory_version`: `factory-event` adds it itself, so never set it. (Older events carry it as `skills_version`.)

`factory-insights` and the dashboard read these events. They carry no prompt or reply text.

## planner
Inputs: the source item (title, description, acceptance criteria), the repo path, and the base branch.
```json
{"summary": "…", "steps": ["…"], "files": ["predicted/path.cs"], "tests": ["spec to add"],
 "touchpoints": [{"kind": "di", "what": "register IS3Client in Autofac module X"}],
 "placeholders": [{"file": "…", "what": "…"}], "open_questions": ["…"],
 "deliverable": {"kind": "comment", "text": "…", "outcome": "complete|partial", "unmet": ["…"]},
 "followups": [{"title": "…", "body": "…", "file": "…", "line": 1, "kind": "finding", "why_not_here": "outside-diff|large|public-api|migration|config|decision"}]}
```
`deliverable` is optional: include it only when the item needs no file change, and leave it out otherwise. It makes the run no-code: `files` must be `[]`, and `text` is the comment to post, which the user approves in the deliver stage. `comment` is the only `kind`. `outcome` is `partial` if any acceptance criterion is unmet or the result is inconclusive, with each one listed in `unmet`.
`followups` is optional: debt the Boy scout rule (conventions.md) says can't be fixed in this run, with `why_not_here` naming the condition that fails; debt it says can be fixed belongs in the plan, a finding or a fix instead. From the planner it is debt noticed while planning, filed as separate items by the stage (conventions, Follow-ups). The reviewer and fixer have the same optional field with the same shape (fixer: `kind` is `pr-feedback` for valid PR feedback it defers to another ticket. When the fixer runs in verify, its followups are findings: the stage files them with `findings_label` and `--kind finding`; `feedback_label` is for address only).
`open_questions` that can't be answered from the repo or ticket pause the run for the user, whatever the risk level.

## builder
Inputs: the plan and touchpoints from state, the branch, and the commit prefix mode.
```json
{"commits": ["sha subject"], "files_changed": ["…"], "tests_added": ["…"],
 "touchpoints_done": ["what"], "placeholders": [{"file": "…", "what": "…"}],
 "not_compiled_or_run": ["…"]}
```

## reviewer (one agent per configured review skill, launched in parallel)
Inputs: the repo, the base and the branch (so it reads `git diff <base>...HEAD` itself), the acceptance criteria, and the name of the skill to apply. Optionally a review range: when the factory passes `<from>..HEAD`, report findings only for changes in that range and use `<base>...HEAD` only as context. Report only: never post to GitHub, never edit files.
```json
{"skill": "pr-review", "findings": [{"severity": "important|nit|pre_existing", "file": "…", "line": 1,
  "summary": "…", "failure_scenario": "…"}],
 "followups": [{"title": "…", "body": "…", "file": "…", "line": 1, "kind": "finding", "why_not_here": "outside-diff|large|public-api|migration|config|decision"}]}
```

## qa
Inputs: the repo, the base, the branch, the source item key or URL, and the PR URL if there is one. Optionally a review range: when the factory passes `<from>..HEAD`, check only changes in that range and use `<base>...HEAD` only as context. Uses the existing read-only `qa-review` agent. The factory also tells QA how much of its Broader review section to skip, based on the reviewers launched in this run (rule: `../factory/stages/verify.md` step 4).

If the configured agent isn't installed (it isn't among the Agent tool's available agent types, or launching it fails with an "agent type not found" error), skip QA: don't pause, ask, fail the stage, retry or substitute another agent. Record it in `unverified` (verify.md step 4), and don't emit a `usage` event or run `factory-state limit`. This applies only to the `qa` role and only to a missing agent. Usage limits and every other error follow the rules above, including Limits.
```json
{"criteria": [{"criterion": "…", "covered": true, "evidence": "file:line or test name"}],
 "unverified": ["…"], "concerns": ["…"]}
```

## fixer
Inputs: what to fix (CI failure log file paths and/or confirmed findings), the branch, and the commit prefix mode.
```json
{"fixed": ["what"], "skipped": [{"what": "…", "why": "…"}], "commits": ["sha subject"],
 "followups": [{"title": "…", "body": "…", "file": "…", "line": 1, "kind": "pr-feedback", "why_not_here": "outside-diff|large|public-api|migration|config|decision"}]}
```
