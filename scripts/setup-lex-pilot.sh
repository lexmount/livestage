#!/bin/bash
# Run on a provisioned Ubuntu OSWorld host, with both source checkouts available.
set -euo pipefail
umask 077
if [[ $# != 1 || $1 == --help ]]; then
  echo "Usage: bash scripts/setup-lex-pilot.sh FREEFALL_CHECKOUT"
  exit 0
fi
source_dir=$(cd "$1" && pwd)
base=$(cd "$(dirname "$0")/.." && pwd)
root="$HOME/acttempo/osworld-v21"
dest="$root/direct-pilot/lex040"
rev=e2644207c196d70f737a4a4260e30a34baefe470
test "$(git -C "$source_dir" rev-parse HEAD)" = "$rev"
test -r /dev/kvm
test -r "$root/osworld-v2-ubuntu-x86.qcow2"
test -r "$root/asset-hashes.json"
mkdir -p "$dest"
cd "$dest"
mkdir source runner-desktop
git -C "$source_dir" archive "$rev" | tar -xf - -C source
uv venv --python 3.13 env
uv pip install --python env/bin/python --no-deps ./source
uv pip install --python env/bin/python httpx==0.29.0 websockets==15.0.1 \
  msgpack==1.2.4 python-dotenv==1.2.5 pillow==13.0.0
uv pip install --python env/bin/python --no-deps "$base"
cp -R "$base"/{docs,scripts,livestage} runner-desktop/
env/bin/python -I -m livestage.osworld "$root/v21" "$root/v21-web" --tasks "$root/tasks" >plan.json
env/bin/python -I runner-desktop/scripts/lex-pilot.py B 013 --check >/dev/null
