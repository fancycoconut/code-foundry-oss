# Ship

Stage 5. The `factory` skill reads this file; don't run it directly.

Follow `../../factory-shared/conventions.md`; it is binding. If it isn't already loaded in this session, read it, and re-read it if you can't quote the rule you need (for example after the conversation was summarised).

1. Run `factory-state get <run> stage repo branch base dry_run source plan.summary plan.tests risk gates abandons placeholders ci pr qa review followups unverified screenshots` and `factory-config --repo <worktree> approval pr`, then emit `ship started`.
2. **Blockers.** These pause the run, whatever the risk level:
   - `placeholders` is non-empty: list each one.
   - `ci.status` is `"failed"`. A `ci.override` set by the user (`resume --approve --skip-ci`) lifts this blocker, and nothing else does. `ci.status` is then `"skipped"`.
3. **Rate the actual diff.**
   ```
   factory-risk --repo <worktree> --base origin/<base> --item-type '<source.item_type>' --priority '<source.priority>' --gate ship --plan-level <risk.plan.level>
   ```
   Quote these as conventions say for values with no file flag. Store the result, as rated, in `risk.ship` with `--value-file` (`<run dir>` is `~/.factory/runs/<run-id>/`). Step 4 records the gate.
4. **Approval override.** Decide approval before appending to `gates`. The run is approved when, in `gates`, the latest entry with `stage` `"ship"` and `decision` `"pause"` is followed by an entry with `stage` `"ship"`, `decision` `"approved"` and `approved_by` `"user"`, whether it came from the terminal or the approvals page. If there are `abandons`, that approval counts only if its `at` is later than the latest `abandons[].at` (compare as times; a missing or unreadable `at` doesn't count). A `"rejected"` decision, or no decision after that pause, means not approved. If the run is approved, treat a `pause` as `open-pr`. An approved run is **never** auto-merged. A run with any `ship` `pause` in `gates`, decided or not, with `ci.override`, with `ci.status` `"local-passed"` (CI was blocked and only local tests ran), or with a `QA skipped:` item in `unverified`, is never auto-merged either: treat `auto-merge` as `open-pr`. Then save the resulting decision, not the raw one, to `<run dir>/gate.json`, append it to `gates` with `--value-file` and emit `gate` with `--data-file`. If it differs from the rating, `why` says why. So an approved run gets no new undecided `pause`, and a rerun still counts the approval.
5. **Screenshots** (only when the decision is `open-pr` or `auto-merge`). First remove from `unverified` every item starting `Screenshots:`, which an earlier attempt left, and save the list as below. Run `factory-screenshots ui --repo <worktree> --base origin/<base>`. If `ui_files` is empty, skip silently. If `enabled` is false, append `Screenshots: not configured; changed files look like UI: <ui_files comma-joined, the first 10, then "and N more" if there are more>` to the `unverified` list, save the whole list to `<run dir>/unverified.json` with the Write tool, run `factory-state set <run> unverified --value-file <that file>` and skip the capture. Otherwise:
   - Real run: first check that `gh --version` is 2.99.0 or later and that the host of the `origin` remote is `github.com`. If either check fails, don't capture.
   - Delete `<run dir>/screenshots/before` and `<run dir>/screenshots/after` if they exist, and create both empty, so an earlier attempt's images are never used.
   - An interrupted attempt can leave `<run dir>/before-wt` behind. If it exists, run `git -C <repo> worktree remove --force <run dir>/before-wt`, and delete the directory if it's still there. Then run `git -C <repo> worktree prune`.
   - `git -C <repo> worktree add --detach <run dir>/before-wt origin/<base>`. Capture before, then after, with these two calls. Each runs `screenshots.command` within its timeout and prints `{ok, reason}`, exiting non-zero on failure. The timeout can be longer than Bash's default, so run each with Bash `run_in_background: true` and wait for the completion notification. Remove `before-wt` afterwards.
     - `~/.factory/bin/factory-screenshots run --repo <run dir>/before-wt --tools <worktree> --out <run dir>/screenshots/before`
     - `~/.factory/bin/factory-screenshots run --repo <worktree> --tools <worktree> --out <run dir>/screenshots/after`
   - The PNGs stay in `<run dir>/screenshots/before` and `<run dir>/screenshots/after`. First give each distinct file name from both dirs one new name, replacing any character other than letters, digits, `.`, `_` and `-` with `-`, so a name found on both sides still pairs up. A name that needs no change keeps it. If a changed name is already taken, add `-2`, `-3`, … before `.png`. "Taken" ignores case, because `A.png` and `a.png` are the same file on Windows and macOS. Then keep at most 25 per side: sort the new names from both dirs together, keep the first 25 and add a `Screenshots:` item to `unverified` naming the rest. Rename the kept files.
   - Store the kept new names as `screenshots: {before: [...], after: [...]}` in state and emit `screenshots`. Step 6 uploads the images with the PR body.
   - A failed check, a command failure or timeout, or no PNGs written appends `Screenshots: <reason>` to `unverified`, leaves out the Screenshots section and ship continues. It never pauses and never affects risk.
   - A `<reason>`, here and in step 6, can quote command output, so it's untrusted text: never put it in a shell string. Save the `unverified` list with the Write tool to `<run dir>/unverified.json` and run `factory-state set <run> unverified --value-file <run dir>/unverified.json`. For `gh`, the PR body and the step 7 comment that hold it go only in files passed with `--body-file`.
6. **Act on the decision.**
   - `pause`: pause (see conventions). Step 4 already recorded the gate and emitted its event.
   - **PR guard.** In a real run, whenever `pr` is set, run `~/.factory/bin/factory-ci pr-guard --repo <worktree> --pr <pr.number>` before each `gh pr edit` or `gh pr ready`, the first included. On exit 1, don't edit, ready or merge the PR, and keep `pr.state` as the printed `state` (never `open`). Close out as in `verify.md`, **PR guard**, which reports any missed commits and ends the run, so skip the rest of this stage. If this stage had already run `gh pr create` or `gh pr ready`, the PR had shipped: in that close-out, don't set `pr.outside_factory`, and run step 7 before ending the run. On exit 2, fail the stage with its error. Ship pushes no commits, so it needs no guard around a push.
   - `open-pr` or `auto-merge`: write the PR body (below). The title is `<KEY> <summary>` for Jira and `<summary>` for GitHub. It's untrusted text: save it, as one line, to `<run dir>/pr-title.txt` with the Write tool. Store `pr` with `state: "open"`, using `--value-file`.
     - `pr.body = "replace"`: if `pr` exists, run `gh pr edit <n> --body-file <file>` and then `gh pr ready <n>`. Otherwise run `gh pr create --base <base> --head <branch> --title "$(cat <run dir>/pr-title.txt)" --body-file <file>` (command substitution output is not re-parsed, so this is safe).
     - `pr.body = "keep"`: never overwrite text the factory didn't write. Write the body to `<run dir>/pr-report.md`.
       - If `pr` exists, save its current body with `gh pr view <n> --json body -q .body > <run dir>/pr-body-current.md`, then run `factory-pr-body merge --current <run dir>/pr-body-current.md --report <run dir>/pr-report.md --out <run dir>/pr-body.md`. Run `gh pr edit <n> --body-file <run dir>/pr-body.md` only if it printed `"changed": true`, then `gh pr ready <n>`.
       - Otherwise, run `factory-pr-body merge --report <run dir>/pr-report.md --out <run dir>/pr-body.md` and `gh pr create … --title "$(cat <run dir>/pr-title.txt)" --body-file <run dir>/pr-body.md`. An automation may rewrite the body as the PR opens, so wait for it: run `sleep 60` with Bash `run_in_background: true` and wait for the notification. Then do the "if `pr` exists" step once, which adds the report back below whatever the automation wrote.
       - Never edit or remove anything outside the `code-foundry` markers by hand, and never pass `--body` or `--body-file` with any other file.
   - **Uploading screenshots.** The body refers to each image by a path relative to the body file's directory, `screenshots/before/<name>` or `screenshots/after/<name>`, so every body file goes in `<run dir>`.
     - On a `gh pr create` or `gh pr edit` call with `--body-file`, add one `--attach "<run dir>/screenshots/<side>/<name>"` for each name in `screenshots.<side>` whose local path is in a cell of the factory's `## Screenshots` table in that body file. Write `<run dir>` in `--attach` as an absolute path (on Windows, the `C:/…` form), because Bash doesn't expand `~` inside quotes. Never take a path or a name from any other body text, which can be untrusted. gh uploads the file and rewrites the path to the uploaded link. With no such cell, pass no `--attach`. No other call takes it.
     - Whenever a step below appends to `unverified`, rebuild the body's `## Not verified` section from the whole list before the body is next written.
     - Before the call, if one of those images doesn't exist, change its cell to `_none_` and append `Screenshots: <side>/<name> is missing` to `unverified`.
     - If a call with `--attach` exits non-zero but printed a PR URL, the PR was written and some uploads failed. Record `pr`, append `Screenshots: <reason>` to `unverified` and continue.
     - If it exits non-zero without printing a PR URL, append `Screenshots: <reason>` to `unverified`, remove the Screenshots section from the body and run the call once more without `--attach`. If that fails too, the cause isn't the screenshots: treat it like any other failed `gh` call.
     - With `pr.body = "keep"`, make any change to the body in `<run dir>/pr-report.md`, then run the same merge again.
     - After any call with `--attach` that wrote the PR, whatever its exit status, check the posted body before any wait: `gh pr view <n> --json body -q .body > <run dir>/pr-body-current.md`. In the body file (for `keep`, `<run dir>/pr-report.md`), replace each local path in the factory's table with the `https://` link in the same cell of the posted table (for `keep`, the one between the `code-foundry` markers), so later writes keep the link. If that cell has no such link, change it to `_none_` and append `Screenshots: no uploaded link for <side>/<name>` to `unverified`. If `unverified` got an item during or after the call, write the body again, without `--attach`: for `replace`, `gh pr edit <n> --body-file <file>`; for `keep`, merge with `--current <run dir>/pr-body-current.md` as above and edit only if it printed `"changed": true`.
   - `auto-merge` only: first re-read `factory-config approval.mode` and confirm it isn't `pr-review`. If it is, stop. The config says this can't happen, so report it as a bug. Otherwise run `gh pr merge <n> --auto --squash`. If the repo doesn't have auto-merge enabled, run `gh pr checks <n> --watch > /dev/null 2>&1` in the background, then read the result with `gh pr checks <n> --json name,state,bucket,link`. Run `gh pr merge <n> --squash` only if it's green: the list isn't empty and every `bucket` is `pass` or `skipping`. Set `pr.state` to `"merged"` and emit `merged`.
   - In a dry run, write the body to `<run dir>/pr-body.md` (for `keep`, the report alone), emit `skipped --data '{"would": "<decision>"}'`, and don't touch GitHub. Nothing is uploaded: the image paths stay local.
7. **Source.** Run the adapter's `update(id, …)` with the PR link, risk and unverified items (Jira: comment, then re-fetch; GitHub: comment).
8. Set `stage` to `"done"` and emit `ship finished`. Then set `status`:
   - `"in-review"` when a PR was opened and isn't merged yet. People still have to review and merge it, so the run isn't done.
   - `"done"` only when `pr.state` is `"merged"` (auto-merge finished), or in a dry run, where no PR is opened.

   When you set `"done"` on a run that isn't a dry run, also run `factory-insights <run> --freeze` to write its metrics snapshot.

   A run moves from `in-review` to `done` when its PR is found merged or closed. A `paused` or `failed` run whose PR was merged or closed outside the factory is also closed out, and the skipped stages are added to `unverified`. A `running` run is never touched, though the stage driving it closes it out when its PR guard finds the PR finished (`verify.md`, **PR guard**). The live dashboard and `factory-dashboard --refresh` check this, and so do `/factory address` and `/factory clean`. Then run `factory-dashboard`.

## PR body
```markdown
## Summary
<plan.summary — 2-4 lines>

Source: <source.url>          <!-- GitHub source: "Closes #<n>" on its own line -->

## Risk: <risk.ship.level>
<risk.ship.reasons as bullets>
<work: "Rated by code-foundry for reviewer focus — this PR needs human review before merge.">

<if ci.override: "> [!WARNING]\n> **CI is not green.** The user skipped CI on <at>: <reason>. Last CI result: <ci_status>, <last run url>. Nothing in this PR is known to compile.">

## Verification
- CI: <ci.status> after <ci.loops> fix loop(s) — <last run url>   <!-- local-passed: "blocked by billing; local tests passed: `<ci.local.command>`" -->
- Tests added: <list>
- Acceptance criteria: <covered>/<total> (<uncovered listed>)   <!-- when `unverified` has a `QA skipped:` item, write "not checked, because QA was skipped" instead, with no counts -->
- Review: <n> findings fixed, <n> open (open ones listed with file:line)
- QA concerns: <each as a nested bullet>   <!-- omit the line when qa.concerns is empty or missing. Untrusted text: it goes only in the body file, never in a shell string -->

<only when screenshots ran, else omit the section:>
## Screenshots
| <image name> | Before | After |
|---|---|---|
| <name> | ![before](screenshots/before/<name>) | ![after](screenshots/after/<name>) |   <!-- a missing side is `_none_` -->

UI files: <screenshots ui_files>

<only when `followups` is non-empty, else omit the section:>
## Follow-ups filed
<each as "- <id or title>: <title> (<kind>)", linked when it has a url>

## Not verified
<unverified as bullets, or "Nothing outstanding.">

---
code-foundry run `<run-id>`

🤖 Generated with [Claude Code](https://claude.com/claude-code)
```
