#!/bin/bash
# Freefall drives a fresh KVM guest from its Ubuntu host, without a browser or SSH.
set -euo pipefail
umask 077
video=
if [[ ${OSWORLD_RECORD_VIDEO:-0} == 1 ]]; then video=--record-video; fi
case ${1:-} in
  031|032) version=$1 ;;
  *) echo "Usage: bash scripts/osworld-local.sh 031|032 PRIVATE_DIR [TASK_ID ...]" >&2; exit 2 ;;
esac
: "${OPENAI_API_KEY:?Set OPENAI_API_KEY for Freefall and model grading}"
[[ $(uname -s) == Linux && -r /dev/kvm ]]
base=$(cd "$(dirname "$0")/.." && pwd)
root="$HOME/acttempo/osworld-v21"
test -x "$root/v21/.venv/bin/python"
ffmpeg=$(command -v ffmpeg)
"$ffmpeg" -hide_banner -encoders 2>/dev/null | grep ' libx264 ' >/dev/null
mkdir -p "${2:?private output directory}"
out=$(cd "$2" && pwd)
shift 2
cases=()
for uid in "$@"; do
  [[ $uid =~ ^[0-9]{3}$ && 10#$uid -ge 1 && 10#$uid -le 108 ]] || exit 2
  cases+=(--case "$uid")
done
worker="$out/worker-$version/bin/python"
if [[ ! -x "$worker" ]]; then uv venv --python 3.13 "$out/worker-$version"; fi
requirement=$(head -1 "$base/freefall-$version.txt" | sed 's/freefall\[voice\]/freefall/')
uv pip install --python "$worker" "$requirement"
uv pip install --python "$worker" --no-deps "$base"
"$worker" -I "$base/scripts/osworld-fetch.py" "$root/v21" "$out"
unset HF_TOKEN
"$worker" -I -m livestage.osworld "$root/v21" "$root/v21-web" --tasks "$out/tasks" >"$out/plan.tmp"
mv "$out/plan.tmp" "$out/plan.json"
if (($# == 0)); then set -- $(seq -f '%03g' 1 108); fi
bash "$base/scripts/osworld-inputs.sh" "$out" local "$@"
exec "$worker" -I "$base/scripts/freefall-round.py" ubuntu "$root" "$out/$version" --worker "$worker" \
  --seconds 3600 --host local --plan "$out/plan.json" --checkout "$root/v21" --judge "$root/v21/.venv/bin/python" \
  --ffmpeg "$ffmpeg" $video "${cases[@]}"
