#!/bin/bash
# Check that each Claude Code skill has the required structure:
#   1. YAML frontmatter (the file starts with ---)
#   2. a name: field in the frontmatter
#   3. a description: field with 2+ sentences, for activation context
#   4. a ## Examples section in the body (a warning only)
# A skill is a directory, .claude/skills/<name>/SKILL.md. A flat file fails.
#
# Usage: lint-skills.sh [files...]

set -euo pipefail

errors=0

for file in "$@"; do
  [[ "$file" != *".claude/skills/"* ]] && continue

  basename_file=$(basename "$file")
  grandparent=$(basename "$(dirname "$(dirname "$file")")")

  # Reject flat files directly in .claude/skills/
  dirname_file=$(basename "$(dirname "$file")")
  if [[ "$dirname_file" == "skills" && "$basename_file" == *.md ]]; then
    echo "ERROR: $file uses flat file format — convert to .claude/skills/$(basename "$file" .md)/SKILL.md" >&2
    errors=$((errors + 1))
    continue
  fi

  # Only validate SKILL.md entrypoints; skip supporting files
  [[ "$grandparent" != "skills" || "$basename_file" != "SKILL.md" ]] && continue

  first_line="$(head -1 "$file")"
  if ! grep -q '^---$' <<<"$first_line"; then
    echo "ERROR: $file missing YAML frontmatter (must start with ---)" >&2
    errors=$((errors + 1))
    continue
  fi

  if ! awk '/^---$/{n++} END{exit (n<2)}' "$file"; then
    echo "ERROR: $file missing closing '---' YAML frontmatter delimiter" >&2
    errors=$((errors + 1))
    continue
  fi

  # The frontmatter (between the first and second ---) without its YAML comment
  # lines. awk, not `grep -v '^#'`: grep exits 1 on an all-comment frontmatter,
  # which `set -e` turns into an abort of the whole linter.
  frontmatter=$(awk '/^---$/{n++; next} n==1 && !/^#/' "$file")

  if ! grep -q '^name:' <<<"$frontmatter"; then
    echo "ERROR: $file missing 'name:' in frontmatter" >&2
    errors=$((errors + 1))
  fi

  if ! grep -q '^description:' <<<"$frontmatter"; then
    echo "ERROR: $file missing 'description:' in frontmatter" >&2
    errors=$((errors + 1))
  fi

<<<<<<< local
  # `tr -dc` keeps only '.', so zero periods give an empty string, not a pipefail error.
  desc_block=$(awk '/^---$/{n++; next} n==1' "$file" | sed -n '/^description:/,/^[a-z]/p')
||||||| base
  # Check description is multi-sentence (at least 2 periods).
  # Extract description from frontmatter only (not body content).
  # `tr -dc` strips everything except '.', so a description with zero periods
  # still produces an empty (not failing) result — required under `pipefail`.
  desc_block=$(awk '/^---$/{n++; next} n==1' "$file" | sed -n '/^description:/,/^[a-z]/p')
=======
  # Check description is multi-sentence (at least 2 periods): its line plus any
  # continuation lines, stopping BEFORE the next top-level key so that key's
  # periods are not counted. `tr -dc` strips everything except '.', so a
  # description with zero periods still produces an empty (not failing) result.
  desc_block=$(awk '
    /^description:/ { indesc = 1; print; next }
    indesc && /^[A-Za-z][A-Za-z0-9_-]*:/ { indesc = 0 }
    indesc { print }
  ' <<<"$frontmatter")
>>>>>>> template
  periods=$(printf '%s' "$desc_block" | tr -dc '.')
  if [[ "${#periods}" -lt 2 ]]; then
    echo "ERROR: $file description too short — use 2-3 sentences with specific activation triggers" >&2
    errors=$((errors + 1))
  fi

  body=$(awk '/^---$/{n++; next} n>=2' "$file")
  if ! grep -q '^## Examples' <<<"$body"; then
    echo "WARN: $file missing '## Examples' section — consider adding 2-3 real input/output examples" >&2
  fi
done

[[ "$errors" -gt 0 ]] && exit 1 || exit 0
