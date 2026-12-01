# Code Foundry

A software factory for Claude Code. It picks up a labelled ticket or issue and takes it through **intake → plan → build → verify → ship**. Each stage is a resumable run with its own state. Code is verified by the target repo's real CI, and a deterministic risk gate decides what needs a human. An item that needs no code change goes **intake → plan → deliver** instead.

```
/factory next                 # take the next labelled item for this repo
/factory run PROJ-123         # run a specific ticket / issue (#12)
/factory run PROJ-123 --dry-run
/factory status [run-id]
/factory resume <run-id> --approve
/factory dashboard
/factory improve [--repo-name <name>]   # tuning suggestions from past runs
```

**New here?** Start with [docs/setup-work.md](docs/setup-work.md) for work, or [docs/setup.md](docs/setup.md) for personal projects. Every setting is listed in [docs/configuration.md](docs/configuration.md). For the current structure see [CLAUDE.md](CLAUDE.md) and the [skills/](skills/) tree.

## How a run works
| Stage | What happens | Role agent |
|---|---|---|
| intake | Fetches the item from the source, creates the run state, and adds a worktree and branch `factory/<item>-<slug>` | n/a |
| plan | Plan plus touchpoint checklist (DI, config, flags, auth chain, migrations, placeholders), then the **plan gate** | `foundry-planner` |
| build | Implements the plan with tests, applies the commit-prefix rules, runs **syntax guards** (e.g. C# 7.3) | `foundry-builder`, `foundry-fixer` |
| verify | Pushes, waits on the repo's **own CI**, fixes failures up to 5 loops, then runs parallel reviewers and QA against the acceptance criteria | `foundry-reviewer` ×N, `qa-review`, `foundry-fixer` |
| ship | Rates the real diff, applies the **ship gate**, opens a PR with risk, verification and "not verified" sections, and updates the source | n/a |
| deliver (no-code runs only) | Instead of build, verify and ship, for an item that needs no file change: **always pauses** for you to read, edit and approve the result, then posts exactly that as a comment. A GitHub issue is closed if you leave "Close the issue too" ticked (off for a partial result). Jira tickets are never transitioned | n/a |
| feedback (`/factory address`) | After review: triages unresolved PR comments, fixes the actionable ones, re-runs guards and CI, and replies (posted, or drafted for work PRs). Never resolves threads or merges | `foundry-fixer` |

State is kept in `~/.factory/runs/<run-id>/` as `state.json` plus `events.jsonl`. Worktrees are kept in `~/.factory/worktrees/<run-id>/<repo-name>`, so your own checkout is never touched.

## Profiles
| | `work` | `personal` |
|---|---|---|
| Source | Jira, label `code-foundry-run` | GitHub issues, label `code-foundry-run` |
| Approval | `pr-review`: risk is shown to reviewers only. Every code change ends in a PR for human review. High-risk plans pause before build | `risk`: very-low runs auto-merge, low runs open a PR, medium and high runs pause |
| Merge | **Never.** `auto_merge` is forced off in code, and no repo file can turn it on | Auto-merge only when very low risk, CI is green and the run wasn't escalated |
| CI | Your team's CI. The factory triggers it with a draft PR and reads the results | Existing CI. Copy in `templates/ci/` if the repo has none |
| Screenshots | Optional: `[screenshots]` adds before/after UI screenshots to PRs (see docs) | Same |
| Commit prefix | `hook`: your `prepare-commit-msg` hook adds the ticket key from the branch name | `none` |

Config precedence is `defaults.toml` < `profiles/<p>.toml` < `repos/<repo>.toml` < `<repo>/.factory.toml`. The in-repo file is optional, so nothing needs committing to a work repo. A repo with no `repos/` entry gets the `personal` profile. Check what applies to a repo with `factory-config --repo <path>`. The full reference is in [docs/configuration.md](docs/configuration.md).

### Overriding role agents
```toml
# repos/<repo>.toml
[roles.builder]
agent = "my-dotnet-builder"     # any agent name
model = "opus"
skills = ["code-style", "my-test-skill"]
extra_prompt = "C# 7.3 only"

[roles.reviewer]
skills = ["code-review", "pr-review", "public-api-review"]
```
Agents only need to honour the output contracts in `skills/factory-shared/roles.md`.

## Risk rating
`factory-risk` is deterministic. It rates `very-low | low | medium | high` from:
- **code areas**: path globs per profile, e.g. auth, payments, migrations and DI modules count as high
- **size**: number of files, lines and projects
- **item type and priority**: e.g. a Critical Bug or Support ticket counts as high

The gate runs at plan time on the predicted files, and at ship time on the real diff. In personal mode, a rating that rises between the two sends the run back to you.

## Observability
`events.jsonl` is always written. Sinks are set in `[observability] sinks`:
- `html` (default): `~/.factory/dashboard.html`, showing runs, stage, risk, CI loops, PR and elapsed time
  - A shipped run is **in review** while its PR is open, and only becomes **done** once the PR is merged or closed (or straight away for an auto-merge, a delivered no-code run or a dry run).
  - **Action** flags paused gates, failures, limited runs, and in-review runs whose PR has red CI, unresolved comments or changes requested. **Ready to clean** flags runs whose PR is merged or closed, and delivered no-code runs.
  - A run is **limited** when a role agent hit a usage, budget or rate limit. Its flag shows the kind and when the limit resets (if the error said), the **Limited** tile counts them, and the next step is `/factory resume <run>`. See [Limits and interruptions](#limits-and-interruptions).
  - The live page (`factory-dashboard --serve`) refreshes each open PR's state, checks, review decision and unresolved threads from GitHub every 5 minutes (`FACTORY_LIVE_REFRESH` seconds). It only reads from GitHub. It can also send a browser notification when a run newly needs you. `factory-dashboard --refresh` does one refresh for the static file.
  - The Runs table shows every run that needs you plus the 100 most recent others, with a footer counting the hidden ones. The tiles still count every run. Use `factory-dashboard --all` (or `/runs?all=1` on the live page) to list them all.
  - **Insights** tiles show median lead time, plan→ship escalations and estimated cost, and each run's details have an Insights section (time per stage, gate waits, time limited and limit hits by kind, agent usage). Metrics are at version 2, which added `limited_seconds` and `limit_hits`; older snapshots are recomputed from events. `factory-insights` (or `/factory insights`) prints the same as JSON. Tokens and tool uses come from a `usage` event after each agent; cost is only shown when an agent reports it or `[insights] prices` is set. Dry runs are left out.
  - **Improve**: `factory-improve` (or `/factory improve`) applies fixed thresholds to the same metrics and suggests tuning per repo: a `repos/<repo>.toml` key, a `prompts/<repo>/` topic file for a role, or missing `[insights] prices`. Evidence is counts and run ids only. Nothing changes until you pick a suggestion, and merge settings (`approval.mode`, `auto_merge*`) are never suggested.
  - Each run's details show its live PR status, feedback rounds with drafted replies to copy, a timeline grouped by stage, and whether its worktree is safe to clean.
- **Code Foundry Insights** (`/factory publish`): a private claude.ai artifact that brings together the runs from every machine that publishes to it, with trends over time (machines in different claude.ai organizations may each need their own). It has no live status. See [docs/publishing-artifacts.md](docs/publishing-artifacts.md).
- `otel` and `artifact`: planned. They're accepted in config but only logged for now

## Limits and interruptions
The coordinator and its role agents share one account's usage limit. When a role agent hits a usage, budget or rate limit, the coordinator records it with `factory-state limit`, marks the run **limited**, and stops instead of retrying or failing the stage. Resume it with `/factory resume <run>` once the limit resets; no `--approve` is needed.

- **Auto-resume:** when the error says exactly when the limit resets, the factory offers once to resume the run in the same Claude Code session a couple of minutes after it. It only schedules that after your explicit yes, and the wakeup only fires while that session stays open. Nothing is scheduled with the OS, and the approvals page can't resume a limited run.
- **Interrupted runs:** the same limit can stop the coordinator before it records anything, leaving a run `running`. `/factory resume <run>` shows the last event time, asks you to confirm no other session is driving it, and asks whether a limit caused it. Then it records a `limited` or `interrupted` event and re-runs the stage.
- Time spent limited is left out of working time per stage and reported as `limited_seconds`.

## Install
```
./sync.sh --dry-run   # preview
./sync.sh             # skills → ~/.claude/skills, agents → ~/.claude/agents, scripts → ~/.factory/bin
```
Requires Python ≥ 3.13 (stdlib only), `git` and `gh`. Setup guides, covering prerequisites, repo config, CI, labelling, a first dry run and troubleshooting:
- **Work:** [docs/setup-work.md](docs/setup-work.md)
- **Personal projects:** [docs/setup.md](docs/setup.md)
- **Publishing runs from several machines to one artifact:** [docs/publishing-artifacts.md](docs/publishing-artifacts.md)

## Repo layout
| Path | What |
|---|---|
| `skills/factory*/` | `factory/` is the skill: the router, its `commands/` and the `stages/` files it reads. `factory-shared/` holds the conventions, role contracts and source adapters |
| `agents/` | Default role agents (`foundry-planner`, `-builder`, `-reviewer`, `-fixer`) |
| `lib/foundry/`, `bin/` | Config, state, events, risk, guards, PR feedback and dashboard (Python stdlib) and their CLI shims |
| `defaults.toml`, `profiles/`, `repos/` | Layered config |
| `prompts/` | Repo-specific role instructions in markdown, one file per topic, listed by a role's `prompts` key |
| `templates/ci/` | Optional starter workflow for personal repos without CI |
| `docs/` | Setup and configuration guides |
| `tests/` | Unit tests (`python3 -m unittest`) |

## Develop
```
cd tests && python3 -m unittest
```

## Adding a source
Copy `skills/factory-shared/sources/github-issues.md` to `sources/<type>.md` and implement `list`, `get`, `claim` and `update`. Then set `source.type`.

## License
[MIT](LICENSE)
