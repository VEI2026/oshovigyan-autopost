#!/usr/bin/env bash
# Commit and push state/ (posted.json, token) so the next run never repeats a post.
git config user.name "oshovigyan-bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add -A state/
git diff --cached --quiet && exit 0
git commit -m "Record post $(date -u +%F)"
for i in 1 2 3 4 5; do
  git pull --rebase origin main && git push && exit 0
  sleep $((i * 10))
done
echo "::error::Could not save state/posted.json. Fix before the next run or a post may repeat."
exit 1
