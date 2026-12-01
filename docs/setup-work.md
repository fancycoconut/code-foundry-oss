# Setting up the factory for work

Work setup: Jira tickets, your team's CI, and human review of every change. For personal projects, see [setup.md](setup.md).

**How it behaves at work:** every run that changes code ends in an **open PR for human review**. Nothing is auto-approved or merged, and no repo setting can change that. The risk rating is shown to reviewers in the PR. A high-risk plan also stops after planning so you can approve it before any code is written.

## 1. Prerequisites

| Need | Why | Check |
|---|---|---|
| Python ≥ 3.13 | Runs the scripts (stdlib only) | `python3 --version` |
| GitHub CLI, signed in to your org | Push, PRs, reading CI checks | `gh auth status` |
| An `atlassian` MCP server | Reads tickets and comments on them | `/mcp` in Claude Code shows `atlassian` connected |
| Skills | The ones your config lists in `roles.*.skills`, e.g. `code-style` and `pr-review` | `ls ~/.claude/skills` |
| A git hook | Adds the ticket key to every commit, read from the branch name | `git config --get core.hooksPath` |

Optional: a `jira-ticket` skill with your Jira field IDs and conventions, and the `qa-review` agent for the QA role. If `qa-review` isn't installed, QA is skipped. To run QA, point `roles.qa.agent` at an installed agent, e.g. `general-purpose`.

No git hook? Set `commit.prefix = "self"` to have the builder add the key, or `"none"`.

## 2. Install the factory

From your clone of this repo (on Windows, see [setup.md](setup.md#windows) first):

```bash
./sync.sh --dry-run   # preview
./sync.sh
```

Start a new Claude Code session so it picks up the `factory` skills.

## 3. Configure your repo

Set your Jira project and site in `profiles/work.toml`, or per repo. Add `repos/<repo-name>.toml`, using the name from the git remote rather than the local folder:

```toml
profile = "work"

[source]
project = "PROJ"
cloud_id = "your-org.atlassian.net"

[build]
guards = ["csharp-7.3"]          # optional syntax guard
test_skill = "my-test-skill"     # optional

[roles.builder]
prompts = ["my-repo/conventions.md"]   # a file under prompts/
```

Without an entry (or a `.factory.toml` in the repo), a repo gets the **`personal`** profile, which can auto-merge very-low-risk changes. So confirm what each work repo resolves to before running it:

```bash
~/.factory/bin/factory-config --repo ~/code/my-repo profile    # "work"
~/.factory/bin/factory-config --repo ~/code/my-repo approval   # mode "pr-review", auto_merge false
```

## 4. CI

The factory never adds, edits or dispatches workflows. It opens a **draft PR** so the repo's normal PR checks run (`ci.trigger = "pr"`), then reads the results with `gh`.

If CI fails and the logs can't be read, the run **pauses** with the build link. Then do one of these:
- Paste the log into the conversation.
- Push a fix yourself and run `/factory resume <run-id> --rerun-ci`.
- Go on without green CI: `/factory resume <run-id> --approve --skip-ci`. The PR says CI was skipped. The override only covers the commits verify had, so later feedback fixes are watched again.

## 5. Label a ticket

1. Add the label `code-foundry-run` (or your `source.label`).
2. Put the acceptance criteria under an **Acceptance criteria** heading in the description. QA checks the change against them.

List any epics your hooks block commits on in `commit.blocked_items`.

## 6. First run: dry run

From the repo, in Claude Code:

```
/factory run PROJ-123 --dry-run
```

All the stages run, but nothing is pushed, no PR is opened and the ticket isn't commented on. Check the results:

```
/factory status <run-id>
/factory dashboard            # static snapshot
/factory dashboard --serve    # live page: approvals, PR/CI status, feedback replies
```

Check that each commit subject starts with the ticket key, that the plan's touchpoints are complete, and what the PR body would say (`~/.factory/runs/<run-id>/pr-body.md`).

## 7. Real run

```
/factory run PROJ-123      # or /factory next to choose from your labelled tickets
```

1. Intake comments on the ticket and creates `proj-123-<slug>` in a worktree at `~/.factory/worktrees/<run-id>/<repo-name>`. Your own checkout is never touched.
2. A **high-risk** plan pauses. Review it, then approve with `/factory resume <run-id> --approve`, or on the approvals page, which also takes answers to the plan's open questions.
3. Verify opens a draft PR, waits for CI and fixes failures, up to 5 loops. Then the reviewers and QA run.
4. Ship marks the PR **ready for review** and comments the PR link on the ticket.
5. A human reviews and merges it. The factory never does.

When reviewers comment, run `/factory address <run-id | PR#>`, or `/loop 30m /factory address --all-open` to poll. With the work profile, replies are **drafted, never posted**: post them yourself from the live dashboard or `~/.factory/runs/<run-id>/feedback-replies.md`. After the PR is merged, run `/factory clean` to remove the worktree.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Commits have no ticket key | Check that the branch name has the key, that your hook is active in the worktree, and that the worktree folder is named after the repo |
| No checks appear on the draft PR | Wait a few minutes. If they still don't appear, the run lists "no CI run was triggered" |
| Jira calls fail | Reconnect the atlassian MCP with `/mcp` |
| Skills don't appear | Re-run `./sync.sh` and start a new session |

See [setup.md](setup.md#troubleshooting) for install problems. Run state is plain JSON, in `~/.factory/runs/<run-id>/state.json` and `events.jsonl`.
