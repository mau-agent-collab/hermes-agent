#!/usr/bin/env bash
# From the repo root: has llmwiki.py changed since the last release without a new __version__?
set -euo pipefail
S=optional-skills/research/llm-wiki-okf
prev=${1:-$(git tag -l 'okf-*' --sort=-v:refname | sed -n 1p)}
skill=$(sed -n 's/^  version: "\(.*\)"$/\1/p' "$S/SKILL.md")
tool=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$S/tools/llmwiki.py")

size() {   # <file> <target>: tokens = characters / 4 (D29); reports, never stops
  local n=$(( $(LC_ALL=C.UTF-8 wc -m < "$1") / 4 )) note=""
  if [ "$n" -gt "$2" ]; then note="  OVER TARGET"; fi
  echo "size: $n of $2 tokens  ${1#"$S"/}$note"
}
size "$S/SKILL.md" 4500      # ROLLOUT §4: 2.2 4250, 2.3 3800, Phase 3 4000
size "$S/assets/vault/SCHEMA.md" 2000
for f in "$S"/references/okf-*.md; do
  if [ -e "$f" ]; then size "$f" 1000; fi
done

if git diff --quiet "$prev" HEAD -- "$S/tools/llmwiki.py"; then
  echo "OK: script unchanged since $prev, stays $tool"
elif [ "$tool" = "$skill" ]; then
  echo "OK: script changed since $prev, version $tool"
else
  echo "STOP: script changed since $prev but says $tool; the skill is $skill"; exit 1
fi
