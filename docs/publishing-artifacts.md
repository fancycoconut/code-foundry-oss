# Publishing to Code Foundry Insights

`/factory publish` sends the runs on this machine to **Code Foundry Insights**, a private artifact on claude.ai. Publish from each machine you run the factory on and one page shows them all together, as long as they can all write to it. Machines in [different organizations](#a-different-organization) may each need their own artifact.

## What it shows

- The same tiles, run table and run details as the local dashboard, plus a machine filter and a badge on each row (🏠 personal or 💼 work).
- **Trends** for the last 8 weeks: runs finished, median lead time and estimated cost per week, with one line per machine.
- When each machine last published a change.

It doesn't show live status. PR state, CI and review comments are what the factory last saved when you published. It has no approvals tab and sends no notifications. For those, use `factory-dashboard --serve` on the machine itself.

Everything the local dashboard shows goes into the artifact, work tickets included (titles, Jira links, PR links, review summaries). The artifact is private to you and the accounts you share it with.

## How the data is stored

The page reads from the artifact's database:

| Documents | Written by | Holds |
|---|---|---|
| `runs/<machine>--<run-id>` | that machine | one run: status, stage, risk, CI, PR, plan, timeline, feedback, metrics |
| `machines/<machine>` | that machine | its name, kind (personal or work), run count and when it last published a change |

Each machine writes only its own documents, so publishing from one never overwrites another. A publish skips runs that haven't changed since the [last recorded publish](#how-publishing-works). A run the machine no longer has is never deleted; it's marked `missing_locally` and kept as history. Runs whose worktree you've cleaned stay too. The tiles and trends always count them. The table leaves them out, saying how many it's hiding, until you tick **Show cleaned runs**.

The database holds up to 25,000 documents, which is far more runs than the factory will make.

## How publishing works

Claude publishes with the `claude-artifacts` MCP tools. This replaces the earlier rule that publish needs the `ArtifactData` tool: the changed documents now pass through the model.

- **Publish record.** `~/.factory/publish/record.json` holds a content hash and version for each document written, plus the machine document's publish time. It's only updated after a write succeeds.
- **Drift check.** Before writing, Claude reads this machine's document. If there's no record, or the version or publish time differs, it rebuilds the record from the database, and says first that this machine's documents will pass through the model. Only ids, versions and times are saved from what it reads. A run whose `updated_at` still matches is taken as current and isn't sent again; any other document is. So a derived field that changed without `updated_at` (such as whether the worktree was cleaned) stays stale in the database until the run changes again.
- **Size cap.** Above 60 KB in total, Claude shows the size and asks before writing. Each write call carries at most 50 documents and about 60 KB.
- **Write access.** Claude checks it with `db_rules_get`, which is refused for anyone but the artifact's editors.

Not yet verified: `db_rules_get` was tested as the owner and with the `view`, `interact` and `admin` test roles, not with a real second Editor account. If a write is refused for permissions, publish stops and says so. The tool only republishes a page for the account that owns it, so an Editor on another account publishes its data and leaves the page to the owner. Republishing the page of a shared artifact follows the tool's documentation but is untested.

## First publish (the account that owns it)

1. On your first machine, in Claude Code, run:
   ```
   /factory publish --setup
   ```
   Choose a machine name (the hostname by default) and whether it's `personal` or `work`. They're saved in `~/.factory/publish.json`.
2. Choose **create a new artifact**. Claude publishes the page, saves its link and writes this machine's runs.
3. Optional: put the link in `defaults.toml` so every machine that syncs this repo already knows it:
   ```toml
   [publish]
   artifact_url = "https://claude.ai/artifact/..."
   ```

## Adding another machine

Artifacts belong to a claude.ai account, not a GitHub one. If your other machine signs in to Claude with a different account in the **same organization**:

1. On the artifact, open **Share** and add that account as **Editor**. Viewers and Commenters can read the page but can't publish to it.
2. On the other machine, run `/factory publish --setup`, choose **join an existing artifact** and paste the link. If `artifact_url` is in `defaults.toml`, it's picked up automatically.

If both machines use the same claude.ai account in the same organization, skip step 1.

### A different organization

Sharing one artifact across claude.ai organizations, for example between a personal and a work account, may not work. Editor access covers the page, but the organization that owns the artifact may not let invited editors use its database from Claude Code. The publish then fails at the database, for example with "no such artifact, collection or document", and sharing the page again doesn't help. The same error can mean the database is still empty, so first check that the owner's machine has published.

If it still fails, give each organization its own artifact. You get one page per organization, with no combined view.

1. On the other machine, delete the `url` and `page_sha` entries from `~/.factory/publish.json`, if they're there. Keep the file valid JSON.
2. Make sure `artifact_url` in `defaults.toml` is empty on that machine. Otherwise it's used again.
3. Run `/factory publish --setup` and choose **create a new artifact**.

A machine publishes to one artifact at a time. Before publishing work runs to an artifact outside your work organization, check that your employer allows it: `--kind work` only labels the machine and doesn't filter anything.

## Day to day

Run `/factory publish` whenever you want the page to catch up, for example after a run ships. It's quick when little has changed: only changed runs are written.

These settings live in `~/.factory/publish.json`:

| Command | Does |
|---|---|
| `factory-publish status` | Shows the machine name, kind, artifact link, and whether the page needs republishing |
| `factory-publish config --machine <name>` | Renames this machine. Publish again afterwards; the old name's runs stay under the old name |
| `factory-publish config --kind work` | Shows 💼 for this machine |
| `factory-publish config --url <link>` | Points this machine at a different artifact |

## Removing a machine

Ask Claude to delete that machine's documents from the artifact: everything in `runs` and `machines` whose `machine` is that name. Nothing on the machine itself changes.

## Troubleshooting

- **"This account isn't a writer"**: the artifact hasn't been shared with this claude.ai account as Editor. Ask the owner (you, on the other account) to share it.
- **The database read or write fails** ("no such artifact, collection or document"): check the link and that this account has Editor access. If the artifact belongs to another organization, see [A different organization](#a-different-organization).
- **The `claude-artifacts` tools aren't available**: publish stops without changing anything. See [How publishing works](#how-publishing-works).
- **No link set**: run `/factory publish --setup`, or set `[publish] artifact_url` in `defaults.toml`.
- **A machine looks stale**: its card shows when it last published a change. Run `/factory publish` on it. If nothing has changed, nothing is written and the time stays as it was.
- **A batch was refused because a document changed**: another publish from the same machine ran at the same time. The skill rebuilds its record from the database and tries once more. Run it again if it still fails.
- **"Sign in to claude.ai…" on the page**: you're signed out, or viewing with an account the page isn't shared with.
