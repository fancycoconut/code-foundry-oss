# Configuration reference

Layers are applied in this order, with later layers winning. Tables are merged; lists are **replaced**, not appended.

1. `defaults.toml`
2. `profiles/<profile>.toml`
3. `repos/<repo-name>.toml`. The name comes from the `origin` remote.
4. `<repo>/.factory.toml`, which is optional.

The profile is set by `profile = "…"` in layer 3 or 4. The default is `personal`. Check the result with `factory-config --repo <path> [key]`. It also warns on stderr when installed skill files are missing or differ from the code-foundry repo; run `./sync.sh` to update them. Line endings are ignored, and the check is skipped when run from a linked git worktree.

**Invariant:** if `approval.mode = "pr-review"`, then `auto_merge` is forced to `false`, whatever any layer says.

## `[source]`
| Key | Default | Notes |
|---|---|---|
| `type` | `github-issues` | The adapter in `skills/factory-shared/sources/<type>.md`. `jira` is work-only |
| `label` | `code-foundry-run` | Items with this label are picked up |
| `project`, `cloud_id` | n/a | Jira only (`PROJ`, `your-org.atlassian.net`) |
| `repo` | the target's `origin` | GitHub only: `owner/name` to read issues from |

## `[branch]`, `[workspace]`, `[commit]`
| Key | Default | Notes |
|---|---|---|
| `branch.pattern` | `factory/{item}-{slug}` | Keep `{item}` so the work hooks can find the ticket key |
| `workspace.mode` | `worktree` | Runs use `~/.factory/worktrees/<run-id>/<repo-name>` |
| `commit.prefix` | `none` | `hook` (the git hook adds the key), `self` (the builder adds it), or `none` |
| `commit.style` | `conventional` | `short` (plain imperative subject, ≤ 50 chars, body only if needed) or `conventional` (`type(scope): …` plus a short body) |
| `commit.co_author` | `true` | Ends each factory commit with `Co-Authored-By: <model> <noreply@anthropic.com>`, naming the model of the builder or fixer that wrote it. You stay the author |
| `commit.blocked_items` | `[]` | Items the factory won't run on, e.g. the epics your hooks block |

## `[pr]`

| Key | Default | Meaning |
|---|---|---|
| `pr.body` | `replace` (`keep` in work) | `replace`: the factory writes the whole PR body. `keep`: text other tools wrote, such as the overview a work automation sets when the PR opens, is never changed. The factory's report goes in its own section between `<!-- code-foundry:start -->` and `<!-- code-foundry:end -->`, appended below that text, and later updates replace only that section. `factory-pr-body merge` does the merge |

## `[feedback]`

| Key | Default | Meaning |
|---|---|---|
| `feedback.reply` | `draft` | `post`: `/factory address` replies in each thread. Thread replies are drafted instead if you have a pending review on the PR or the check for one fails. If a posted reply comes back `PENDING`, that one and the remaining thread replies are drafted. `draft`: replies are written to `<run dir>/feedback-replies.md` for you to post. It never resolves threads, approves or merges |

## `[approval]`
| Key | Default | Notes |
|---|---|---|
| `mode` | `risk` | `risk` lets the gates decide. `pr-review` always ends in a PR, never merges, and risk is informational only. A no-code run changes no files, so it opens no PR: its deliver stage pauses for approval in both modes |
| `plan_pause_from` | `medium` (`high` in work) | Pause after planning at or above this level |
| `ship_pause_from` | `medium` | `risk` mode: pause before opening the PR |
| `auto_merge` | `false` (`true` in personal) | `risk` mode only |
| `auto_merge_max` | `very-low` | The highest level that may auto-merge |

### Gate outcomes
| | very-low | low | medium | high |
|---|---|---|---|---|
| **plan**, `risk` mode | proceed | proceed | pause | pause |
| **plan**, `pr-review` | proceed | proceed | proceed | pause |
| **ship**, `risk` mode | auto-merge¹ | PR | pause | pause |
| **ship**, `pr-review` | PR | PR | PR | PR |

¹ Only with `auto_merge = true`, CI green, and no rise in rating since the plan. A rise always pauses in `risk` mode.

## `[ci]`
| Key | Default | Notes |
|---|---|---|
| `trigger` | `push` | `pr` opens a draft PR so PR-only CI runs (the work default) |
| `checks` | `[]` | Check names to wait on. Empty means the required checks |
| `max_fix_loops` | `5` | CI fix attempts before pausing |
| `local_command` | `""` | `{python}` is replaced by the factory's interpreter. Run from the worktree root when CI is blocked by billing or a spending limit. Passing continues the run (`ci.status = "local-passed"`, never auto-merged); failing goes to the fixer. Empty = pause, as before |
| `local_timeout_seconds` | `900` | Timeout for `local_command`; a timeout is a failure |

If CI jobs never start because recent account payments failed or a spending limit needs raising, verify doesn't send them to the fixer or use a loop. It sets `ci.status` to `blocked`, emits `ci-blocked` and pauses with reason `ci/billing`; the dashboard and approvals page show the pause. Fix billing, re-run the jobs, then `/factory resume <run> --rerun-ci`, or go on with `/factory resume <run> --approve --skip-ci` (terminal only).

## `[screenshots]`
| Key | Default | Notes |
|---|---|---|
| `paths` | `[]` | Globs of UI files, matched like `[risk]` paths (case-insensitive) |
| `command` | `""` | Shell command run from the root of the checkout being captured. It must write `*.png` into `{out}`. See the placeholders below |
| `timeout_seconds` | `300` | Per capture. On a timeout the command and every process it started are killed |

| Placeholder | Replaced by |
|---|---|
| `{python}` | The factory's interpreter, already quoted. Don't quote it again |
| `{tools}` | The run worktree, as an absolute path, for both captures. A script run from here exists in the "before" capture even if the branch added it |
| `{out}` | The absolute output dir |

The command runs in `cmd.exe` on Windows and `sh` elsewhere. Put double quotes, not single quotes, around `{tools}` and `{out}`, and use a TOML `'...'` string so you don't have to escape them.

### Screenshots in PRs
Off unless both `paths` and `command` are set. When it is off but the diff touches a file matching `paths` (or, with `paths` unset, a built-in UI extension such as `.tsx` or `.css`), ship adds a `Screenshots: not configured` item under `unverified`. The built-in extensions include `.html`, `.htm` and `.css`, so a backend repo with docs, reports or templates can get this note often; setting `paths` narrows or replaces the defaults. When a run's diff touches a file matching `paths`, ship runs `command` twice, in a throwaway worktree of `origin/<base>` (before) and in the run worktree (after), and adds a `## Screenshots` Before/After table to the PR. Example for a Playwright script:
```toml
[screenshots]
paths = ["**/*.tsx", "src/ui/**"]
command = 'npx playwright test --config e2e/shots.config.ts --output "{out}"'
```
Ship runs each capture with `factory-screenshots run --repo <checkout> --tools <run worktree> --out <dir>`, which reads the config from `--tools`, fills in the placeholders, applies the timeout and prints `{ok, reason}`. It exits 1 when the command fails or times out. You can run it by hand to try a command.

Ship publishes the reason on the PR and issue. So in the command's last output line, the checkouts, output dir, temp dir and home dir become `{repo}`, `{tools}`, `{out}`, `{temp}` and `{home}`, and the line is cut to 200 characters. Error messages on stderr get the same. Anything else in them is published as it is.

#### code-foundry's own screenshots
`repos/code-foundry.toml` uses `factory-screenshots capture --repo <checkout> --out <dir>`. It writes `dashboard.png` and `approvals.png`, rendered by that checkout's `lib/`. The pages only show a few made-up runs, created in a temporary `FACTORY_HOME`; your own runs are never read. It prints `{written}`.

It needs a local Chrome or Edge. It uses `FACTORY_BROWSER` (the path to the browser's executable) if set, then `chrome`, `google-chrome`, `chromium`, `msedge` or `microsoft-edge` on `PATH`, then the standard Chrome and Edge install paths on Windows and macOS. With no browser it exits 1, and ship records a `Screenshots: <reason>` item under `unverified`.

Ship uploads the images with `gh pr create --attach` or `gh pr edit --attach`, and `gh` rewrites the body's local paths to the uploaded links. This needs:
- `gh` 2.99.0 or later, and a repo on github.com.
- Write access to the repo, with a token from `gh auth login` or a classic personal access token.
- Images of at most 10 MB each. `gh` takes at most 50 files per command, so ship keeps at most 25 per side.

code-foundry doesn't check who can view an uploaded image from a private repo, or how long GitHub keeps it. Don't capture secrets or personal data.

A dry run captures into `<run dir>/screenshots/` and uploads nothing. An old `gh`, another host, a failed command, a timeout, no PNGs or a failed upload only adds an `unverified` item; it never pauses ship or changes risk. Earlier versions pushed images to `factory-screenshots/<run-id>` refs. `/factory clean` no longer deletes them, and deleting one by hand breaks the images in its PR. Check detection with `factory-screenshots ui --repo <worktree> --base origin/<base>`.

## `[build]` and `[guards.*]`
| Key | Notes |
|---|---|
| `build.guards` | Guard names to run on added lines, e.g. `["csharp-7.3"]` |
| `build.test_skill` | A skill the builder loads to write tests, e.g. `my-test-skill` |
| `guards.<name>.files` | Globs the guard applies to |
| `guards.<name>.rules` | `{ name, pattern }` regexes. A match on an added, non-comment line fails the build stage |

To add a guard for another language, add a `[guards."<name>"]` table and list it in `build.guards`.

## `[risk]`
| Key | Notes |
|---|---|
| `very_low_paths` | A run can only be very-low if every file matches these (docs or tests) and it's under `very_low_max_lines` |
| `medium_paths`, `high_paths` | Any match raises the level |
| `project_markers` | Files that mark a project folder, used to count projects touched |
| `size.*` | `low_max_files`/`lines`/`projects` and `medium_max_*`. Over the low limit is medium; over the medium limit is high |
| `items.escalate_types`, `items.escalate_priorities` | Type + priority → high. Priority alone → medium |

Globs use `pathlib` `full_match` and are case-insensitive. `**` matches any number of folders, including none.

## `[roles.*]`
| Role | Keys | Default agent |
|---|---|---|
| `planner` | `agent`, `model`, `effort`, `skills`, `prompts`, `extra_prompt` | `foundry-planner` |
| `builder` | same | `foundry-builder` |
| `reviewer` | `agent`, `model`, `effort`, `skills` (one parallel reviewer per skill), `code_review_level`, `max_findings`, `prompts`, `extra_prompt` | `foundry-reviewer` |
| `qa` | `agent` | `qa-review` |
| `fixer` | `agent`, `model`, `effort`, `skills`, `prompts`, `extra_prompt` | `foundry-fixer` |

`model` is passed to the Agent tool as is, e.g. `sonnet` or `opus`. `effort` is one of `low`, `medium`, `high`, `xhigh`; `max` or anything else is a config error. Unset, each falls back to the agent's frontmatter: planner opus/high, builder opus/medium, reviewer sonnet/high, fixer sonnet/medium. The `personal` profile runs the planner on opus at low effort, and the builder, reviewer and fixer on sonnet at their frontmatter effort.

A replacement agent must reply with the JSON contract in `skills/factory-shared/roles.md`.

If the `qa` agent isn't installed, QA is skipped, the run records that as unverified and it's never auto-merged. To run QA, point `roles.qa.agent` at an installed agent, e.g. `general-purpose`.

Repo-specific instructions for a role go in markdown files under `prompts/`, one per topic, so the toml stays thin and roles can share a file:

```toml
[roles.builder]
prompts = ["my-repo/conventions.md", "my-repo/testing.md"]
```

Paths are relative to `prompts/` and can't point outside it. A missing file is a config error. The files are joined, in order, ahead of any inline `extra_prompt`, and the result is the role's `extra_prompt` in `factory-config`. A later layer's `prompts` list replaces an earlier one; it doesn't add to it. Use inline `extra_prompt` for a one-line note.

## `[followups]`
| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | File out-of-scope debt the planner, reviewers and fixer report as separate source items. Dry runs never file |
| `findings_label` | `"code-foundry-findings"` | Label on items filed from plan and verify |
| `feedback_label` | `"code-foundry-pr-feedback"` | Label on PR feedback deferred to another ticket, from address |
| `max_per_run` | `5` | Most items filed per run; a non-negative integer |
| `jira_issue_type` | `"Task"` | Jira only |

Neither label may equal `source.label`, or config fails to load: filed items would be picked up as work.

## `[observability]`
| Key | Default | Notes |
|---|---|---|
| `sinks` | `["jsonl", "html"]` | `jsonl` is always written. `html` renders `~/.factory/dashboard.html`. `otel` and `artifact` are planned |

## `[insights]`
| Key | Default | Notes |
|---|---|---|
| `prices` | `{}` | Factory-wide, read from `defaults.toml` only. Per model name as usage events record it: `{ <model> = { usd_per_mtok = <rate> } }`. Used to estimate cost when an agent doesn't report one. Empty means unreported cost shows as unpriced; nothing is invented. Agents with neither tokens nor a reported cost are left out of the cost and counted separately as unmeasured |

## `[publish]`
| Key | Default | Notes |
|---|---|---|
| `artifact_url` | `""` | Factory-wide, read from `defaults.toml` only: the Code Foundry Insights artifact that `/factory publish` writes to, shared by every machine that syncs this repo. A machine's own `~/.factory/publish.json` (`factory-publish config --url`) wins over it. The machine name and kind are set only in that file. See [publishing-artifacts.md](publishing-artifacts.md) |

## Environment
| Variable | Default | Notes |
|---|---|---|
| `FACTORY_HOME` | `~/.factory` | Run state, worktrees, dashboard and installed scripts. Keep it on a local disk |
| `FACTORY_LIVE_REFRESH` | `300` | Seconds between live PR status refreshes while `factory-dashboard --serve` runs |
| `CLAUDE_SKILLS_DIR`, `CLAUDE_AGENTS_DIR` | `~/.claude/skills`, `~/.claude/agents` | Where `sync.sh` installs |
| `FACTORY_BROWSER` | a Chrome or Edge on `PATH` or in a standard install location | Path to the browser's executable for `factory-screenshots capture` |

Follow-up title claims under `FACTORY_HOME` are files created with `O_CREAT|O_EXCL`. That's atomic on local NTFS, ext4 and APFS, but some network filesystems, such as old NFS, don't guarantee it. There, two runs could both claim one title and file the same follow-up.
