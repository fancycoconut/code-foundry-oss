# Plan

Stage 2. The `factory` skill reads this file; don't run it directly.

Follow `../../factory-shared/conventions.md` and `../../factory-shared/roles.md`; both are binding. If they aren't already loaded in this session, read them, and re-read them if you can't quote the rule you need (for example after the conversation was summarised).

1. Run `factory-state get <run> stage repo branch base dry_run source plan touchpoints placeholders`, then emit `plan started`.
2. **Planner.** Resolve `roles.planner` and launch that agent, following roles.md. Give it the source item (title, description, acceptance criteria), the worktree path and the base branch, and, when re-planning, all of `plan.answers`: every round's answers, not just the latest. The touchpoint checklist is the main reason this stage exists. First passes tend to miss DI registration, config values, feature flags, auth checks at every level, migrations and placeholders. The planner must list each one explicitly or say "none". Then emit its `usage` event (roles.md, Usage).
3. **Record.** The plan is text drafted from untrusted input, so it only goes through files (conventions, Text goes through files). `<run dir>` is `~/.factory/runs/<run-id>/`. Save `plan` (summary, steps, files, tests, and `open_questions` when there are any, so the approvals page can ask them) to `<run dir>/plan.json` and run `factory-state set <run> plan --value-file <run dir>/plan.json`. Leave `answers` out: `set` keeps the stored ones. Save each touchpoint, with `"done": false`, to `<run dir>/touchpoint-<n>.json` and append it with `factory-state append <run> touchpoints --value-file <that file>`. Append any placeholders the same way, from `<run dir>/placeholder-<n>.json`.
   **No-code.** If the planner returned a `deliverable`, `plan.json` also has `no_code` as `true` and `deliverable` as returned, unchanged. Leave both out otherwise. A reply with a `deliverable` and any `files`, with a `kind` other than `comment`, or with empty `files` and no `deliverable`, is invalid: apply the resend-once rule (roles.md).
   **Follow-ups.** If `followups.enabled` and the run isn't a dry run, file each of the planner's `followups` (out-of-scope debt it noticed) with the adapter's `create(followup)` using `followups.findings_label`, then record it (conventions, Follow-ups), with `plan.files` as the diff files. On a `fix-here` result, resend once asking the planner to add it to the plan as its own step instead (roles.md resend-once rule). In a dry run, emit `skipped` for each instead.
4. **Rate.**
   ```
   factory-risk --repo <worktree> --files '<file>'… --item-type '<source.item_type>' --priority '<source.priority>' --gate plan
   ```
   A no-code plan has no files: pass `--no-code` in place of `--files …`, and only when `plan.no_code` is `true`.
   Quote these as conventions say for values with no file flag. Save the result to `<run dir>/risk-plan.json` and store it with `factory-state set <run> risk.plan --value-file <that file>`. Save `{"stage":"plan", …gate}` to `<run dir>/gate.json`, append it with `factory-state append <run> gates --value-file <run dir>/gate.json`, and emit `gate --data-file <run dir>/gate.json`.
5. **Show the plan** to the user, whatever the gate decision. Include the summary, steps, touchpoints, risk level with reasons, and the gate decision. In work mode, also show the risk as information for the reviewers. For a no-code plan, say so and show the draft result. Approving the plan doesn't authorise posting it: the deliver stage asks for that.
6. **Decide.**
   - If the planner returned any `open_questions` → pause, whatever the risk. List the questions.
   - If the gate is `pause` → pause (see conventions).
   - If the gate is `proceed` → emit `plan finished` and set `stage` to `"deliver"` if `plan.no_code`, else `"build"`.
