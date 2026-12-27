#!/bin/zsh
# One-time setup on the always-on Mac. Run from the repo root:  zsh deploy/setup_mac.sh
# Re-running is safe.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
UV="$(command -v uv || true)"
[[ -z "$UV" ]] && { echo "Install uv first: brew install uv"; exit 1; }

echo "==> Installing Python deps"
"$UV" sync --project "$REPO"

[[ -f "$REPO/.env" ]] || { cp "$REPO/.env.example" "$REPO/.env"; chmod 600 "$REPO/.env"; echo "Created .env: fill it in."; }
mkdir -p "$REPO/secrets" "$REPO/data"; chmod 700 "$REPO/secrets"

echo "==> Power settings (needs your password): never sleep, wake on network, restart after power loss"
sudo pmset -a sleep 0 disksleep 0 womp 1 autorestart 1 || echo "   skipped pmset"

AGENTS="$HOME/Library/LaunchAgents"; mkdir -p "$AGENTS"
install_plist() {  # $1 = file name, $2 = hermes command (optional)
  local src="$REPO/deploy/launchd/$1" dst="$AGENTS/$1"
  sed -e "s#__UV__#$UV#g" -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" -e "s#__HERMES_CMD__#${2:-}#g" "$src" > "$dst"
  launchctl bootout "gui/$(id -u)" "$dst" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$dst"
  echo "   loaded $1"
}

echo
read "SCHED?Who schedules the orchestrator? [h]ermes (recommended) / [l]aunchd: "
if [[ "${SCHED:-h}" == l* ]]; then
  install_plist com.daccotta.orchestrator.plist
else
  echo "   Create the Hermes schedules from deploy/hermes/jobs.md."
fi

read "HCMD?Command that starts Hermes on this Mac (blank to skip, e.g. 'hermes gateway'): "
if [[ -n "${HCMD:-}" ]]; then
  install_plist com.daccotta.hermes.plist "$HCMD"
fi

echo
echo "==> Manual steps left (see README 'Always-on Mac'):"
echo "   - System Settings > Users & Groups > Automatically log in as: this user (needs FileVault off)"
echo "   - System Settings > General > Software Update > Automatic updates: don't auto-install macOS updates"
echo "   - Keep Chrome open and logged in to LinkedIn / Wellfound / Cutshort"
echo "   - Run: uv run daccotta doctor"
