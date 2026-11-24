#!/usr/bin/env bash
# render_operator.sh DEST ANALYSTS_BIN ANALYSTS_HOME [--force]
# Creates the Operator workspace in DEST: CLAUDE.md, README.md, .mcp.json
# (from the template), .claude/settings.json (agents/operator-settings.json,
# the canonical copy) and the symlink .claude/skills/operator -> the skill.
# Idempotent. An existing file that differs is shown as a diff and the run
# refuses (exit 1, nothing written) unless --force.
set -eu
usage() { echo "usage: render_operator.sh DEST ANALYSTS_BIN ANALYSTS_HOME [--force]" >&2; exit 2; }
FORCE=0; ARGS=()
for a in "$@"; do
  if [ "$a" = "--force" ]; then FORCE=1; else ARGS+=("$a"); fi
done
[ "${#ARGS[@]}" -eq 3 ] || usage
DEST="${ARGS[0]}"; BIN="${ARGS[1]}"; AHOME="${ARGS[2]}"
case "$BIN$AHOME" in
  *'"'*|*'\'*|*'@@'*) echo "render_operator: paths must not contain a quote, a backslash or @@" >&2; exit 2;;
esac
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$HERE")"
SRCDIR="$HERE/operator_workspace"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/render_op.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/.claude"
cp "$SRCDIR/CLAUDE.md" "$SRCDIR/README.md" "$STAGE/"
cp "$REPO/agents/operator-settings.json" "$STAGE/.claude/settings.json"
tpl="$(cat "$SRCDIR/mcp.json.template")"
tpl="${tpl//@@ANALYSTS_BIN@@/$BIN}"
tpl="${tpl//@@ANALYSTS_HOME@@/$AHOME}"
printf '%s\n' "$tpl" > "$STAGE/.mcp.json"
SKILL="$REPO/skills/operator"
FILES="CLAUDE.md README.md .mcp.json .claude/settings.json"
bad=0
for f in $FILES; do
  if [ -f "$DEST/$f" ] && ! cmp -s "$STAGE/$f" "$DEST/$f"; then
    echo "render_operator: $DEST/$f differs from the rendered one:" >&2
    diff -u "$DEST/$f" "$STAGE/$f" >&2 || true
    bad=1
  fi
done
LINK="$DEST/.claude/skills/operator"
if [ -e "$LINK" ] || [ -L "$LINK" ]; then
  if [ "$(readlink "$LINK" 2>/dev/null || true)" != "$SKILL" ]; then
    echo "render_operator: $LINK is not a link to $SKILL" >&2
    bad=1
  fi
fi
if [ "$bad" -eq 1 ] && [ "$FORCE" -eq 0 ]; then
  echo "render_operator: refused; nothing written (use --force to overwrite)" >&2
  exit 1
fi
mkdir -p "$DEST/.claude/skills"
for f in $FILES; do
  if ! cmp -s "$STAGE/$f" "$DEST/$f" 2>/dev/null; then cp "$STAGE/$f" "$DEST/$f"; fi
done
if [ "$(readlink "$LINK" 2>/dev/null || true)" != "$SKILL" ]; then
  rm -rf "$LINK"
  ln -s "$SKILL" "$LINK"
fi
echo "render_operator: $DEST is up to date"
