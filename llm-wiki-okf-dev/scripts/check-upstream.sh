#!/usr/bin/env bash
# Has upstream changed the llm-wiki skill since the commit the fork is based on? It only reports: no push, no rebase.
#
#   check-upstream.sh [<base commit>]   print the report; the base defaults to the point where okf left upstream's main
#   check-upstream.sh --workflow        for .github/workflows/okf-upstream-check.yml: also open or update the issue,
#                                       and disable the workflows the fork inherits from upstream
#
# Needs a logged-in `gh`, but no clone.
set -euo pipefail

UPSTREAM=NousResearch/hermes-agent
SKILL=optional-skills/research/llm-wiki
FORK=${GITHUB_REPOSITORY:-mau-agent-collab/hermes-agent}
ASSIGNEE=maubuschi
SELF=.github/workflows/okf-upstream-check.yml

# Sets base, main and newest (full commit SHAs) and report. newest stays empty if the skill is unchanged.
compare_skill() {
  local trees base_tree main_tree changes known
  if [ -n "$1" ]; then
    base=$(gh api "repos/$UPSTREAM/commits/$1" --jq .sha)
  else
    base=$(gh api "repos/$FORK/compare/${UPSTREAM%/*}:main...okf?per_page=1" --jq .merge_base_commit.sha)
  fi
  main=$(gh api "repos/$UPSTREAM/commits/main" --jq .sha)
  newest=""

  # GraphQL gives null for a missing folder, so it can't be confused with a failed request.
  trees=$(gh api graphql -f owner="${UPSTREAM%/*}" -f name="${UPSTREAM#*/}" -f base="$base:$SKILL" -f main="$main:$SKILL" -f query='
    query($owner: String!, $name: String!, $base: String!, $main: String!) {
      repository(owner: $owner, name: $name) {
        base: object(expression: $base) { oid }
        main: object(expression: $main) { oid }
      }
    }' --jq '.data.repository | "\(.base.oid // "none") \(.main.oid // "none")"')
  read -r base_tree main_tree <<<"$trees"
  if [ "$base_tree" = none ]; then
    echo "STOP: $SKILL does not exist at the base $base. Pass a base that has it." >&2
    return 1
  fi
  if [ "$base_tree" = "$main_tree" ]; then
    report="upstream unchanged: $SKILL is the same at the base $base and on main $main"
    return
  fi

  # Commit messages are other people's text: in backticks, an @name in them notifies nobody.
  changes=$(gh api --paginate "repos/$UPSTREAM/commits?sha=$main&path=$SKILL&per_page=100" --jq '
    .[] | (.commit.message | split("\n")[0] | gsub("[`\r]"; "")) as $subject
    | "\(.sha) - [\(.sha[:10])](\(.html_url)) \(.commit.committer.date[:10]) `\($subject)`"')
  known=$(gh api --paginate "repos/$UPSTREAM/commits?sha=$base&path=$SKILL&per_page=100" --jq '.[].sha')
  changes=$(grep -vF -- "$known" <<<"$changes") || {
    echo "STOP: $SKILL differs between $base and $main, but no commit explains it. Compare them by hand." >&2
    return 1
  }
  newest=${changes%% *}

  report="Upstream changed the \`llm-wiki\` skill after the commit this fork is based on. Port it with UPSTREAM §5."
  if [ "$main_tree" = none ]; then
    report="Upstream moved or removed the \`llm-wiki\` skill: \`$SKILL\` is gone from its \`main\`. Port it with UPSTREAM §5."
  fi
  report+="

- Newest change: $newest
- The fork's base: $base
- Diff of the whole repository: https://github.com/$UPSTREAM/compare/$base...$main
- Diff of the skill, in a clone: \`git diff $base $main -- $SKILL\`

Upstream's commits to the skill since the base, newest first:

$(cut -d' ' -f2- <<<"$changes")"
}

# Do nothing if an issue with this label, open or closed as <states> says, already contains <key>.
# Otherwise update the open one, or open a new one.
file_issue() {   # <label> <states: open|all> <key> <title> <body> <comment for an update>
  local label=$1 states=$2 key=$3 title=$4 body=$5 comment=$6 issues open
  issues=$(KEY=$key gh api --paginate "repos/$FORK/issues?labels=$label&state=$states&per_page=100" \
    --jq '.[] | "\(.state) \(.body // "" | contains(env.KEY)) \(.number)"')
  if [[ $issues == *" true "* ]]; then return; fi
  open=$(awk '$1 == "open" { print $3; exit }' <<<"$issues")
  if [ -n "$open" ]; then
    # An edit alone notifies nobody. The comment goes first: once the body has the key, later runs do nothing.
    gh api "repos/$FORK/issues/$open/comments" -f body="$comment" --silent
    gh api -X PATCH "repos/$FORK/issues/$open" -f body="$body" --silent
  else
    gh label create "$label" -R "$FORK" --color FBCA04 --force >/dev/null
    gh api "repos/$FORK/issues" -f title="$title" -f body="$body" -f "labels[]=$label" -f "assignees[]=$ASSIGNEE" --silent
  fi
}

# Disables every active workflow but this one. Sets failed=1 if one stays active for a reason other than a refused token.
disable_inherited() {
  local active id path error list disabled=() refused=()
  active=$(gh api --paginate "repos/$FORK/actions/workflows?per_page=100" \
    --jq '.workflows[] | select(.state == "active") | "\(.id) \(.path)"')
  while read -r id path; do
    if [ -z "$id" ] || [ "$path" = "$SELF" ]; then continue; fi
    if error=$(gh api -X PUT "repos/$FORK/actions/workflows/$id/disable" 2>&1); then
      disabled+=("\`$path\`")
    elif [[ $error == *"Resource not accessible"* ]]; then
      refused+=("\`$path\`")
    else
      echo "Could not disable $path (the next run tries again): $error" >&2
      failed=1
    fi
  done <<<"$active"

  if [ ${#disabled[@]} -gt 0 ]; then echo "Disabled ${#disabled[@]} inherited workflows: ${disabled[*]}"; fi
  if [ ${#refused[@]} -gt 0 ]; then
    list="Still active: ${refused[*]}."
    echo "The token may not disable workflows. $list"
    file_issue inherited-workflows open "$list" "Workflows inherited from upstream are active" \
      "The check may not disable these workflows. Disable them by hand, as UPSTREAM §4 describes.

$list" "The list of active workflows has changed. $list"
  fi
}

workflow=""
if [ "${1:-}" = --workflow ]; then workflow=1; shift; fi
if [ $# -gt 1 ] || [[ ${1:-} == -* ]]; then
  echo "usage: check-upstream.sh [<base commit>] | --workflow" >&2
  exit 2
fi

failed=0
if [ -n "$workflow" ]; then
  disable_inherited   # not in an `if` or `||`: that would switch off `set -e` inside it
  echo
fi

compare_skill "${1:-}"
echo "$report"
if [ -n "$workflow" ] && [ -n "$newest" ]; then
  file_issue upstream-sync all "$newest" "Upstream changed the llm-wiki skill" "$report" \
    "Upstream changed the skill again. Newest change: $newest"
fi
exit $failed
