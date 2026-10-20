#!/usr/bin/env bash
# Viska Remote installer (idempotent). Run on the GPU machine:  sudo ./deploy/install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Kör med sudo:  sudo $0" >&2
  exit 1
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(dirname "$HERE")"
PREFIX=/opt/viska-remote
VENV="$PREFIX/venv"
ETC=/etc/viska-remote
ENVFILE="$ETC/env"
STATE=/var/lib/viska-remote
SVC_USER=viska-remote
PORT_DEFAULT=8765

say() { printf '\n==> %s\n' "$*"; }

# ---- prerequisites ---------------------------------------------------------
PYTHON=""
for cand in python3.12 python3.13 python3.11 python3.14 python3; do
  if command -v "$cand" >/dev/null 2>&1 &&
     "$cand" -c 'import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] < (3,15) else 1)'; then
    PYTHON="$cand"; break
  fi
done
if [ -z "$PYTHON" ]; then
  echo "Hittar ingen Python 3.11-3.14. Installera t.ex.: sudo apt install python3 python3-venv" >&2
  exit 1
fi
command -v ffmpeg >/dev/null 2>&1 || echo "VARNING: ffmpeg saknas (behövs bara för POST /v1/audio/transcriptions): sudo apt install ffmpeg"
command -v nvidia-smi >/dev/null 2>&1 || echo "VARNING: nvidia-smi saknas. Är NVIDIA-drivrutinen installerad (>= 570 för RTX 5090)?"

# ---- user and directories --------------------------------------------------
say "Användare och kataloger"
if ! id "$SVC_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin "$SVC_USER"
fi
# GPU device nodes are usually world-accessible; add to video/render if present.
for g in video render; do getent group "$g" >/dev/null && usermod -aG "$g" "$SVC_USER" || true; done
install -d -m 0755 "$PREFIX" "$PREFIX/bin"
install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$STATE" "$STATE/models" "$STATE/hf"
install -d -m 0755 "$ETC"

# ---- python environment ----------------------------------------------------
say "Python-miljö ($PYTHON) i $VENV"
if [ ! -x "$VENV/bin/python" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PYTHON" "$VENV"
  else
    "$PYTHON" -m venv "$VENV"
  fi
fi
if command -v uv >/dev/null 2>&1; then
  PIP=(uv pip install --python "$VENV/bin/python")
else
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  PIP=("$VENV/bin/python" -m pip install)
fi

say "Installerar viska-remote och beroenden (faster-whisper, CTranslate2 >= 4.6)"
# CUDA 12 runtime libs for CTranslate2 (cuBLAS + cuDNN 9), same as Viska's GPU setup.
# RTX 5090 = Blackwell (sm_120): needs CTranslate2 >= 4.6 (built with CUDA 12.8).
"${PIP[@]}" "$SRC" "nvidia-cublas-cu12" "nvidia-cudnn-cu12==9.*"

# ---- launcher (mirrors Viska's /usr/bin/viska) -------------------------------
say "Startskript $PREFIX/bin/viska-remote-run"
cat > "$PREFIX/bin/viska-remote-run" <<'WRAP'
#!/bin/sh
venv=/opt/viska-remote/venv
cuda_libs=
for cuda_lib in "$venv"/lib/python*/site-packages/nvidia/cublas/lib \
                "$venv"/lib/python*/site-packages/nvidia/cudnn/lib; do
  if [ -d "$cuda_lib" ]; then
    cuda_libs="${cuda_libs:+$cuda_libs:}$cuda_lib"
  fi
done
if [ -n "$cuda_libs" ]; then
  export LD_LIBRARY_PATH="$cuda_libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
exec "$venv/bin/python" -m viska_remote "$@"
WRAP
chmod 0755 "$PREFIX/bin/viska-remote-run"

# ---- configuration ---------------------------------------------------------
say "Konfiguration $ENVFILE"
if [ ! -f "$ENVFILE" ]; then
  TOKEN="$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  OLLAMA_KEY="${OLLAMA_API_KEY:-}"
  if [ -z "$OLLAMA_KEY" ] && [ -t 0 ]; then
    read -r -p "Ollama Cloud API-nyckel (Enter = hoppa över, ingen korrekturläsning): " OLLAMA_KEY || true
  fi
  umask 077
  sed -e "s|^VISKA_REMOTE_TOKEN=.*|VISKA_REMOTE_TOKEN=$TOKEN|" \
      -e "s|^OLLAMA_API_KEY=.*|OLLAMA_API_KEY=$OLLAMA_KEY|" \
      "$HERE/env.example" > "$ENVFILE"
  echo "Skapade $ENVFILE med ny token."
else
  echo "$ENVFILE finns redan, lämnas orörd."
fi
chown root:root "$ENVFILE"
chmod 0600 "$ENVFILE"   # systemd reads it as root; nobody else can read the token
if grep -q '^OLLAMA_API_KEY=$' "$ENVFILE"; then
  echo "OBS: OLLAMA_API_KEY är tom. Fyll i den i $ENVFILE och kör: sudo systemctl restart viska-remote"
fi

# ---- systemd ---------------------------------------------------------------
say "systemd-tjänst"
install -m 0644 "$HERE/viska-remote.service" /etc/systemd/system/viska-remote.service
# Återanvänd Viska-appens redan nedladdade KB-Whisper Large CT2 om den finns (ingen dubbel nedladdning).
"$HERE/use-viska-model.sh" --auto || true
systemctl daemon-reload
systemctl enable viska-remote.service
systemctl restart viska-remote.service

# ---- tailscale ---------------------------------------------------------------
PORT="$(grep -E '^PORT=' "$ENVFILE" | tail -1 | cut -d= -f2)"
PORT="${PORT:-$PORT_DEFAULT}"
URL=""
if command -v tailscale >/dev/null 2>&1; then
  say "Tailscale serve (HTTPS 443 -> 127.0.0.1:$PORT, endast tailnet)"
  if tailscale serve --bg --https=443 "http://127.0.0.1:$PORT"; then
    DNS="$(tailscale status --json 2>/dev/null |
      "$VENV/bin/python" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
    [ -n "$DNS" ] && URL="https://$DNS"
  else
    echo "VARNING: 'tailscale serve' misslyckades. Aktivera HTTPS-certifikat i Tailscale admin (DNS -> HTTPS Certificates) och kör om." >&2
  fi
else
  echo "VARNING: tailscale saknas. Installera Tailscale och kör: sudo tailscale serve --bg --https=443 http://127.0.0.1:$PORT" >&2
fi

# ---- summary ---------------------------------------------------------------
TOKEN_SHOWN="$(grep -E '^VISKA_REMOTE_TOKEN=' "$ENVFILE" | cut -d= -f2-)"
cat <<EOF

=====================================================================
Viska Remote är installerad.

  URL:    ${URL:-<kör 'tailscale serve status' för att se ts.net-adressen>}
  Token:  $TOKEN_SHOWN

Första starten laddar ned KB-Whisper Large (ca 3 GB) och värmer upp modellen.
Följ förloppet:   journalctl -u viska-remote -f
Kontrollera:      curl ${URL:-http://127.0.0.1:$PORT}/health     (ready ska bli true)
=====================================================================
EOF
