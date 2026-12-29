#!/bin/sh
# Prepare an isolated 1920x1200 UTM guest template from a stopped MacArena.utm bundle.
# Run inside a macOS Terminal window with Automation access to UTM:
#   sh scripts/macarena/make_template.sh <MacArena.utm> <work-dir> [ui-harness-dir] [template-name]
# After granting Accessibility and Screen Recording inside the guest, seal the stopped template:
#   sh scripts/macarena/make_template.sh finish <work-dir> [template-name]
set -eu
umask 077
export PATH="/Applications/UTM.app/Contents/MacOS:$PATH"
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -x "$HERE/../../.venv/bin/python" ]; then
  PY="$HERE/../../.venv/bin/python"
else
  PY=python3
fi

guest_ip() {
  i=0
  while [ "$i" -lt 60 ]; do
    IP=$(utmctl ip-address "$NAME" 2>/dev/null | grep -m1 -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' || true)
    if [ -n "$IP" ]; then
      return 0
    fi
    i=$((i + 1))
    sleep 3
  done
  echo "Unable to resolve guest IP for $NAME" >&2
  exit 1
}

ssh_guest() {
  /usr/bin/ssh -T -i "$WORK/guest_key" \
    -o IdentitiesOnly=yes \
    -o BatchMode=yes \
    -o StrictHostKeyChecking=accept-new \
    -o "UserKnownHostsFile=$WORK/guest_known_hosts" \
    -o LogLevel=ERROR \
    "admin@$IP" "$@"
}

if [ "${1:-}" = "finish" ]; then
  [ "$#" -ge 2 ] && [ "$#" -le 3 ] || exit 2
  WORK=$2
  NAME=${3:-LiveStageMacArena}
  VM="$WORK/templates/$NAME.utm"
  "$PY" -I -c "import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location('r', sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.validate_utm_template(pathlib.Path(sys.argv[2]))" "$HERE/run.py" "$VM"
  guest_ip
  ssh_guest 'test "$(/usr/sbin/sysctl -n hw.model)" != "" && sudo -n sh -c "mkdir -p /etc/ssh/sshd_config.d /etc/sudoers.d && printf \"PermitRootLogin prohibit-password\n\" > /etc/ssh/sshd_config.d/99-livestage-grader.conf && chmod 644 /etc/ssh/sshd_config.d/99-livestage-grader.conf && printf \"admin ALL=(ALL) NOPASSWD: ALL\n\" > /etc/sudoers.d/livestage-bootstrap && chmod 440 /etc/sudoers.d/livestage-bootstrap && chown -R root:wheel /opt/homebrew /usr/local 2>/dev/null || true && chmod -R go-w /opt/homebrew /usr/local 2>/dev/null || true" && rm -rf "$HOME/vm_files"; osascript -e "tell application \"System Settings\" to quit" || true'
  sleep 2
  utmctl stop "$NAME"
  i=0
  while [ "$i" -lt 45 ]; do
    if utmctl status "$NAME" | grep -qi stopped; then
      "$PY" -I -c "import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location('r', sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.validate_utm_template(pathlib.Path(sys.argv[2]))" "$HERE/run.py" "$VM"
      echo "Template $NAME sealed and stopped."
      exit 0
    fi
    i=$((i + 1))
    sleep 2
  done
  echo "Template $NAME did not stop cleanly" >&2
  exit 1
fi

[ "$#" -ge 2 ] && [ "$#" -le 4 ] || exit 2
SRC=$1
WORK=$2
HARNESS=${3:-}
NAME=${4:-LiveStageMacArena}
VM="$WORK/templates/$NAME.utm"
if [ -e "$VM" ]; then
  echo "Template already exists: $VM" >&2
  exit 1
fi
# Reject source bundles with symlinks, host shares, or external storage BEFORE copying.
"$PY" -I -c "import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location('r', sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.validate_utm_template(pathlib.Path(sys.argv[2]), allow_pre_seal_clipboard=True)" "$HERE/run.py" "$SRC"
mkdir -p "$WORK/templates"
cp -cR "$SRC" "$VM"
"$PY" -I -c "import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location('r', sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.sanitize_and_seal_utm_template(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), name=sys.argv[4])" "$HERE/run.py" "$SRC" "$VM" "$NAME"

if [ ! -f "$WORK/guest_key" ]; then
  ssh-keygen -q -t ed25519 -N "" -C livestage-macarena-guest -f "$WORK/guest_key"
fi
open -a UTM "$VM"
i=0
while [ "$i" -lt 30 ]; do
  if utmctl list | grep -q " $NAME\$"; then
    break
  fi
  i=$((i + 1))
  sleep 2
done
utmctl start "$NAME"
guest_ip
echo "Started $NAME at $IP; install $WORK/guest_key.pub for admin@$IP if not yet authorized."
if [ -n "$HARNESS" ] && [ -d "$HARNESS" ]; then
  ssh_guest 'mkdir -p "$HOME/.lexmount/ui-harness/bin"'
  (cd "$HARNESS" && tar -cf - bin/ui-harness -C desktop/macos "UI Harness Mac Tools.app") | \
    ssh_guest 'tar -xf - -C "$HOME/.lexmount/ui-harness"'
fi
echo "Grant required guest Accessibility and Screen Recording permissions, then run:"
echo "  sh $0 finish $WORK $NAME"
