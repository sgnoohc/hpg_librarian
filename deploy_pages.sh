#!/bin/bash
# deploy_pages.sh - Publish the dashboard and data to GitHub Pages (gh-pages branch).
#
# gh-pages is rebuilt as ONE fresh commit on every deploy and force-pushed, so
# it never accumulates history. Committing the data on top of the branch every
# 10 minutes (~140 deploys/day, 0.5-1.4 MB each) had grown the repo to 2.4 GB
# by 2026-12. Nothing needs the old copies: the permanent record is
# gpu_usage/*.csv in this directory. Pushing to gh-pages triggers
# .github/workflows/deploy-pages.yml, which publishes the site.

set -e

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
REMOTE=$(git -C "$DIR" remote get-url origin)
SITE=$(mktemp -d /tmp/librarian-gh-pages-XXXXXX)
trap 'rm -rf "$SITE"' EXIT

# Site content: page, per-QoS data, finer Snapshot files (fetched on demand),
# monthly GPU CSVs, storage dashboard JSON (not its history CSVs, color map
# or people file), GPU weather and GPU utilization JSON (not their CSVs), and the Pages
# workflow (workflows fire from the branch that receives the push).
cp "$DIR/dashboard/index.html" "$SITE/"
cp "$DIR"/data_*.json "$SITE/"
mkdir -p "$SITE/snap" "$SITE/gpu_usage" "$SITE/storage" "$SITE/.github/workflows"
cp "$DIR"/snap/*.json "$SITE/snap/" 2>/dev/null || true
cp "$DIR"/gpu_usage/*.csv "$SITE/gpu_usage/" 2>/dev/null || true
cp "$DIR"/storage/*.json "$SITE/storage/" 2>/dev/null || true
rm -f "$SITE"/storage/*_colors.json "$SITE"/storage/*_people.json
cp "$DIR/gpu_weather/gpu_weather.json" "$SITE/" 2>/dev/null || true
cp "$DIR/gpu_util/gpu_util.json" "$SITE/" 2>/dev/null || true
cp "$DIR/.github/workflows/deploy-pages.yml" "$SITE/.github/workflows/"

cd "$SITE"
git init -q -b gh-pages
git add -A
git -c user.name="$(git -C "$DIR" config user.name)" -c user.email="$(git -C "$DIR" config user.email)" \
    commit -q -m "Update dashboard data $(date '+%Y-%m-%d %H:%M')"
git push -q --force "$REMOTE" gh-pages:gh-pages
echo "deployed gh-pages $(git rev-parse --short HEAD) ($(du -sh --exclude=.git . | cut -f1)) at $(date '+%H:%M:%S')"
