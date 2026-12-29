#!/bin/bash
# Adds YAML frontmatter to all docs/*.md files that don't already have it.
# Extracts the title from the first markdown heading (# Title).
# This is backward-compatible — GitHub/GitLab markdown renders frontmatter gracefully.
#
# Every page also declares the deployments it applies to (see
# docs/deployment-options.md and lma-ai-stack/test/test_docs_deployment_frontmatter.py):
#   deployment: [cloud]          needs a CloudFormation stack (the default given here)
#   deployment: [local]          the local deployment only (make local-up)
#   deployment: [cloud, local]   both; say how a local deployment differs in a :::local note
# A page without the field gets the default, with a warning to check it.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DOCS_DIR="$PROJECT_ROOT/docs"

echo "📝 Adding frontmatter to documentation files..."

DEFAULT_DEPLOYMENT="[cloud]"
# Pages the deployment field is not required on (the same list as
# NO_DEPLOYMENT_FIELD in lma-ai-stack/test/test_docs_deployment_frontmatter.py).
NO_DEPLOYMENT_FIELD=" local-mode.md "

count=0
skipped=0
defaulted=0

for md_file in "$DOCS_DIR"/*.md; do
    filename=$(basename "$md_file")
    
    # Check if file already has frontmatter (starts with ---)
    first_line=$(head -n 1 "$md_file")
    if [ "$first_line" = "---" ]; then
        # Frontmatter is the lines up to the second "---".
        if [[ "$NO_DEPLOYMENT_FIELD" != *" $filename "* ]] && \
            ! awk 'NR > 1 && /^---$/ { exit } /^deployment:/ { found = 1 } END { exit !found }' "$md_file"; then
            awk -v value="$DEFAULT_DEPLOYMENT" 'NR > 1 && /^---$/ && !done { print "deployment: " value; done = 1 } { print }' \
                "$md_file" > "$md_file.tmp"
            mv "$md_file.tmp" "$md_file"
            echo "   ⚠️  $filename: added deployment: $DEFAULT_DEPLOYMENT; check it applies"
            defaulted=$((defaulted + 1))
            continue
        fi
        echo "   ⏭️  $filename (already has frontmatter)"
        skipped=$((skipped + 1))
        continue
    fi
    
    # Extract title from first markdown heading
    title=$(grep -m 1 '^# ' "$md_file" | sed 's/^# //')
    
    if [ -z "$title" ]; then
        # Fallback: use filename without extension
        title=$(basename "$md_file" .md | sed 's/-/ /g' | sed 's/\b\(.\)/\u\1/g')
    fi
    
    # Escape any quotes in the title
    escaped_title=$(echo "$title" | sed "s/'/\\\\'/g")
    
    # Create temp file with frontmatter prepended
    {
        echo "---"
        echo "title: \"$escaped_title\""
        echo "deployment: $DEFAULT_DEPLOYMENT"
        echo "---"
        echo ""
        cat "$md_file"
    } > "$md_file.tmp"
    
    mv "$md_file.tmp" "$md_file"
    echo "   ✅ $filename → \"$title\""
    count=$((count + 1))
done

echo ""
echo "✨ Done! Added frontmatter to $count files, a default deployment to $defaulted, skipped $skipped."
[ $((count + defaulted)) -gt 0 ] && echo "   💡 New frontmatter says deployment: $DEFAULT_DEPLOYMENT; change it where the page applies to a local deployment."
exit 0
