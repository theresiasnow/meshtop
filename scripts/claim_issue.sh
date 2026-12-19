#!/usr/bin/env bash
# Claim a GitHub issue so two concurrent agents cannot start the same work.
#
# CANONICAL COPY: claude-skills scripts/claim_issue.sh. A repo vendors it byte-for-byte
# (scripts/claim_issue.sh) and checks the copy with claude-skills'
# scripts/check-vendored.py. Never edit a vendored copy: change it in claude-skills and
# re-copy. Repo-specific values come from the environment or the repo's
# .claude/claim-issue.conf (see CONFIGURATION), never from an edit here.
#
# WHY THIS IS NOT JUST A LABEL
# ----------------------------
# Labels have no compare-and-swap: two agents can both read "no label", both add
# it, and both proceed. This script claims via a marker COMMENT and then
# RE-READS the comments, because the re-read is what arbitrates -- the earliest
# claim of the current epoch wins and a later one backs off. The assignee and the
# in-progress label are added too, but purely so a human scanning the issue list
# sees it; they are the signal, not the lock.
#
# All accounts may be the same GitHub user, so the assignee alone cannot say
# WHICH agent holds the issue. Agent identity therefore lives in a marker
# comment (<branch>@<host>). The marker is advisory: it trusts every collaborator
# who can comment, which is fine for a private repo and not for a public one.
#
# USAGE
#   scripts/claim_issue.sh 1167 "fix/complexity-hotspots-1167"
#   scripts/claim_issue.sh 1167 "fix/foo" --scope "top-3 items only"
#   scripts/claim_issue.sh 1167 "fix/foo" --force          # take over a STALE claim
#   scripts/claim_issue.sh --release 1167 "fix/foo"        # done / abandoning YOUR claim
#   scripts/claim_issue.sh --release 1167 "fix/foo" --force  # clear another agent's claim
#   scripts/claim_issue.sh --status 1167                   # read-only: STATUS<TAB>detail
#   scripts/claim_issue.sh --self-test                     # hermetic: stubs gh, no network
#
# EXIT STATUS
#   0  claim acquired (or released) -- proceed
#   1  usage / precondition / could-not-establish error (bad argument, a pull-request
#      number, an issue that cannot be read, a repo that cannot be resolved)
#   2  do NOT start work: held by another agent, closed, stale (needs --force),
#      or a lost race. Treat it as "pick a different issue".
#
# CONFIGURATION (first match wins, per value)
#   repo         CLAIM_ISSUE_REPO, else `repo` in the conf, else parsed from the
#                github.com URL of `git remote get-url origin` (no network call)
#   label        CLAIM_ISSUE_LABEL, else `label` in the conf, else "in progress"
#   stale_hours  CLAIM_ISSUE_STALE_HOURS, else `stale_hours` in the conf, else 12
#   race sleep   CLAIM_ISSUE_RACE_SLEEP (seconds, default 2; tests set 0)
# The conf is <repo root>/.claude/claim-issue.conf, the repo being the checkout this
# script lives in. Optional. One `key = value` per line, `#` comments and blank lines
# allowed. Only the three keys above are accepted; an unknown key or a line that does
# not parse is an error (exit 1), never ignored. It is parsed, never sourced.

set -euo pipefail

MARKER="<!-- agent-claim -->"
RACE_SLEEP="${CLAIM_ISSUE_RACE_SLEEP:-2}"
REPO_RE='^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$'
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() { echo "claim_issue: $*" >&2; exit 1; }

# Short host name. `hostname -s` is not portable (Git Bash on Windows rejects `-s`), so take the
# plain name and drop any domain part. Fail closed on an empty name: two hosts that both fell back
# to a placeholder would share an agent id and the claim could no longer arbitrate between them.
_short_host() {
  local h
  h="$(hostname 2>/dev/null)" || h=""
  h="${h%%.*}"
  [[ -n "$h" ]] || die "cannot determine the host name"
  printf '%s' "$h"
}

# --- self-test (hermetic: a stub `gh` on PATH, a throwaway git repo, no network) ---
# Proves each exit code can occur and that repo, label and staleness come from the
# remote / conf / env as documented. Runs a COPY of this file inside a temporary
# repo, with every CLAIM_ISSUE_* variable cleared, so the result does not depend on
# the checkout or the environment it runs in. The stub fails on any call it does not
# know, so a script that asks a different question goes red rather than passing.
_self_test() {
  local tmp self pass=0 fail=0
  command -v python3 >/dev/null 2>&1 || die "python3 not found"
  command -v git >/dev/null 2>&1 || die "git not found"
  self="${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")"
  tmp="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" EXIT
  mkdir -p "$tmp/bin" "$tmp/repo/scripts" "$tmp/repo/.claude" "$tmp/st"
  cp "$self" "$tmp/repo/scripts/claim_issue.sh"
  git -C "$tmp/repo" init -q
  git -C "$tmp/repo" remote add origin git@github.com:acme/widgets.git
  cat > "$tmp/bin/gh" <<'STUB'
#!/usr/bin/env bash
# State in $ST: comments.json, calls (one line per call), views (count). Knobs:
#   ST_KIND issue|pr|fail   what the REST PR check answers
#   ST_STATE OPEN|CLOSED    issue state
#   ST_VIEW_FAIL 1          every `issue view` fails
#   ST_VIEW_FAIL_NTH n      only the n-th `issue view` fails
#   ST_COMMENT_FAIL 1       every `issue comment` fails
#   ST_COMMENT_FAIL_NTH n   only the n-th `issue comment` fails
#   ST_EDIT_FAIL 1          every `issue edit` fails
#   ST_RIVAL <agent>        a rival's claim lands just before ours
printf '%s\n' "$*" >> "$ST/calls"
C="$ST/comments.json"
case "${1:-} ${2:-}" in
  "api "repos/*/issues/*)
    [[ "$*" == *"--jq has(\"pull_request\")"* ]] || { echo "stub: unexpected api call: $*" >&2; exit 97; }
    case "${ST_KIND:-issue}" in
      issue) echo false ;; pr) echo true ;; *) echo "API rate limit exceeded" >&2; exit 1 ;;
    esac ;;
  "issue view")
    v=$(( $(cat "$ST/views" 2>/dev/null || echo 0) + 1 )); echo "$v" > "$ST/views"
    [[ -z "${ST_VIEW_FAIL:-}" ]] || { echo "HTTP 502" >&2; exit 1; }
    [[ "${ST_VIEW_FAIL_NTH:-0}" != "$v" ]] || { echo "HTTP 502" >&2; exit 1; }
    python3 -c 'import json,sys; print(json.dumps({"state":sys.argv[2],"assignees":[],"comments":json.load(open(sys.argv[1]))}))' \
      "$C" "${ST_STATE:-OPEN}" ;;
  "issue comment")
    k=$(( $(cat "$ST/comments" 2>/dev/null || echo 0) + 1 )); echo "$k" > "$ST/comments"
    [[ -z "${ST_COMMENT_FAIL:-}" ]] || { echo "HTTP 502" >&2; exit 1; }
    [[ "${ST_COMMENT_FAIL_NTH:-0}" != "$k" ]] || { echo "HTTP 502" >&2; exit 1; }
    body=""; while [[ $# -gt 0 ]]; do [[ "$1" == "--body" ]] && body="$2"; shift; done
    python3 -c '
import json,sys,datetime
f,body,rival=sys.argv[1:4]
c=json.load(open(f)); now=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
if rival and "\nagent:" in body:
    c.append({"body":"<!-- agent-claim -->\nagent: "+rival,"createdAt":now})
c.append({"body":body,"createdAt":now}); json.dump(c,open(f,"w"))' "$C" "$body" "${ST_RIVAL:-}" ;;
  "issue edit")
    [[ -z "${ST_EDIT_FAIL:-}" ]] || { echo "HTTP 502" >&2; exit 1; } ;;
  *) echo "stub: unexpected gh call: $*" >&2; exit 97 ;;
esac
STUB
  chmod +x "$tmp/bin/gh"

  _st_reset() { echo '[]' > "$tmp/st/comments.json"; : > "$tmp/st/calls"; rm -f "$tmp/st/views" "$tmp/repo/.claude/claim-issue.conf"; }
  _st_seed() { # agent hours-ago
    python3 -c '
import json,sys,datetime
f,who,h=sys.argv[1],sys.argv[2],float(sys.argv[3])
t=(datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
c=json.load(open(f)); c.append({"body":"<!-- agent-claim -->\nagent: "+who,"createdAt":t}); json.dump(c,open(f,"w"))' \
      "$tmp/st/comments.json" "$1" "$2"
  }
  _st_run() { # exit code of the copy, with the stub first on PATH and no inherited config
    rm -f "$tmp/st/views" "$tmp/st/comments"
    env -u CLAIM_ISSUE_REPO -u CLAIM_ISSUE_LABEL -u CLAIM_ISSUE_STALE_HOURS \
      PATH="$tmp/bin:$PATH" ST="$tmp/st" CLAIM_ISSUE_RACE_SLEEP=0 "$@" >/dev/null 2>&1
    echo $?
  }
  _st_out() {
    rm -f "$tmp/st/views" "$tmp/st/comments"
    env -u CLAIM_ISSUE_REPO -u CLAIM_ISSUE_LABEL -u CLAIM_ISSUE_STALE_HOURS \
      PATH="$tmp/bin:$PATH" ST="$tmp/st" CLAIM_ISSUE_RACE_SLEEP=0 "$@" 2>/dev/null || true
  }
  _st_check() { # name want got
    if [[ "$2" == "$3" ]]; then pass=$((pass + 1)); echo "  ok   $1"
    else fail=$((fail + 1)); echo "  FAIL $1: wanted '$2', got '$3'"; fi
  }
  _st_err() { # stderr of the copy, same environment as _st_run
    rm -f "$tmp/st/views" "$tmp/st/comments"
    { env -u CLAIM_ISSUE_REPO -u CLAIM_ISSUE_LABEL -u CLAIM_ISSUE_STALE_HOURS \
      PATH="$tmp/bin:$PATH" ST="$tmp/st" CLAIM_ISSUE_RACE_SLEEP=0 "$@" >/dev/null; } 2>&1 || true
  }
  _st_contains() { [[ "$1" == *"$2"* ]] && echo yes || echo no; }
  _st_called() { grep -qF -- "$1" "$tmp/st/calls" && echo yes || echo no; }
  _st_has() { grep -qF -- "$1" "$tmp/st/comments.json" && echo yes || echo no; }

  local S="$tmp/repo/scripts/claim_issue.sh" H
  H="$(_short_host)"
  echo "== claim_issue.sh --self-test =="

  _st_reset
  _st_check "exit 0: a free issue is claimed" 0 "$(_st_run "$S" 5 feat/a)"
  _st_check "...against the repo parsed from origin" yes "$(_st_called "--repo acme/widgets")"
  _st_check "...labelled with the default label" yes "$(_st_called "--add-label in progress")"
  _st_check "exit 0: the holder re-claiming reads MINE" 0 "$(_st_run "$S" 5 feat/a)"
  _st_check "exit 2: another agent is refused" 2 "$(_st_run "$S" 5 feat/b)"
  : > "$tmp/st/calls"
  _st_check "exit 2: a non-holder with no claim cannot release" 2 "$(_st_run "$S" --release 5 feat/b)"
  _st_check "...and writes nothing" no "$(_st_called "issue comment")"
  _st_check "...and the holder still holds it" "HELD	feat/a@$H" "$(_st_out "$S" --status 5 | sed 's/ (.*//')"
  _st_check "...and no release was posted" no "$(_st_has "released")"
  _st_check "exit 0: the holder releases" 0 "$(_st_run "$S" --release 5 feat/a)"
  _st_check "...and a release was posted" yes "$(_st_has "released")"
  _st_check "exit 0: ...and another agent can now claim" 0 "$(_st_run "$S" 5 feat/b)"
  _st_check "exit 1: a release comment that fails" 1 "$(ST_COMMENT_FAIL=1 _st_run "$S" --release 5 feat/b)"

  _st_reset; _st_seed "first/a@$H" 1; _st_seed "second/b@$H" 1
  _st_check "exit 2: a non-holder with a later claim cannot release" 2 "$(_st_run "$S" --release 5 second/b)"
  _st_check "...and withdraws its own claim" yes "$(_st_has "withdraws: second/b@$H")"
  _st_check "...and the holder keeps it" "HELD	first/a@$H" "$(_st_out "$S" --status 5 | sed 's/ (.*//')"

  _st_reset
  _st_check "exit 2: a CLOSED issue" 2 "$(ST_STATE=CLOSED _st_run "$S" 5 feat/a)"
  _st_reset; _st_seed "old/branch@$H" 30
  _st_check "exit 2: a stale claim without --force" 2 "$(_st_run "$S" 5 feat/a)"
  _st_check "exit 1: a stale steal whose withdrawal fails" 1 "$(ST_COMMENT_FAIL_NTH=1 _st_run "$S" 5 feat/a --force)"
  _st_check "...and posts no claim after it" no "$(_st_has "agent: feat/a@$H")"
  _st_check "exit 0: a stale claim with --force" 0 "$(_st_run "$S" 5 feat/a --force)"
  _st_reset; _st_seed "old/branch@$H" 30; _st_seed "fresh/c@$H" 1
  _st_check "exit 2: a steal with a fresh claim behind the stale one" 2 "$(_st_run "$S" 5 feat/a --force)"
  _st_check "...and the fresh claim holds" "HELD	fresh/c@$H" "$(_st_out "$S" --status 5 | sed 's/ (.*//')"
  _st_reset
  _st_check "exit 2: a lost race backs off" 2 "$(ST_RIVAL="rival@$H" _st_run "$S" 5 feat/a)"
  _st_check "...and withdraws its own claim" yes "$(_st_has "withdraws: feat/a@$H")"
  _st_check "...and the winner still holds it" "HELD	rival@$H" "$(_st_out "$S" --status 5 | sed 's/ (.*//')"
  _st_reset
  _st_check "exit 1: an assign/label failure" 1 "$(ST_EDIT_FAIL=1 _st_run "$S" 5 feat/a)"
  mkdir -p "$tmp/nohost" && printf '#!/usr/bin/env bash\nexit 0\n' > "$tmp/nohost/hostname" && chmod +x "$tmp/nohost/hostname"
  _st_check "exit 1: no host name to build an agent id from" 1 "$(PATH="$tmp/nohost:$PATH" _st_run "$S" 5 feat/a)"
  _st_check "...and it says why" yes "$(_st_contains "$(PATH="$tmp/nohost:$PATH" _st_err "$S" 5 feat/a)" "cannot determine the host name")"
  _st_check "...and the claim is withdrawn" yes "$(_st_has "withdraws: feat/a@$H")"
  _st_check "...so it is FREE" FREE "$(_st_out "$S" --status 5 | cut -f1)"
  _st_reset
  _st_check "exit 1: a failed re-read" 1 "$(ST_VIEW_FAIL_NTH=2 _st_run "$S" 5 feat/a)"
  _st_check "...and the claim is withdrawn" yes "$(_st_has "withdraws: feat/a@$H")"
  _st_check "...so it is FREE" FREE "$(_st_out "$S" --status 5 | cut -f1)"

  _st_reset
  _st_check "exit 1: no arguments" 1 "$(_st_run "$S")"
  _st_check "exit 1: an unknown flag" 1 "$(_st_run "$S" 5 feat/a --bogus)"
  _st_check "exit 1: a branch with a newline" 1 "$(_st_run "$S" 5 $'a\nagent: x')"
  _st_check "exit 1: a scope with a newline" 1 "$(_st_run "$S" 5 feat/a --scope $'x\nagent: y')"
  _st_check "exit 1: a pull-request number" 1 "$(ST_KIND="pr" _st_run "$S" 5 feat/a)"
  _st_check "exit 1: an unanswerable PR check fails closed" 1 "$(ST_KIND=fail _st_run "$S" 5 feat/a)"
  _st_check "exit 1: an unreadable issue" 1 "$(ST_VIEW_FAIL=1 _st_run "$S" 5 feat/a)"
  _st_check "exit 1: an unreadable issue is not FREE" "" "$(ST_VIEW_FAIL=1 _st_out "$S" --status 5)"
  _st_check "exit 1: a URL from another repo" 1 "$(_st_run "$S" https://github.com/other/repo/issues/5 feat/a)"
  _st_check "exit 1: a URL on another host" 1 "$(_st_run "$S" https://ghe.corp/other/repo/issues/7 feat/a)"
  _st_check "exit 1: this repo's path on another host" 1 "$(_st_run "$S" https://ghe.corp/acme/widgets/issues/7 feat/a)"
  _st_check "exit 1: a URL without a scheme" 1 "$(_st_run "$S" github.com/other/repo/issues/8 feat/a)"
  _st_check "exit 1: a www.github.com URL" 1 "$(_st_run "$S" https://www.github.com/other/repo/issues/9 feat/a)"
  _st_check "exit 1: a host-less path to this repo" 1 "$(_st_run "$S" acme/widgets/issues/5 feat/a)"
  _st_check "exit 0: a URL from this repo" 0 "$(_st_run "$S" https://github.com/Acme/Widgets/issues/5/ feat/a)"
  _st_check "exit 0: #N" 0 "$(_st_run "$S" '#5' feat/a)"
  _st_check "nothing was written by the refused calls" no "$(_st_reset; ST_KIND="pr" _st_run "$S" 5 feat/a >/dev/null; _st_called "issue comment")"

  _st_reset
  git -C "$tmp/repo" remote set-url origin https://gitlab.example/acme/widgets.git
  printf '# test\nrepo = other/thing\nlabel = claimed\nstale_hours = 1\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "conf: claim succeeds" 0 "$(_st_run "$S" 5 feat/a)"
  _st_check "conf: repo from the conf" yes "$(_st_called "--repo other/thing")"
  _st_check "conf: label from the conf" yes "$(_st_called "--add-label claimed")"
  _st_check "env beats conf for the repo" yes "$(: > "$tmp/st/calls"; _st_out env CLAIM_ISSUE_REPO=env/wins "$S" --status 5 >/dev/null; _st_called "--repo env/wins")"
  echo '[]' > "$tmp/st/comments.json"; _st_seed "old/branch@$H" 2
  _st_check "conf: stale_hours = 1 makes a 2h claim STALE" STALE "$(_st_out "$S" --status 5 | cut -f1)"
  printf 'stale_hours = 48\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 1: a non-GitHub origin and no repo in the conf" 1 "$(_st_run "$S" --status 5)"
  printf 'repo = other/thing\nstale_hours = 48\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "conf: stale_hours = 48 keeps a 2h claim HELD" HELD "$(_st_out "$S" --status 5 | cut -f1)"
  printf 'repo = a/b\ncolour = red\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 1: an unknown conf key" 1 "$(_st_run "$S" --status 5)"
  printf 'repo a/b\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 1: a conf line that does not parse" 1 "$(_st_run "$S" --status 5)"
  printf 'repo = a/b\nrepo = c/d\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 1: a duplicate conf key" 1 "$(_st_run "$S" --status 5)"
  git -C "$tmp/repo" remote set-url origin https://github.com/acme/widgets.git
  printf 'repo = other/thing\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 1: a conf repo that is not origin's" 1 "$(_st_run "$S" --status 5)"
  printf 'repo = Acme/Widgets\n' > "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 0: a conf repo matching origin" 0 "$(_st_run "$S" --status 5)"
  rm -f "$tmp/repo/.claude/claim-issue.conf"
  _st_check "exit 0: an env repo that is not origin's still runs" 0 "$(_st_run env CLAIM_ISSUE_REPO=env/other "$S" --status 5)"
  _st_check "...with a warning naming both" yes "$(_st_contains "$(_st_err env CLAIM_ISSUE_REPO=env/other "$S" --status 5)" "CLAIM_ISSUE_REPO=env/other overrides origin acme/widgets")"
  _st_check "...and no warning when they agree" no "$(_st_contains "$(_st_err env CLAIM_ISSUE_REPO=acme/widgets "$S" --status 5)" "WARNING")"
  : > "$tmp/st/calls"
  _st_check "an https origin resolves too" yes "$(_st_run "$S" --status 5 >/dev/null; _st_called "--repo acme/widgets")"

  echo "self-test: ${pass} passed, ${fail} failed"
  [[ "$fail" -eq 0 && "$pass" -gt 0 ]]
}

if [[ "${1:-}" == "--self-test" ]]; then
  [[ $# -eq 1 ]] || die "usage: $0 --self-test"
  if _self_test; then exit 0; else exit 1; fi
fi

_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Read <repo root>/.claude/claim-issue.conf into CONF_repo / CONF_label /
# CONF_stale_hours. Absent file: nothing set. Anything that does not parse: exit 1.
CONF_repo="" CONF_label="" CONF_stale_hours=""
_read_conf() {
  local root conf line key val n=0 seen=""
  root="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null)" || return 0
  conf="${root}/.claude/claim-issue.conf"
  [[ -e "$conf" ]] || return 0
  [[ -f "$conf" && -r "$conf" ]] || die "cannot read ${conf}"
  while IFS= read -r line || [[ -n "$line" ]]; do
    n=$((n + 1))
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#.*)?$ ]] && continue
    [[ "$line" =~ ^[[:space:]]*([a-z_]+)[[:space:]]*=[[:space:]]*(.*[^[:space:]])[[:space:]]*$ ]] \
      || die "${conf}:${n}: not a 'key = value' line"
    key="${BASH_REMATCH[1]}" val="${BASH_REMATCH[2]}"
    case " ${seen} " in *" ${key} "*) die "${conf}:${n}: duplicate key '${key}'" ;; esac
    seen="${seen} ${key}"
    case "$key" in
      repo) CONF_repo="$val" ;;
      label) CONF_label="$val" ;;
      stale_hours) CONF_stale_hours="$val" ;;
      *) die "${conf}:${n}: unknown key '${key}' (allowed: repo, label, stale_hours)" ;;
    esac
  done < "$conf"
}

# owner/name from origin's URL, if it is a github.com URL. No network call.
_repo_from_origin() {
  local url
  url="$(git -C "$SCRIPT_DIR" remote get-url origin 2>/dev/null)" || return 1
  if [[ "$url" =~ ^(git@github\.com:|ssh://git@github\.com/|https://github\.com/)([^/]+/[^/]+)$ ]]; then
    printf '%s' "${BASH_REMATCH[2]%.git}"
    return 0
  fi
  return 1
}

_read_conf
ORIGIN_REPO="$(_repo_from_origin)" || ORIGIN_REPO=""
# A conf that names a different repo than a github.com origin is a copy-paste from
# another repo: claims would land on the wrong tracker. The env override is exempt,
# because it is the test channel (suites point it at a stub repo inside a real checkout).
if [[ -n "$CONF_repo" && -n "$ORIGIN_REPO" && "$(_lower "$CONF_repo")" != "$(_lower "$ORIGIN_REPO")" ]]; then
  die ".claude/claim-issue.conf says repo = ${CONF_repo} but origin is ${ORIGIN_REPO}; fix one of them"
fi
if [[ -n "${CLAIM_ISSUE_REPO:-}" && -n "$ORIGIN_REPO" && "$(_lower "$CLAIM_ISSUE_REPO")" != "$(_lower "$ORIGIN_REPO")" ]]; then
  echo "claim_issue: WARNING: CLAIM_ISSUE_REPO=${CLAIM_ISSUE_REPO} overrides origin ${ORIGIN_REPO}" >&2
fi
REPO="${CLAIM_ISSUE_REPO:-${CONF_repo:-${ORIGIN_REPO}}}"
[[ -n "$REPO" ]] \
  || die "cannot resolve the repo: origin is not a github.com URL; set CLAIM_ISSUE_REPO=owner/name or 'repo' in .claude/claim-issue.conf"
[[ "$REPO" =~ $REPO_RE ]] || die "not a valid owner/name: ${REPO}"
LABEL="${CLAIM_ISSUE_LABEL:-${CONF_label:-in progress}}"
[[ "$LABEL" =~ ^[A-Za-z0-9][A-Za-z0-9\ :._/-]*$ ]] || die "label may contain only letters, digits, space and : . _ / - : ${LABEL}"
# A claim older than this is considered abandoned (crashed agent, killed
# session). Tunable, because a long refactor legitimately outlives a short one.
STALE_HOURS="${CLAIM_ISSUE_STALE_HOURS:-${CONF_stale_hours:-12}}"
[[ "$STALE_HOURS" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "stale_hours must be a number of hours: ${STALE_HOURS}"

command -v gh >/dev/null 2>&1 || die "gh CLI not found"
command -v python3 >/dev/null 2>&1 || die "python3 not found"

# Accept the spellings an operator or agent actually pastes -- `1234`, `#1234`,
# or a full issue/PR URL -- and reduce them to the bare number every gh call
# here expects. Anything else is refused rather than passed on to be resolved
# inconsistently downstream. A URL must name THIS repo: a number lifted from another
# repo's URL would claim an unrelated issue here.
# Allowlist: `N`, `#N`, or https://github.com/<owner>/<name>/(issues|pull)/N[/] whose
# owner/name is REPO (case-insensitive). Anything else, any other host included, is exit 1.
_normalize_ref() {
  local ref="${1:-}"
  if [[ "$ref" =~ ^#?([0-9]+)$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  elif [[ "$ref" =~ ^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([0-9]+)/?$ ]]; then
    local num="${BASH_REMATCH[3]}"
    [[ "$(_lower "${BASH_REMATCH[1]}")" == "$(_lower "$REPO")" ]] \
      || die "${ref} is not in ${REPO}"
    printf '%s' "$num"
  else
    die "issue must be a number, #N or a https://github.com/${REPO}/issues/N URL, got: ${ref}"
  fi
}

# The one reader of the claim comments, used by the first look, the release check
# and the arbitrating re-read, so they cannot disagree about who holds an issue.
# Reads `gh issue view --json comments,state` on stdin; prints STATUS<TAB>detail:
#   CLOSED | FREE | MINE | HELD | STALE.
# Rules: a comment counts only if its FIRST line starts with the marker. A
# `released` marker ends the epoch. A `withdrawn` marker (with a `withdraws:` line) retracts that agent's claims only, so the loser of a race backs off
# without touching the winner's. Within an epoch the EARLIEST remaining claim holds.
_verdict() {
  python3 -c '
import json, sys, datetime

marker = "<!-- agent-claim -->"
me, stale_hours = sys.argv[1], float(sys.argv[2])


d = json.load(sys.stdin)
if d.get("state") != "OPEN":
    print("CLOSED\t")
    raise SystemExit

epoch = []   # (agent, createdAt) claims of the current epoch, in order
for c in d.get("comments", []):
    body = c.get("body", "")
    first = body.split("\n")[0]
    if not first.startswith(marker):
        continue
    rest = first[len(marker):].strip()
    if rest.startswith("released"):
        epoch = []
        continue
    if rest.startswith("withdrawn"):
        who = [l.split(":", 1)[1].strip() for l in body.split("\n") if l.startswith("withdraws:")]
        epoch = [e for e in epoch if e[0] not in who]
        continue
    for line in body.split("\n"):
        if line.startswith("agent:"):
            who, at = line.split(":", 1)[1].strip(), c.get("createdAt")
            epoch.append((who, at))
            break

if len(sys.argv) > 3 and sys.argv[3] == "member":
    print("yes" if any(e[0] == me for e in epoch) else "no")
    raise SystemExit

holder, when = epoch[0] if epoch else (None, None)

if holder is None:
    print("FREE\t")
elif holder == me:
    print("MINE\t" + holder)
else:
    age = ""
    if when:
        try:
            t = datetime.datetime.fromisoformat(when.replace("Z", "+00:00"))
            hrs = (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() / 3600
            age = f" ({hrs:.1f}h ago)"
            if hrs > stale_hours:
                print("STALE\t" + holder + age)
                raise SystemExit
        except ValueError:
            pass
    print("HELD\t" + holder + age)
' "$1" "$STALE_HOURS" "${2:-verdict}"
}

# Print STATUS<TAB>detail for an issue. Fails closed: a read that fails is an
# error, never "free".
_read_verdict() {
  local issue="$1" agent="$2" json
  json="$(gh issue view "$issue" --repo "$REPO" --json comments,assignees,state)" \
    || die "cannot read issue #${issue} in ${REPO}"
  printf '%s' "$json" | _verdict "$agent" || die "cannot parse issue #${issue}"
}

# Print yes/no: does AGENT hold a claim in the current epoch (first or not)? Fails closed.
_in_epoch() {
  local issue="$1" agent="$2" json
  json="$(gh issue view "$issue" --repo "$REPO" --json comments,assignees,state)" \
    || die "cannot read issue #${issue} in ${REPO}"
  printf '%s' "$json" | _verdict "$agent" member || die "cannot parse issue #${issue}"
}

# Refuse a pull-request number: `gh issue view` silently ACCEPTS one and returns the PR, so
# a PR number reached the claim and exit 0 said "you hold it" (https://github.com/Anaxiatech-AB/survey-tool/issues/1334). The REST
# issues endpoint discriminates -- it returns a `pull_request` key only for a PR. Fail
# CLOSED: only a definite `false` clears this; a REST failure (auth, 5xx, rate limit)
# must not read as "not a PR".
_refuse_pr() {
  local is_pr
  is_pr="$(gh api "repos/${REPO}/issues/${1}" --jq 'has("pull_request")' 2>&1)" \
    || die "cannot determine whether #${1} is a pull request: ${is_pr}"
  if [[ "$is_pr" != "false" ]]; then
    echo "claim_issue: #${1} is a PULL REQUEST, not an issue." >&2
    echo "claim_issue: claiming it would lock nothing — the work may already be done." >&2
    echo "claim_issue: check it with 'gh pr view ${1}', and claim the ISSUE it closes." >&2
    exit 1
  fi
}

# Retract only this agent's own claim: a back-off must never end the winner's epoch.
_withdraw() {
  gh issue comment "$issue" --repo "$REPO" \
    --body "${MARKER} withdrawn — ${agent_id} backs off: $1.
withdraws: ${agent_id}" >/dev/null && return 0
  echo "claim_issue: WARNING: could not post the withdrawal; run: $0 --release ${issue} ${branch}" >&2
  return 1
}

# The branch becomes the agent identity and goes into marker comments: an allowlist,
# so a newline cannot forge an `agent:` or `withdraws:` line.
_check_branch() {
  [[ "$1" =~ ^[A-Za-z0-9._/-]+$ ]] \
    || die "branch may contain only letters, digits and . _ / - : ${1}"
}

# --- status (read-only; the one reader other tooling should call) ---------
if [[ "${1:-}" == "--status" ]]; then
  [[ -n "${2:-}" && $# -eq 2 ]] || die "usage: $0 --status <issue>"
  issue="$(_normalize_ref "$2")"
  _refuse_pr "$issue"
  _read_verdict "$issue" ""    # no identity, so the verdict is never MINE
  exit 0
fi

# --- release -------------------------------------------------------------
if [[ "${1:-}" == "--release" ]]; then
  issue="${2:-}"
  branch="${3:-}"
  [[ -n "$issue" && -n "$branch" ]] || die "usage: $0 --release <issue> <branch> [--force] (the branch is now required: pass the one you claimed with, shown in the claim comment)"
  # Same normalization: release stays permissive about PR-ness (it must be able
  # to clean up a claim an earlier buggy run already wrote), but a mistyped ref
  # must not post a stray marker onto some unrelated thread.
  issue="$(_normalize_ref "$issue")"
  _check_branch "$branch"
  rforce=0
  case "${4:-}" in "") ;; --force) rforce=1 ;; *) die "unknown argument: ${4}" ;; esac
  agent_id="${branch}@$(_short_host)"
  verdict="$(_read_verdict "$issue" "$agent_id")"
  status="${verdict%%$'\t'*}"
  holder="${verdict#*$'\t'}"
  case "$status" in
    HELD|STALE)
      if [[ "$rforce" -eq 0 ]]; then
        echo "claim_issue: #${issue} is held by ${holder}, not by ${agent_id} -- leaving that claim alone." >&2
        echo "claim_issue: --force clears another agent's claim." >&2
        # Retract only OUR OWN claim, and only if we have one in this epoch: otherwise write
        # nothing, so a mistyped branch cannot litter the thread.
        if [[ "$(_in_epoch "$issue" "$agent_id")" == "yes" ]]; then
          _withdraw "release requested while not the holder" \
            || die "could not post the withdrawal on ${REPO}#${issue}"
        fi
        exit 2
      fi ;;
  esac
  # Assignee and label are the human-facing signal, not the lock, and removing a label the
  # issue does not carry can fail: best effort. The release comment IS the lock: guarded.
  gh issue edit "$issue" --repo "$REPO" \
    --remove-assignee @me --remove-label "$LABEL" >/dev/null 2>&1 || true
  gh issue comment "$issue" --repo "$REPO" \
    --body "${MARKER} released — no agent is working this issue." >/dev/null \
    || die "could not post the release comment on ${REPO}#${issue}; the claim still stands"
  echo "claim_issue: released ${REPO}#${issue}"
  exit 0
fi

issue="${1:-}"
branch="${2:-}"
[[ -n "$issue" && -n "$branch" ]] || die "usage: $0 <issue> <branch> [--scope TEXT] [--force]"

# Parse the reference to a bare number ONCE, here at the boundary. The PR guard
# below asks REST while `gh issue view` resolves through GraphQL, and the two
# accept DIFFERENT spellings -- verified: `#1342` and a full PR URL both 404 on
# REST (guard silent) while `gh issue view` returns the PR. Guarding two
# resolvers separately is how they end up disagreeing about which object they
# read; normalizing first means they cannot.
issue="$(_normalize_ref "$issue")"
_check_branch "$branch"

scope=""
force=0
shift 2
while [[ $# -gt 0 ]]; do
  case "$1" in
    --scope) scope="${2:-}"; shift 2 ;;
    --force) force=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
# The scope goes into the comment body: a line break there could add an `agent:` line.
case "$scope" in *$'\n'*|*$'\r'*) die "--scope must be a single line" ;; esac

# Agent identity: the branch is the most reliable discriminator we have, since
# every agent gets its own worktree/branch by convention.
agent_id="${branch}@$(_short_host)"

# --- 1. read existing claims BEFORE touching anything ---------------------
_refuse_pr "$issue"

verdict="$(_read_verdict "$issue" "$agent_id")"
status="${verdict%%$'\t'*}"
holder="${verdict#*$'\t'}"

case "$status" in
  CLOSED)
    echo "claim_issue: #${issue} is CLOSED — nothing to claim." >&2
    exit 2 ;;
  MINE)
    echo "claim_issue: #${issue} already claimed by THIS agent (${holder}) — proceeding."
    exit 0 ;;
  HELD)
    echo "claim_issue: #${issue} is ALREADY CLAIMED by ${holder}" >&2
    echo "claim_issue: do NOT start work — pick a different issue." >&2
    exit 2 ;;
  STALE)
    if [[ "$force" -eq 0 ]]; then
      echo "claim_issue: #${issue} held by ${holder} — older than ${STALE_HOURS}h, likely abandoned." >&2
      echo "claim_issue: if you know it is abandoned, re-run with --force to take it over." >&2
      exit 2
    fi
    echo "claim_issue: stealing stale claim from ${holder}"
    # Retract ONLY the stale holder, not the whole epoch: a bare `released` would also wipe a
    # fresh claim that landed since our read. Ours is then the earliest of what remains.
    stale_holder="${holder%% (*}"    # the detail is "<agent> (<age>)"
    gh issue comment "$issue" --repo "$REPO" \
      --body "${MARKER} withdrawn — stale claim taken over by ${agent_id}.
withdraws: ${stale_holder}" >/dev/null \
      || die "could not post the stale-claim withdrawal on ${REPO}#${issue}; nothing was claimed" ;;
  FREE) ;;
  *) die "unexpected verdict: ${verdict}" ;;
esac

# --- 2. claim ------------------------------------------------------------
body="${MARKER}
agent: ${agent_id}
branch: \`${branch}\`"
[[ -n "$scope" ]] && body="${body}
scope: ${scope}"
body="${body}

Claimed by an automated agent. Release with \`scripts/claim_issue.sh --release ${issue} ${branch}\`."

# The comment is the lock, so it goes first: a failure before it leaves nothing claimed,
# and a failure after it is withdrawn, never left as a claim the agent does not know about.
if ! gh issue comment "$issue" --repo "$REPO" --body "$body" >/dev/null; then
  die "could not post the claim comment on ${REPO}#${issue}; nothing was claimed (a stale holder's claim may have been released by --force)"
fi
if ! gh issue edit "$issue" --repo "$REPO" \
    --add-assignee @me --add-label "$LABEL" >/dev/null; then
  _withdraw "could not assign or label" || true
  die "could not assign or label ${REPO}#${issue}; claim withdrawn (if the withdrawal failed too, run: $0 --release ${issue} ${branch})"
fi

# --- 3. RE-READ to settle races ------------------------------------------
# Two agents can pass step 1 concurrently. Both then write a claim comment.
# Re-reading with the SAME reader gives both agents the same answer: the
# earliest claim of the epoch holds, so exactly one proceeds. This step is the
# actual arbitration, so it fails closed: a failed re-read, or one that cannot
# find our own claim, backs off.
sleep "$RACE_SLEEP"

if ! verdict="$(_read_verdict "$issue" "$agent_id")"; then
  _withdraw "could not confirm the claim" || true
  die "could not re-read ${REPO}#${issue} to confirm the claim — backing off (if the withdrawal failed too, run: $0 --release ${issue} ${branch})"
fi
status="${verdict%%$'\t'*}"
holder="${verdict#*$'\t'}"

if [[ "$status" != "MINE" ]]; then
  echo "claim_issue: lost the claim on #${issue} (${status} ${holder}) — backing off." >&2
  _withdraw "lost the race to ${holder:-another agent}" \
    || die "lost the race on ${REPO}#${issue} and could not withdraw; run: $0 --release ${issue} ${branch}"
  exit 2
fi

echo "claim_issue: claimed ${REPO}#${issue} for ${agent_id}"
exit 0
