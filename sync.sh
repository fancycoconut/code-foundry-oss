#!/usr/bin/env bash
# Install code-foundry: skills -> ~/.claude/skills, agents -> ~/.claude/agents, scripts -> ~/.factory/bin.
# Only the scripts are symlinks back to this repo. Skills and agents are copies, so re-run this after editing them.
#
# Only touches what this repo owns (factory*/ skills, foundry-*.md agents, factory-* scripts),
# including removing the skills it has retired.
# The version record is written after the skills and agents are installed, and covers skills/ and agents/.
# Usage: sync.sh [-n|--dry-run]
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SOURCE_DIR
# Stage skills that are now files in skills/factory/stages/. A fixed list, so nothing else is ever removed.
readonly RETIRED_SKILLS=(factory-intake factory-plan factory-build factory-verify factory-ship factory-address)
SKILLS_DEST="${CLAUDE_SKILLS_DIR:-$HOME/.claude/skills}"
AGENTS_DEST="${CLAUDE_AGENTS_DIR:-$HOME/.claude/agents}"
BIN_DEST="${FACTORY_HOME:-$HOME/.factory}/bin"

dry_run=0
staging_dir=""

die() { echo "$(basename "$0"): $*" >&2; exit 1; }

case "${1:-}" in
  -n|--dry-run) dry_run=1 ;;
  "") ;;
  *) echo "usage: $(basename "$0") [-n|--dry-run]" >&2; exit 2 ;;
esac

run() { if [ "$dry_run" = 1 ]; then echo "  would: $*"; else "$@"; fi; }

# On Windows (Git Bash / MSYS2 / Cygwin) `ln -s` silently copies unless native symlinks are asked for.
# A copied script resolves ../lib from ~/.factory/bin and fails with "No module named 'foundry'".
enable_native_symlinks() {
  case "$(uname -s)" in
    MINGW*|MSYS*) export MSYS="${MSYS:+$MSYS }winsymlinks:nativestrict" ;;
    CYGWIN*) export CYGWIN="${CYGWIN:+$CYGWIN }winsymlinks:nativestrict" ;;
  esac
}

# Make one throwaway link in $BIN_DEST and check it really is a symlink before installing anything.
check_symlinks_work() {
  local probe="$BIN_DEST/.sync-symlink-probe"
  rm -f -- "$probe"
  ln -s "$SOURCE_DIR/sync.sh" "$probe" 2>/dev/null || true
  if [ -L "$probe" ]; then rm -f -- "$probe"; return 0; fi
  rm -f -- "$probe"
  die "cannot create symlinks in $BIN_DEST. On Windows, turn on Developer Mode (Settings > System > For developers) or run as administrator, then re-run"
}

discard_staging() {
  if [ -n "$staging_dir" ]; then rm -rf -- "$staging_dir"; fi
  staging_dir=""
}
trap discard_staging EXIT INT TERM

# The repo commit the installed skills and agents came from, marked dirty when either has uncommitted changes.
source_version() {
  local head changes
  if head="$(git -C "$SOURCE_DIR" rev-parse HEAD 2>/dev/null)" &&
     changes="$(git -C "$SOURCE_DIR" status --porcelain -- skills agents 2>/dev/null)"; then
    echo "$head${changes:+-dirty}"
  else
    echo unknown
  fi
}

write_source_version() {
  local target="$SKILLS_DEST/.factory-source-version"
  staging_dir="$target.sync-tmp"
  source_version > "$staging_dir"
  mv -f -- "$staging_dir" "$target"; staging_dir=""
  echo "  version $(cat "$target")"
}

for dest in "$SKILLS_DEST" "$AGENTS_DEST" "$BIN_DEST"; do
  [ -n "${dest%/}" ] || die "refusing: empty destination"
  case "$dest/" in "$SOURCE_DIR"/*) die "refusing: $dest is inside the source repo" ;; esac
done

command -v python3 >/dev/null || die "python3 is required"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))' || die "python3 >= 3.13 is required (pathlib full_match)"

# Never install a broken factory: run the test suite first, and stop if anything fails.
echo "running tests..."
if ! test_output="$(cd "$SOURCE_DIR/tests" && python3 -m unittest 2>&1)"; then
  echo "$test_output" >&2
  die "tests failed, nothing synced"
fi
echo "  $(echo "$test_output" | grep -E '^Ran ' || echo 'tests passed')"

run mkdir -p "$SKILLS_DEST" "$AGENTS_DEST" "$BIN_DEST"

enable_native_symlinks
[ "$dry_run" = 1 ] || check_symlinks_work

echo "skills -> $SKILLS_DEST"
for skill in "$SOURCE_DIR"/skills/factory*/; do
  name="$(basename "$skill")"
  target="$SKILLS_DEST/$name"
  [ -e "$target" ] && [ ! -d "$target" ] && { echo "  blocked $name (not a directory)" >&2; continue; }
  if [ "$dry_run" = 0 ]; then
    # Copy beside the target, then swap: a skill is never missing if the script dies midway.
    staging_dir="$SKILLS_DEST/.$name.sync-tmp"
    rm -rf -- "$staging_dir"; mkdir -p "$staging_dir"
    cp -R "$skill." "$staging_dir/"
    rm -rf -- "$target"; mv -- "$staging_dir" "$target"; staging_dir=""
  fi
  echo "  $name"
done

for name in "${RETIRED_SKILLS[@]}"; do
  target="$SKILLS_DEST/$name"
  [ -d "$SOURCE_DIR/skills/$name" ] && continue
  [ -d "$target" ] || [ -L "$target" ] || continue
  # No trailing slash: a symlinked skill loses only the link, never what it points to.
  run rm -rf -- "$target"
  [ "$dry_run" = 1 ] || echo "  removed $name"
done

echo "agents -> $AGENTS_DEST"
for agent in "$SOURCE_DIR"/agents/foundry-*.md; do
  run cp "$agent" "$AGENTS_DEST/"
  echo "  $(basename "$agent")"
done
[ "$dry_run" = 1 ] || write_source_version

echo "scripts -> $BIN_DEST"
for script in "$SOURCE_DIR"/bin/factory-*; do
  run ln -sfn "$script" "$BIN_DEST/$(basename "$script")"
  echo "  $(basename "$script")"
done

# qa role defaults to a qa-review agent, which this repo doesn't ship; warn rather than fail if it's absent.
[ -f "$AGENTS_DEST/qa-review.md" ] || echo "note: qa-review agent not installed; QA is skipped unless you install it or set roles.qa.agent" >&2

[ "$dry_run" = 1 ] && echo "DRY RUN, nothing changed"
exit 0
