#!/bin/bash
# Build the adapter outside the checkout. The Swift binary runs only in a VM.
set -euo pipefail
umask 077
if [[ $# != 2 || $1 == --help ]]; then
    echo "Usage: bash scripts/macarena/setup-lex.sh FREEFALL_CHECKOUT NEW_RUNTIME_DIRECTORY"
    exit 0
fi
base=$(cd "$(dirname "$0")/../.." && pwd)
src=$(cd "$1" && pwd)
rev=e2644207c196d70f737a4a4260e30a34baefe470
test "$(git -C "$src" rev-parse HEAD)" = "$rev"
mkdir "$2"
dest=$(cd "$2" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git -C "$src" archive "$rev" | tar -xf - -C "$tmp"
uv venv --python 3.13 "$dest/env"
py="$dest/env/bin/python"
# Resolve uv's version alias inside this new environment. Seatbelt grants
# access to the selected interpreter, not its sibling installations.
if [ -L "$py" ]; then
    ln -s "$("$py" -I -c 'import os,sys;print(os.path.realpath(sys.executable))')" "$py.direct"
    mv -f "$py.direct" "$py"
fi
uv pip install --python "$py" --no-deps "$tmp" "$base"
uv pip install --python "$py" httpx==0.29.0 pillow==13.0.0 websockets==15.0.1 msgpack==1.2.4 python-dotenv==1.2.5
# The historical desktop inventory pins the original guest source byte for byte.
# Adapt the display bounds only in the temporary MacArena build.
guest="$base/scripts/desktop/Guest.swift"
test "$(shasum -a 256 "$guest" | cut -d' ' -f1)" = "0079c9a3e954bcea98cf1cc137c3e42892a3cda2b2d7e6814b42b6a89acc0916"
sed -e 's/"1024"/"1280"/g' -e 's/1024/1920/g' -e 's/768/1200/g' "$guest" > "$tmp/Guest.swift"
MACOSX_DEPLOYMENT_TARGET=15.0 swiftc "$tmp/Guest.swift" -o "$dest/livestage-macarena-guest"
cp "$base/scripts/macarena/lex-adapter.py" "$dest/adapter.py"
cat > "$dest/adapter" <<'EOF'
#!/bin/sh
set -eu
here=$(dirname "$0")
exec "$here/env/bin/python" -IB "$here/adapter.py" "$@"
EOF
chmod 700 "$dest/adapter"
"$dest/adapter" --help
