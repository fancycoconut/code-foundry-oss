# Setting up the factory for personal projects

Personal setup: GitHub issues, your own CI, and risk-based approval. For work, see [setup-work.md](setup-work.md).

**How it behaves on personal repos:** the deterministic risk rating decides what happens.

| Risk | What happens |
|---|---|
| very low (docs or tests only, small) | PR opened and **auto-merged** once CI passes |
| low | PR opened and left for you to merge |
| medium / high | The run pauses for your approval, after the plan and again before the PR |

If the rating rises between planning and shipping, the run always pauses.

## 1. Prerequisites

| Need | Why | Check |
|---|---|---|
| Python ≥ 3.13 | Runs the scripts (stdlib only) | `python3 --version` |
| git | Worktrees, branches, diffs | `git --version` |
| GitHub CLI, signed in | Issues, push, PRs, CI checks, merging | `gh auth status` |
| Claude Code | Runs the skills and agents | `claude --version` |

Optional: the `code-style` skill (used by every role) and the `qa-review` agent. If `qa-review` isn't installed, QA is skipped, and such a run is never auto-merged. To run QA, point `roles.qa.agent` at an installed agent, e.g. `general-purpose` (see step 3).

### Windows

Run every shell command in this guide in **Git Bash**, not PowerShell or cmd. Before installing:

1. **Allow symlinks.** Turn on *Developer Mode* in Windows Settings, or run the install from an elevated Git Bash.
2. **Install the GitHub CLI** if you don't have it: `winget install --id GitHub.cli`. Then open a new terminal and run `gh auth login`.
3. **Provide `python3`.** The scripts call `python3`, which on Windows is often only the Microsoft Store placeholder ("Python was not found"). If `python3 --version` doesn't print 3.13 or later, install Python 3.13 or later, then create a wrapper in `~/bin`:

   ```bash
   PY="$(cygpath -u "$(py -3 -c 'import sys; print(sys.executable)' | tr -d '\r')")"
   mkdir -p ~/bin
   printf '#!/bin/sh\nPYTHONUTF8=1 exec "%s" "$@"\n' "$PY" > ~/bin/python3
   chmod +x ~/bin/python3
   ```

   Open a new Git Bash window so that `~/bin` is on your `PATH`, then check `python3 --version` again. The wrapper points at one Python install, so re-run these commands if you upgrade or move Python.

   `PYTHONUTF8=1` is required. Without it, Python may default to the cp1252 encoding, and writing the dashboard fails with `UnicodeEncodeError` (the tests fail too, so `sync.sh` installs nothing). If your `python3` already works and you didn't create the wrapper, set `PYTHONUTF8=1` as a user environment variable.

## 2. Install

From your clone of this repo:

```bash
cd ~/Development/code-foundry
./sync.sh --dry-run   # preview
./sync.sh
```

On Windows, add `MSYS=winsymlinks:nativestrict` to the install command:

```bash
MSYS=winsymlinks:nativestrict ./sync.sh
```

Without it, Git Bash may copy the scripts instead of linking them, and the copies can't find `lib/`. With it, the install fails if a symlink can't be created. Use it every time you re-run `sync.sh`. To check the result, `ls -l ~/.factory/bin` should show each script with `->` pointing into this repo.

This installs:
- `skills/factory*` into `~/.claude/skills/`
- `agents/foundry-*.md` into `~/.claude/agents/`
- `bin/factory-*` into `~/.factory/bin/` as **symlinks**, so script changes take effect without re-syncing

It also removes the retired stage skills (`factory-<stage>`) that earlier versions installed in `~/.claude/skills/`. The stages are now files inside the `factory` skill.

Re-run `./sync.sh` after changing a skill or agent, then start a new Claude Code session. Because the scripts are symlinks, re-run it if you move this repo.

## 3. Repo config (usually none)

Any repo without an entry gets the `personal` profile automatically. Check it:

```bash
~/.factory/bin/factory-config --repo ~/code/my-project profile    # "personal"
~/.factory/bin/factory-config --repo ~/code/my-project approval
```

To change settings for a repo, add `repos/<repo-name>.toml` here, using the name from the git remote. Or commit a `.factory.toml` in the repo itself. Examples:

```toml
[approval]
auto_merge = false             # always leave PRs for you to merge

[build]
test_skill = "my-test-skill"

[roles.qa]
agent = "general-purpose"      # runs QA without qa-review
```

Every setting is in [configuration.md](configuration.md).

## 4. CI

The factory verifies with the repo's own GitHub Actions. It pushes the branch and waits on the run (`ci.trigger = "push"`, the default).

- **The repo already has CI that runs on branch pushes:** nothing to do.
- **CI only runs on PRs:** set `ci.trigger = "pr"`, and the factory will open a draft PR first.
- **No CI:** copy `templates/ci/build-test.yml` to `.github/workflows/` in the repo, replace the build and test commands, and commit it yourself. Without CI, every run lists "no CI run was triggered" under *Not verified*, and **auto-merge can't happen**, because it needs a green run.

For auto-merge, either turn on *Allow auto-merge* in the repo's GitHub settings, or let the factory wait for green checks and merge itself.

## 5. Label an issue

```bash
gh label create code-foundry-run --repo <owner>/<repo>    # once per repo
gh issue edit <n> --add-label code-foundry-run
```

Put the acceptance criteria under an **Acceptance criteria** heading in the issue body, as checkboxes or bullets.

## 6. First run: dry run

From the repo, in Claude Code:

```
/factory run #12 --dry-run
```

Every stage runs, but nothing is pushed, opened, merged or commented. Check the results:

```
/factory status <run-id>
/factory dashboard
```

The PR body that would have been posted is in `~/.factory/runs/<run-id>/pr-body.md`. The gate decision shows what *would* have happened: auto-merge, PR or pause.

## 7. Real run

```
/factory run #12      # or /factory next
```

When a run pauses, review it and continue with `/factory resume <run-id> --approve`. An approved run opens a PR but is never auto-merged. The PR body includes `Closes #12`. After merging, run `/factory clean` to remove the worktree.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `python3 >= 3.13 is required` | macOS: `brew upgrade python`. Windows: set up the `python3` wrapper (step 1) |
| "Python was not found" (Windows) | `python3` is the Microsoft Store placeholder. Set up the wrapper (step 1) |
| `UnicodeEncodeError: 'charmap' codec` (Windows) | UTF-8 mode is off. Set `PYTHONUTF8=1` (step 1) |
| `ln: failed to create symbolic link` (Windows) | Turn on Developer Mode, or use an elevated Git Bash (step 1) |
| Installed scripts fail with `No module named 'foundry'` | The scripts were copied, not linked, or the repo moved. Re-run the install (step 2) |
| `unknown profile 'x'` | `profile =` names a file that doesn't exist in `profiles/` |
| "no CI run was triggered" | The repo has no workflow for branch pushes. Add one (step 4) or set `ci.trigger = "pr"` |
| A very-low run opened a PR but didn't merge | `auto_merge` is off, CI wasn't green, or the rating rose after planning. See `/factory status <run-id>` |
| `/factory next` finds nothing | Issues aren't labelled `code-foundry-run`, or they already have an active run or a posted result (rerun one with `/factory run <id>`) |
| Skills don't appear | Re-run `./sync.sh` and start a new session |
| The Runs table hides older runs | It shows runs that need you plus the 100 most recent. Run `~/.factory/bin/factory-dashboard --all`, or open `/runs?all=1` on the live page |
| The dashboard is stale | Run `~/.factory/bin/factory-dashboard --refresh`, or use the live page (`/factory dashboard --serve`) |

Run state is plain JSON, in `~/.factory/runs/<run-id>/state.json` and `events.jsonl`.
