#!/usr/bin/env bash
# render_operator_opencode.sh DEST FINN_BIN FINN_HOME [--force|--check]
# Creates the OpenCode Operator workspace in DEST: opencode.json,
# AGENTS.md and .opencode/skills/operator/SKILL.md (from
# operator_workspace_opencode/), substituting @@FINN_BIN@@ and
# @@FINN_HOME@@ into opencode.json, and installs an executable
# `operator` launcher script alongside FINN_BIN (e.g.
# ~/.local/bin/operator). README.md is owned by render_operator.sh
# (Claude layout) and is NOT rendered here.
# Idempotent; refuses (exit 1, nothing written) on a diff unless
# --force. --check writes nothing. --check wins over --force.
set -eu
usage() { echo "usage: render_operator_opencode.sh DEST FINN_BIN FINN_HOME [--force | --check]" >&2; exit 2; }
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
NL=$'\n'
case "$BIN$AHOME" in
  *'"'*|*'\'*|*'@@'*) echo "render_operator_opencode: paths must not contain a quote, a backslash or @@" >&2; exit 2;;
esac
case "$DEST$BIN$AHOME" in
  *"$NL"*|*"'"*) echo "render_operator_opencode: paths must not contain a newline or single quote" >&2; exit 2;;
esac
case "$DEST" in
  *'"'*|*'\'*|*'`'*|*'$'*) echo "render_operator_opencode: DEST must not contain \", \\, \` or \$" >&2; exit 2;;
esac
case "$BIN$AHOME" in
  *'`'*|*'$'*) echo "render_operator_opencode: paths must not contain \` or \$" >&2; exit 2;;
esac
abspath() {
  python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$1"
}
ABS_DEST="$(abspath "$DEST")"
ABS_BIN="$(abspath "$BIN")"
ABS_AHOME="$(abspath "$AHOME")"
BIN_DIR="$(dirname "$ABS_BIN")"
LAUNCHER="$BIN_DIR/operator"
HERE="$(cd "$(dirname "$0")" && pwd)"
SRCDIR="$HERE/operator_workspace_opencode"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/render_opencode.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/.opencode/skills/operator"
cp "$SRCDIR/AGENTS.md" "$STAGE/"
cp "$SRCDIR/SKILL.md" "$STAGE/.opencode/skills/operator/SKILL.md"
RO_BIN="$BIN" RO_HOME="$AHOME" awk '
  function rep(s, a, b,   o, i) {
    o = ""
    while ((i = index(s, a)) > 0) { o = o substr(s, 1, i - 1) b; s = substr(s, i + length(a)) }
    return o s
  }
  { $0 = rep($0, "@@FINN_BIN@@", ENVIRON["RO_BIN"]); $0 = rep($0, "@@FINN_HOME@@", ENVIRON["RO_HOME"]); print }
' "$SRCDIR/opencode.json" > "$STAGE/opencode.json"
cat > "$STAGE/operator" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH="$BIN_DIR:\$HOME/.local/bin:\$PATH"
export FINN_HOME="\${FINN_HOME:-$ABS_AHOME}"
export FINN_AGENT_ROLE=operator
export FINN_AGENT_HOST=opencode
export ANALYSTS_WAKE_PROFILE=operator
export FINN_SESSION="\${FINN_SESSION:-opencode-\$(date +%Y%m%dT%H%M%S)-\$\$}"
export DATAFEEDER_HOME="\${DATAFEEDER_HOME:-\$HOME/.datafeeder}"
cd "$ABS_DEST"
exec opencode "\$@"
EOF
chmod 755 "$STAGE/operator"
FILES="opencode.json AGENTS.md .opencode/skills/operator/SKILL.md"
bad=0; missing=0; launcher_not_exec=0
for f in $FILES; do
  if [ ! -f "$DEST/$f" ]; then
    missing=$((missing + 1))                 # absent file: --check flags it, write creates it
  elif ! cmp -s "$STAGE/$f" "$DEST/$f"; then
    echo "render_operator_opencode: $DEST/$f differs:" >&2
    diff -u "$DEST/$f" "$STAGE/$f" >&2 || true
    bad=1
  fi
done
if [ ! -f "$LAUNCHER" ]; then
  missing=$((missing + 1))
else
  if ! cmp -s "$STAGE/operator" "$LAUNCHER"; then
    echo "render_operator_opencode: $LAUNCHER differs:" >&2
    diff -u "$LAUNCHER" "$STAGE/operator" >&2 || true
    bad=1
  fi
  if [ ! -x "$LAUNCHER" ]; then
    echo "render_operator_opencode: $LAUNCHER is not executable" >&2
    launcher_not_exec=1
  fi
fi
if [ "$CHECK" -eq 1 ]; then
  if [ "$bad" -eq 1 ] || [ "$missing" -gt 0 ] || [ ! -d "$DEST" ] || [ "$launcher_not_exec" -eq 1 ]; then
    echo "render_operator_opencode: --check: $DEST or $LAUNCHER differs or incomplete ($missing missing); nothing written" >&2
    exit 1
  fi
  echo "render_operator_opencode: --check: $DEST and $LAUNCHER are up to date"
  exit 0
fi
# write mode: only DIFFERING existing files refuse without --force;
# missing files are simply created:
if [ "$bad" -eq 1 ] && [ "$FORCE" -eq 0 ]; then
  echo "render_operator_opencode: refused ($missing file(s) would be created, existing ones differ); nothing written (use --force)" >&2
  exit 1
fi
mkdir -p "$DEST/.opencode/skills/operator" "$BIN_DIR"
for f in $FILES; do
  if ! cmp -s "$STAGE/$f" "$DEST/$f" 2>/dev/null; then cp "$STAGE/$f" "$DEST/$f"; fi
done
if ! cmp -s "$STAGE/operator" "$LAUNCHER" 2>/dev/null; then cp "$STAGE/operator" "$LAUNCHER"; fi
chmod 755 "$LAUNCHER"
echo "render_operator_opencode: $DEST and $LAUNCHER are up to date"
