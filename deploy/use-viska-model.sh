#!/usr/bin/env bash
# Låt viska-remote använda den KB-Whisper Large CT2-modell som Viska-appen redan har laddat ned,
# i stället för en egen kopia. Idempotent.
#
#   sudo ./deploy/use-viska-model.sh [användare]      # standard: den som körde sudo
#   sudo ./deploy/use-viska-model.sh --auto [...]      # från install.sh: tyst no-op om modellen saknas, ingen omstart
set -euo pipefail

AUTO=0
if [ "${1:-}" = "--auto" ]; then AUTO=1; shift; fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Kör med sudo:  sudo $0" >&2
  exit 1
fi

MODEL_ID=kb-whisper-large-ct2
ENVFILE=/etc/viska-remote/env
STATE=/var/lib/viska-remote
DROPIN_DIR=/etc/systemd/system/viska-remote.service.d
DROPIN="$DROPIN_DIR/viska-model.conf"

USER_NAME="${1:-${SUDO_USER:-}}"
if [ -z "$USER_NAME" ] || [ "$USER_NAME" = root ]; then
  [ "$AUTO" = 1 ] && exit 0
  echo "Ange vilken användare som kör Viska:  sudo $0 <användare>" >&2
  exit 1
fi
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
USER_GROUP="$(id -gn "$USER_NAME")"

# Viska: models_dir i ~/.config/viska/config.json om satt, annars ~/.local/share/viska/models
MODELS_DIR=""
CONF="$USER_HOME/.config/viska/config.json"
if [ -f "$CONF" ]; then
  MODELS_DIR="$(python3 -c 'import json,sys,os; v=json.load(open(sys.argv[1])).get("models_dir") or ""; print(os.path.expanduser(v.replace("~", sys.argv[2], 1)) if v else "")' "$CONF" "$USER_HOME" 2>/dev/null || true)"
fi
[ -n "$MODELS_DIR" ] || MODELS_DIR="$USER_HOME/.local/share/viska/models"
MODEL_PATH="$MODELS_DIR/$MODEL_ID"

missing=""
for f in model.bin config.json tokenizer.json vocabulary.json preprocessor_config.json; do
  [ -s "$MODEL_PATH/$f" ] || missing="$missing $f"
done
if [ -n "$missing" ]; then
  [ "$AUTO" = 1 ] && { echo "Viskas $MODEL_ID hittades inte hos $USER_NAME – viska-remote laddar ned en egen kopia."; exit 0; }
  echo "Hittar inte Viskas $MODEL_ID i $MODEL_PATH (saknas:$missing)." >&2
  echo "Ladda ned KB-Whisper Large CT2 i Viska först, eller ange rätt användare." >&2
  exit 1
fi

echo "==> Använder Viskas modell: $MODEL_PATH"

# Tjänsten körs som Viska-användaren (skrivskyddad åtkomst till hemkatalogen) så att den kan läsa modellen.
install -d -m 0755 "$DROPIN_DIR"
cat > "$DROPIN" <<EOF
# Skapad av use-viska-model.sh: läs Viskas modell i stället för en egen kopia.
[Service]
User=$USER_NAME
Group=$USER_GROUP
ProtectHome=read-only
EOF

# MODEL=<sökväg> i env-filen (lokal katalog => ingen nedladdning).
if grep -q '^MODEL=' "$ENVFILE"; then
  sed -i "s|^MODEL=.*|MODEL=$MODEL_PATH|" "$ENVFILE"
else
  printf '\n# Viskas redan nedladdade modell (use-viska-model.sh)\nMODEL=%s\n' "$MODEL_PATH" >> "$ENVFILE"
fi
sed -i 's|^MODEL_REVISION=.*|MODEL_REVISION=|' "$ENVFILE"

# Tillståndskatalogen ägs nu av Viska-användaren.
chown -R "$USER_NAME:$USER_GROUP" "$STATE" 2>/dev/null || true

# Ta bort en eventuell dubbelkopia som hann laddas ned.
for d in "$STATE/models" "$STATE/hf"; do
  if [ -d "$d" ] && [ -n "$(ls -A "$d" 2>/dev/null)" ]; then
    echo "==> Tar bort dubbelkopia i $d ($(du -sh "$d" | cut -f1))"
    find "$d" -mindepth 1 -delete
  fi
done

systemctl daemon-reload
[ "$AUTO" = 1 ] && exit 0

echo "==> Startar om viska-remote"
systemctl restart viska-remote
PORT="$(grep -E '^PORT=' "$ENVFILE" | tail -1 | cut -d= -f2)"; PORT="${PORT:-8765}"
for _ in $(seq 1 90); do
  h="$(curl -fsS "http://127.0.0.1:$PORT/health" 2>/dev/null || true)"
  case "$h" in *'"ready":true'*) echo "Klar: $h"; exit 0 ;; *'"status":"error"'*) echo "Fel: $h" >&2; exit 1 ;; esac
  sleep 2
done
echo "Modellen är inte klar än. Följ:  journalctl -u viska-remote -f" >&2
