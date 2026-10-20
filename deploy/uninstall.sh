#!/usr/bin/env bash
# Tar bort den fristående viska-remote-servern (idempotent). Kör:  sudo ./server/deploy/uninstall.sh
# Rör ALDRIG Viskas modellfiler (~/.local/share/viska) eller Viska Desktop.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Kör med sudo:  sudo $0" >&2
  exit 1
fi

PREFIX=/opt/viska-remote
ETC=/etc/viska-remote
STATE=/var/lib/viska-remote
SVC_USER=viska-remote
UNIT=/etc/systemd/system/viska-remote.service
DROPIN_DIR=/etc/systemd/system/viska-remote.service.d
PORT_DEFAULT=8765

say() { printf '\n==> %s\n' "$*"; }

ask() { # ask "fråga" -> 0 vid ja; utan terminal svaras nej
  local a=""
  if [ -t 0 ]; then read -r -p "$1 [j/N] " a || true; fi
  case "$a" in j|J|ja|Ja|y|Y|yes) return 0 ;; *) return 1 ;; esac
}

# ---- tjänsten ----------------------------------------------------------------
say "Stoppar och inaktiverar viska-remote.service"
systemctl disable --now viska-remote.service 2>/dev/null || true
systemctl reset-failed viska-remote.service 2>/dev/null || true

say "Tar bort systemd-filer"
rm -f "$UNIT"
rm -rf "$DROPIN_DIR"
systemctl daemon-reload

# ---- Tailscale serve (endast om 443 pekar på viska-remote) ------------------------
if command -v tailscale >/dev/null 2>&1; then
  PORT=""
  [ -f "$ETC/env" ] && PORT="$(grep -E '^PORT=' "$ETC/env" | tail -1 | cut -d= -f2 || true)"
  PORT="${PORT:-$PORT_DEFAULT}"
  say "Tailscale serve"
  MATCH="$(tailscale serve status --json 2>/dev/null | python3 -c '
import json, sys
ports = {sys.argv[1], "8765"}
targets = {f"http://127.0.0.1:{p}" for p in ports} | {f"http://localhost:{p}" for p in ports}
try:
    data = json.load(sys.stdin)
except Exception:
    print("no"); raise SystemExit
for hostport, cfg in (data.get("Web") or {}).items():
    if not hostport.endswith(":443"):
        continue
    for h in (cfg.get("Handlers") or {}).values():
        if (h.get("Proxy") or "").rstrip("/") in targets:
            print("yes"); raise SystemExit
print("no")
' "$PORT" 2>/dev/null || echo no)"
  if [ "$MATCH" = yes ]; then
    tailscale serve --https=443 off || echo "VARNING: 'tailscale serve --https=443 off' misslyckades." >&2
  else
    echo "443-hanteraren pekar inte på viska-remote (eller saknas) – lämnas orörd."
  fi
else
  echo "tailscale saknas – hoppar över serve-steget."
fi

# ---- filer -------------------------------------------------------------------------
say "Tar bort $PREFIX"
rm -rf "$PREFIX"

if [ -d "$ETC" ]; then
  if ask "Ta bort $ETC (innehåller token och Ollama-nyckel)?"; then
    rm -rf "$ETC"; echo "Borttagen: $ETC"
  else
    echo "Behåller $ETC"
  fi
fi
if [ -d "$STATE" ]; then
  if ask "Ta bort $STATE (tillstånd och ev. egen modellkopia)?"; then
    rm -rf "$STATE"; echo "Borttagen: $STATE"
  else
    echo "Behåller $STATE"
  fi
fi

# ---- systemanvändare ----------------------------------------------------------------
if id "$SVC_USER" >/dev/null 2>&1; then
  say "Tar bort systemanvändaren $SVC_USER"
  userdel "$SVC_USER" 2>/dev/null || echo "VARNING: kunde inte ta bort användaren $SVC_USER." >&2
fi

echo
echo "Klart. Viskas modellfiler i ~/.local/share/viska är orörda."
