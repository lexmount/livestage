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

run_helper() {
  "$PY" -I -c "
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location('macarena_run', sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
action = sys.argv[2]
if action == 'check-source':
    mod.validate_utm_template(pathlib.Path(sys.argv[3]), allow_pre_seal_clipboard=True)
elif action == 'check-available':
    mod.ensure_utm_name_available(sys.argv[3])
elif action == 'sanitize':
    print(mod.sanitize_and_seal_utm_template(pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), name=sys.argv[5]))
elif action == 'resolve':
    req_stop = (len(sys.argv) > 4 and sys.argv[4] == 'stopped')
    u, _ = mod.resolve_registered_vm(pathlib.Path(sys.argv[3]), require_stopped=req_stop)
    print(u)
else:
    raise SystemExit(f'Unknown helper action: {action}')
" "$HERE/run.py" "$@"
}

guest_ip() {
  TARGET_UUID=$1
  i=0
  while [ "$i" -lt 60 ]; do
    IP=$(utmctl ip-address "$TARGET_UUID" 2>/dev/null | grep -m1 -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' || true)
    if [ -n "$IP" ]; then
      return 0
    fi
    i=$((i + 1))
    sleep 3
  done
  echo "Unable to resolve guest IP for $NAME ($TARGET_UUID)" >&2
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
  VM_UUID=$(run_helper resolve "$VM")
  guest_ip "$VM_UUID"
  ssh_guest '/bin/sh -eu' <<'EOF_SEAL'
set -eu
test -n "$(/usr/sbin/sysctl -n hw.model)"
sudo -n /bin/sh -eu <<'EOF_ROOT'
set -eu
umask 022
mkdir -p /etc/ssh/sshd_config.d /etc/sudoers.d
printf 'PermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/99-livestage-grader.conf
chown root:wheel /etc/ssh/sshd_config.d/99-livestage-grader.conf
chmod 644 /etc/ssh/sshd_config.d/99-livestage-grader.conf
printf 'admin ALL=(ALL) NOPASSWD: ALL\n' > /etc/sudoers.d/livestage-bootstrap
chown root:wheel /etc/sudoers.d/livestage-bootstrap
chmod 440 /etc/sudoers.d/livestage-bootstrap
/usr/sbin/visudo -cf /etc/sudoers >/dev/null
for d in /opt/homebrew /usr/local; do
  if [ -d "$d" ]; then
    chown -R root:wheel "$d"
    chmod -R go-w "$d"
  fi
done
EOF_ROOT
sudo -n true
sudo -n test -r /etc/ssh/sshd_config.d/99-livestage-grader.conf
sudo -n grep -qx 'PermitRootLogin prohibit-password' /etc/ssh/sshd_config.d/99-livestage-grader.conf
sudo -n test -r /etc/sudoers.d/livestage-bootstrap
sudo -n /usr/sbin/visudo -cf /etc/sudoers >/dev/null
test -x /sbin/pfctl
rm -rf "$HOME/vm_files"
if command -v osascript >/dev/null 2>&1; then
  osascript -e 'tell application "System Settings" to quit' >/dev/null 2>&1 || true
fi
EOF_SEAL
  sleep 2
  utmctl stop "$VM_UUID"
  i=0
  while [ "$i" -lt 45 ]; do
    if utmctl status "$VM_UUID" | grep -qi stopped; then
      _=$(run_helper resolve "$VM" stopped)
      echo "Template $NAME ($VM_UUID) sealed and stopped."
      exit 0
    fi
    i=$((i + 1))
    sleep 2
  done
  echo "Template $NAME ($VM_UUID) did not stop cleanly" >&2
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
run_helper check-source "$SRC"
run_helper check-available "$NAME"
mkdir -p "$WORK/templates"
cp -cR "$SRC" "$VM"
VM_UUID=$(run_helper sanitize "$SRC" "$VM" "$NAME")

if [ ! -f "$WORK/guest_key" ]; then
  ssh-keygen -q -t ed25519 -N "" -C livestage-macarena-guest -f "$WORK/guest_key"
fi
open -a UTM "$VM"
REGISTERED=""
i=0
while [ "$i" -lt 30 ]; do
  if REGISTERED=$(run_helper resolve "$VM" 2>/dev/null) && [ "$REGISTERED" = "$VM_UUID" ]; then
    break
  fi
  REGISTERED=""
  i=$((i + 1))
  sleep 2
done
if [ "$REGISTERED" != "$VM_UUID" ]; then
  echo "Timed out waiting for UTM to register $VM ($VM_UUID)" >&2
  exit 1
fi
utmctl start "$VM_UUID"
guest_ip "$VM_UUID"
echo "Started $NAME ($VM_UUID) at $IP; install $WORK/guest_key.pub for admin@$IP if not yet authorized."
if [ -n "${LEX_MAC_GUEST:-}" ]; then
  test -x "$LEX_MAC_GUEST"
  ssh_guest 'set -eu; umask 077; cat > "$HOME/livestage-macarena-guest"; chmod 700 "$HOME/livestage-macarena-guest"' < "$LEX_MAC_GUEST"
fi
if [ -n "$HARNESS" ] && [ -d "$HARNESS" ]; then
  ssh_guest 'mkdir -p "$HOME/.lexmount/ui-harness/bin"'
  (cd "$HARNESS" && tar -cf - bin/ui-harness -C desktop/macos "UI Harness Mac Tools.app") | \
    ssh_guest 'tar -xf - -C "$HOME/.lexmount/ui-harness"'
fi
echo "Grant required guest Accessibility and Screen Recording permissions, then run:"
echo "  sh $0 finish $WORK $NAME"
