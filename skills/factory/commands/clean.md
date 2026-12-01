## clean
1. First runs `factory-dashboard --refresh`, which moves `in-review` runs whose PR is merged or closed to `done`.
2. Then lists the worktrees of `done` runs (PR merged or closed, a delivered no-code run, or a dry run) and removes them after you confirm (`git -C <origin_repo> worktree remove <worktree>`). If the path still exists with no `.git` (a leftover, mostly on Windows where an open handle blocks the delete), `factory-worktree tidy <worktree>` deletes it and its empty `~/.factory/worktrees/<run-id>/` parent, and refuses any path outside `~/.factory/worktrees/`. `done` runs whose worktree is already such a leftover (no `.git`, so `has_worktree` is false and the tile hides them) are listed separately as "leftover directory" and tidied after the same confirmation.
3. Run `git -C <origin_repo> worktree prune` once at the end.

Leaves remote refs alone, including any `factory-screenshots/<run-id>` refs pushed by earlier runs.

Never offers an `in-review` run: `/factory address` still needs its worktree. Lists those as kept. The dashboard's **Ready to clean** tile shows the same runs.
