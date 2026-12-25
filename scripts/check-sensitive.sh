#!/usr/bin/env bash
# Blocks committing competitor-sensitive content to the PUBLIC Kompany repo.
# High-signal denylist (low false-positive). Override a false hit with:
#   ALLOW_SENSITIVE=1 git commit ...
# Routing for real sensitive docs: put them in the private kompany-docs repo.
set -u
[ "${ALLOW_SENSITIVE:-0}" = "1" ] && exit 0

# Only scan staged, added lines of text files.
staged=$(git diff --cached --name-only --diff-filter=ACM)
[ -z "$staged" ] && exit 0

# Generic patterns. Private terms are not listed here, because this file is public:
# they come from a file with one extended regex per line ("#" starts a comment),
# kept in the private kompany-docs repo. Point KOMPANY_SENSITIVE_PATTERNS at it,
# or check kompany-docs out next to this repo.
patterns='[A-Za-z0-9._%+-]+@(gmail|hotmail|qq|163)\.com|kompany-docs|(^|[^.[:alnum:]])\.trellis(/|[^a-z]|$)|(^|[^.[:alnum:]])\.claude(/|[^a-z-]|$)'
private="${KOMPANY_SENSITIVE_PATTERNS:-$(git rev-parse --show-toplevel)/../kompany-docs/sensitive-patterns.txt}"
if [ -r "$private" ]; then
  extra=$(grep -vE '^[[:space:]]*(#|$)' "$private" | paste -sd '|' -)
  [ -n "$extra" ] && patterns="$patterns|$extra"
else
  echo "check-sensitive: private word list not found, checking generic patterns only." >&2
fi

hits=""
for f in $staged; do
  case "$f" in
    scripts/check-sensitive.sh|.githooks/pre-commit) continue ;;  # guard defines the patterns itself
    *.md|*.py|*.txt|*.json|*.yaml|*.yml|*.toml|*.rs|*.sh|*.html|*.js) ;;
    *) continue ;;
  esac
  # only newly-added lines
  added=$(git diff --cached -U0 -- "$f" | grep '^+' | grep -v '^+++')
  m=$(printf '%s\n' "$added" | grep -nEi "$patterns")
  [ -n "$m" ] && hits="$hits\n--- $f\n$m"
done

if [ -n "$hits" ]; then
  echo "BLOCKED: staged change adds competitor-sensitive content to the PUBLIC repo." >&2
  echo -e "$hits" >&2
  echo "" >&2
  echo "If this belongs in the public repo (false positive), re-run with ALLOW_SENSITIVE=1." >&2
  echo "If it's real strategy/pricing/roadmap/PII, move it to the private kompany-docs repo." >&2
  exit 1
fi
exit 0
