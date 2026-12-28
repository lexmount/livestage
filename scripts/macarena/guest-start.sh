#!/bin/sh
# Runs inside the disposable macOS guest VM to launch MacArena's evaluation server on port 5000.
set -eu
cd "$HOME"
case "$(/usr/sbin/sysctl -n hw.model 2>/dev/null || true)" in
  VirtualMac*) ;;
  *) echo "Refusing to start guest server outside a macOS virtual machine" >&2; exit 1 ;;
esac
defaults write com.apple.Terminal NSQuitAlwaysKeepsWindows -bool false 2>/dev/null || true
rm -rf "$HOME/Library/Saved Application State/com.apple.Terminal.savedState" 2>/dev/null || true
cat > "$HOME/vm_files/start-server.command" <<'COMMAND'
#!/bin/zsh
export PATH="/opt/homebrew/Caskroom/miniconda/base/envs/server/bin:/opt/homebrew/Caskroom/miniconda/base/bin:/opt/homebrew/bin:$PATH"
export CONDA_ALWAYS_YES=true
cd "$HOME"
exec > "$HOME/vm_files/server.log" 2>&1
exec /opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python3 ./vm_files/server/main.py
COMMAND
chmod 700 "$HOME/vm_files/start-server.command"
open -gj -a Terminal "$HOME/vm_files/start-server.command"
i=0
while [ "$i" -lt 75 ]; do
  if [ "$(curl -fsS --max-time 2 http://127.0.0.1:5000/platform 2>/dev/null || true)" = "Darwin" ]; then
    osascript -e 'tell application "System Events" to set visible of process "Terminal" to false' 2>/dev/null || true
    echo "=== Activating Conda environment and running main script ==="
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done
tail -n 6 "$HOME/vm_files/server.log" 2>/dev/null || true
exit 1
