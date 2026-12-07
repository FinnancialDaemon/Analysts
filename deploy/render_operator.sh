#!/usr/bin/env bash
# render_operator.sh DEST FINN_BIN FINN_HOME [--force | --check]
# Creates the Operator workspace in DEST: CLAUDE.md, README.md, .mcp.json
# (from the template), .claude/settings.json (agents/operator-settings.json,
# the canonical copy) and the symlink .claude/skills/operator -> the skill.
# Idempotent. An existing file that differs is shown as a diff and the run
# refuses (exit 1, nothing written) unless --force.
# --check writes NOTHING (not even DEST): it prints the diff of every file
# that differs and exits 1 on a conflict, 0 when DEST is absent or current
# (what a dry run needs). --check wins over --force.
# v2.0 (W13): BIN is the `finn` executable and HOME is FINN_HOME. The canonical
# .claude/settings.json is agents/operator-settings.json, generated from the
# role table of the finn package (python -m finn.adapter --write).
set -eu
usage() { echo "usage: render_operator.sh DEST FINN_BIN FINN_HOME [--force | --check]" >&2; exit 2; }
FORCE=0; CHECK=0; ARGS=()
for a in "$@"; do
  case "$a" in
    --force) FORCE=1 ;;
    --check) CHECK=1 ;;
    *) ARGS+=("$a") ;;
  esac
done
[ "${#ARGS[@]}" -eq 3 ] || usage
DEST="${ARGS[0]}"; BIN="${ARGS[1]}"; AHOME="${ARGS[2]}"
case "$BIN$AHOME" in
  *'"'*|*'\'*|*'@@'*) echo "render_operator: paths must not contain a quote, a backslash or @@" >&2; exit 2;;
esac
case "$BIN$AHOME" in
  *'
'*) echo "render_operator: paths must not contain a newline" >&2; exit 2;;
esac
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$HERE")"
SRCDIR="$HERE/operator_workspace"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/render_op.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/.claude"
cp "$SRCDIR/CLAUDE.md" "$SRCDIR/README.md" "$STAGE/"
cp "$REPO/agents/operator-settings.json" "$STAGE/.claude/settings.json"
# literal substitution: no ${var//pat/repl} (bash 5.2+ reads & in the replacement as the match) and no awk gsub (same quirk);
# the values travel through the environment, so a backslash or & in them is never interpreted
RO_BIN="$BIN" RO_HOME="$AHOME" awk '
  function rep(s, a, b,   o, i) {
    o = ""
    while ((i = index(s, a)) > 0) { o = o substr(s, 1, i - 1) b; s = substr(s, i + length(a)) }
    return o s
  }
  { $0 = rep($0, "@@FINN_BIN@@", ENVIRON["RO_BIN"]); $0 = rep($0, "@@FINN_HOME@@", ENVIRON["RO_HOME"]); print }
' "$SRCDIR/mcp.json.template" > "$STAGE/.mcp.json"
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
if [ "$CHECK" -eq 1 ]; then
  if [ "$bad" -eq 1 ]; then
    echo "render_operator: --check: $DEST differs (see above); nothing was written" >&2
    exit 1
  fi
  if [ -d "$DEST" ]; then echo "render_operator: --check: $DEST is up to date (nothing written)"
  else echo "render_operator: --check: $DEST would be created (nothing written)"; fi
  exit 0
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
