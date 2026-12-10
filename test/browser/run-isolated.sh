#!/usr/bin/env bash
# Copy current tracked + nonignored files (including uncommitted changes), then
# give Chromium and Quart a new writable workspace, HOME and loopback namespace.
set -euo pipefail

: "${ASTRBOT_PAGE_SDK:?Point to the isolated AstrBot SDK}"
: "${IMAGO_BROWSER_PYTHON:?Point to the isolated development virtualenv Python}"

repo=$(git rev-parse --show-toplevel)
sdk=$(realpath -e -- "$ASTRBOT_PAGE_SDK")
dashboard=$(dirname "$sdk")/../../dashboard/src
frame_default=$dashboard/components/plugins/PluginViewFrame.vue
if [[ ! -f $frame_default ]]; then
  frame_default=$dashboard/views/PluginViewPage.vue
fi
frame=$(realpath -e -- "${ASTRBOT_PLUGIN_VIEW_FRAME:-$frame_default}")
# Keep the virtualenv's executable path (do not realpath its Python symlink).
python="$IMAGO_BROWSER_PYTHON"
playwright=${IMAGO_BROWSER_PLAYWRIGHT:-/opt/pw-mcp/node_modules/playwright-core}
chrome=${IMAGO_BROWSER_CHROMIUM:-$HOME/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome}
for input in "$python" "$playwright" "$chrome"; do
  [[ $input == /* && -e $input ]] || { printf 'Invalid absolute development path: %s\n' "$input" >&2; exit 1; }
done

scratch=$(mktemp -d /tmp/imago-browser.XXXXXXXX)
printf 'Browser sandbox: %s\n' "$scratch"
mkdir "$scratch"/{checkout,home,tmp}
# Stage from filesystem contents, not a Git worktree or symlinks back to it.
git -C "$repo" ls-files -z --cached --others --exclude-standard --deduplicate \
  | rsync -a --no-links --ignore-missing-args --from0 --files-from=- -- "$repo/" "$scratch/checkout/"
cd "$scratch/checkout"

unshare --net --fork --kill-child sh -c '
  set -eu
  ip link set lo up
  binary_path=$1 scratch=$2 sdk=$3 frame=$4 python=$5 playwright=$6 chrome=$7 debug=$8
  shift 8
  exec env -i PATH="$binary_path" LANG=C.UTF-8 HOME="$scratch/home" TMPDIR="$scratch/tmp" \
    ASTRBOT_ROOT="$scratch/data" ASTRBOT_PAGE_SDK="$sdk" ASTRBOT_PLUGIN_VIEW_FRAME="$frame" \
    IMAGO_BROWSER_PYTHON="$python" IMAGO_BROWSER_PLAYWRIGHT="$playwright" IMAGO_BROWSER_CHROMIUM="$chrome" \
    IMAGO_BROWSER_DEBUG="$debug" node test/browser/run.cjs "$@"
' _ "$PATH" "$scratch" "$sdk" "$frame" "$python" "$playwright" "$chrome" "${IMAGO_BROWSER_DEBUG:-0}" "$@"
