#!/bin/bash
# Run on a Mac with the installed worker and a provisioned Linux KVM host.
set -euo pipefail
umask 077
video=
if [[ ${OSWORLD_RECORD_VIDEO:-0} == 1 ]]; then video=--record-video; fi
if [[ ${1:-} == --help || $# -lt 4 ]]; then
  echo "Usage: bash scripts/run-osworld.sh CHECKOUT WEB_CHECKOUT PRIVATE_DIR SSH_HOST [TASK_ID ...]"
  [[ ${1:-} == --help ]] && exit 0
  exit 2
fi
base=$(cd "$(dirname "$0")/.." && pwd)
worker="$base/.venv/worker/bin/python"
checkout=$1 web=$2 out=$3 host=$4
shift 4
[[ "$host" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$ ]] || exit 2
mkdir -p "$out"
full=0
ffmpeg=
runs=runs
mode=
if [[ ${OSWORLD_LEGACY_PANEL:-0} != 1 ]]; then
  runs=skydive-live
  mode=--skydive-only
  echo "Skydive only. For Freefall use scripts/osworld-local.sh on Ubuntu."
fi
if [[ ${OSWORLD_LIVE:-0} == 1 ]]; then
  [[ $# -gt 0 ]] || { echo "Specify task IDs for a live capture" >&2; exit 2; }
  [[ " $* " != *" 050 "* ]] || { echo "Task 050 disables recording" >&2; exit 2; }
  if [[ "$runs" == runs ]]; then runs=live-runs; fi
fi
if [[ $# == 0 ]]; then
  full=1
  set -- $(seq -f '%03g' 1 108)
fi
if [[ ! -d "$out/tasks" ]]; then
  "$worker" -I "$base/scripts/osworld-fetch.py" "$checkout" "$out" --tasks-only
fi
"$worker" -I -m livestage.osworld "$checkout" "$web" --tasks "$out/tasks" >"$out/plan.tmp" || {
  "$worker" -I "$base/scripts/osworld-fetch.py" "$checkout" "$out" --tasks-only
  "$worker" -I -m livestage.osworld "$checkout" "$web" --tasks "$out/tasks" >"$out/plan.tmp"
}
mv "$out/plan.tmp" "$out/plan.json"
finish() {
  if [[ "$runs" == skydive-live ]]; then
    "$worker" -I "$base/scripts/osworld-progress.py" "$out" --skydive-only --review
    return
  fi
  if [[ "$runs" == live-runs ]]; then
    if [[ -n "$video" ]]; then "$worker" -I -m livestage.osworld_compare "$out" "$@"; fi
    return
  fi
  "$worker" -I "$base/scripts/osworld-progress.py" "$out"
  if [[ $full == 1 ]];then
    "$worker" -I "$base/scripts/osworld-progress.py" "$out" --require-complete --review >"$out/review.tmp"
    mv "$out/review.tmp" "$out/review.json"
    "$worker" -I -m livestage.osworld_results "$out" >"$out/osworld-v21.tmp"
    mv "$out/osworld-v21.tmp" "$out/osworld-v21.json"
  fi
}
if "$worker" -I - "$out" "$runs" "$@" <<'PY'
import json,os,sys
from pathlib import Path
from livestage.osworld import pending
root=Path(sys.argv[1])
plan=json.loads((root/"plan.json").read_bytes())
remaining=[pending(plan,root/sys.argv[2],p,sys.argv[3:],confirm_guest=os.getenv("OSWORLD_CONFIRM_GUEST")=="1") for p in (("skydive",) if sys.argv[2]=="skydive-live" else ("skydive","freefall"))]
print("Remaining trials",sum(map(len,remaining)))
sys.exit(3 if any(remaining) else 0)
PY
then
  finish "$@"
  exit 0
else
  [[ $? == 3 ]] || exit 1
fi
if [[ "$runs" != runs && "$*" != "050" ]]; then
  ffmpeg=$(command -v "${OSWORLD_FFMPEG:-ffmpeg}") || { echo "Install FFmpeg" >&2; exit 2; }
  "$ffmpeg" -hide_banner -encoders 2>/dev/null | grep ' libx264 ' >/dev/null
fi
if [[ "$runs" == skydive-live ]]; then
  : "${DEEPSEEK_API_KEY:?Set DEEPSEEK_API_KEY for the judge and simulator}"
else
  : "${OPENAI_API_KEY:?Set OPENAI_API_KEY for the evaluator and Freefall}"
fi
"$worker" -I "$base/scripts/osworld-fetch.py" "$checkout" "$out"
unset HF_TOKEN
if [[ ! -x "$out/judge/bin/python" ]]; then uv venv --python 3.13 "$out/judge"; fi
uv pip install --python "$out/judge/bin/python" openai==1.102.0 pillow==13.0.0
bash "$base/scripts/osworld-build.sh" "$out/build"
remote=acttempo/osworld-v21
ssh -T -o BatchMode=yes "$host" "cd $remote && test -x v21/.venv/bin/python && test -f osworld-v2-ubuntu-x86.qcow2 && umask 077 && mkdir -p assets"
bash "$base/scripts/osworld-inputs.sh" "$out" "$host" "$@"
"$worker" -I "$base/scripts/osworld-batch.py" $mode $video ${ffmpeg:+--live "$ffmpeg"} "$checkout" "$out" "$host" "$@"
finish "$@"
