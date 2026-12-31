#!/bin/bash
set -euo pipefail
base=$(cd "$(dirname "$0")/.." && pwd)
out=$1 host=$2
shift 2
target="$host:acttempo/osworld-v21"
if [[ $host == local ]]; then target="$HOME/acttempo/osworld-v21"; fi
if [[ " $* " == *" 064 "* || " $* " == *" 033 "* ]]; then
  bash "$base/scripts/osworld-libero.sh" "$out/git-cache" "$host"
fi
if [[ " $* " == *" 105 "* || " $* " == *" 106 "* ]]; then
  slicer="$out/Slicer-5.6.2.tar.gz"
  if [[ ! -f "$slicer" ]]; then
    curl --fail --location --retry 3 --output "$slicer.part" 'https://download.slicer.org/download?version=5.6.2&os=linux&stability=release'
    echo "4898c99915f132b8ca202a04eb49d9b60890b8535d6c772333a76531707fb491  $slicer.part" | shasum -a 256 -c -
    mv "$slicer.part" "$slicer"
  fi
  echo "4898c99915f132b8ca202a04eb49d9b60890b8535d6c772333a76531707fb491  $slicer" | shasum -a 256 -c -
  rsync -rt --checksum "$slicer" "$target/"
fi
rsync -rt --checksum --exclude='*.part' "$out/assets/" "$target/assets/"
rsync -rt --checksum "$out"/tasks/task_*.py "$target/v21/evaluation_examples/task_class/"
rsync -rt --checksum "$base/scripts/osworld-guest.py" "$base/scripts/osworld-host.sh" "$base/scripts/osworld-focus.py" "$target/"
