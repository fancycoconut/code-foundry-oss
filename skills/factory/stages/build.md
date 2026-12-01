# Build

Stage 3. The `factory` skill reads this file; don't run it directly.

Follow `../../factory-shared/conventions.md` and `../../factory-shared/roles.md`; both are binding. If they aren't already loaded in this session, read them, and re-read them if you can't quote the rule you need (for example after the conversation was summarised).

1. Run `factory-state get <run> stage repo branch base dry_run source plan touchpoints placeholders` and `factory-config --repo <worktree>`, then emit `build started`.
2. **Builder.** Resolve `roles.builder` and launch it. If `build.test_skill` is set, add it to the skills list. Pass the plan, the touchpoints, the worktree and branch, and these commit rules for `commit.prefix`:
   - `hook` (work): `git commit -m "<subject>"` with **no ticket key**. Your `prepare-commit-msg` hook adds it from the branch name, and `commit-msg` rejects the commit without it. Always use `-m`, because the hook only adds the prefix when a message is given. Never use `--no-verify`. If the hook rejects a commit, report it and don't work around it.
   - `self`: prefix the subject with the item id, e.g. `#12 fix(api): …`.
   - `none`: plain conventional commit.
   Then pass the **commit message style** for `commit.style`:
   - `short`: subject only, like `Move error handling up a layer` or `Fix validation errors not showing detail`. Imperative, sentence case, no `<type>(<scope>):`, no trailing period, at most 50 characters after the prefix. One subject says one thing: if it needs "and" or "so that", split the commit. Add a body (one or two short lines) only when the reason isn't obvious from the diff.
   - `conventional`: `<type>(<scope>): <summary>`, subject at most 72 characters, with the why in a short body. Follow the `commit` skill's style.
   If `commit.co_author` is true, also pass: end every commit message with the trailer `Co-Authored-By: <your model name> <noreply@anthropic.com>`, adding it with `git commit -m "<subject>" [-m "<body>"] --trailer "Co-Authored-By: …"` so the prefix hook still sees `-m`. Use your exact model name as your environment states it (e.g. `Claude Opus 5.5`), never a guess or the role name. Don't add it when `commit.co_author` is false.
   Either way, skip the `commit` skill's "wait for confirmation" step. The gates handle approval. Give the fixer the same rules.
   When the builder returns, emit its `usage` event (roles.md, Usage).
3. **Record.** The builder's reply is agent text, so every write here uses `--value-file` (conventions, Text goes through files). Append `not_compiled_or_run` entries to `unverified`, and append any new placeholders, one file each. Mark touchpoints as done when they match `touchpoints_done`, and save the whole `touchpoints` list back.
4. **Touchpoints.** If any touchpoint is still `done: false`, send the builder the missing list once (SendMessage). If it's still missing after that, keep it in state, add it to `unverified`, and continue. The PR body will show it.
5. **Guards.** Run `factory-guard --repo <worktree> --base origin/<base>`. If it exits 1, launch `roles.fixer` with the violations, emit its `usage` event (roles.md, Usage), then run the guard again. Allow at most 2 rounds. If violations remain, store them in `guards.violations` with `--value-file` (they quote code), set the run to failed and report them. Code that uses syntax the target can't compile must never reach CI.
6. **Sanity.** The working tree must be clean (`git status --porcelain` empty), and `git log origin/<base>..HEAD` must show at least one commit. For work repos, check that every subject starts with the ticket key, which proves the hook ran.
7. Emit `build finished --data '{"commits": n, "files": n}'`, then set `stage` to `"verify"`.
