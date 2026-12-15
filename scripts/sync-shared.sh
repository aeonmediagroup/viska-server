#!/bin/sh
# Copies the shared files (prompts, hallucination list, model catalog, host protocol,
# diarization code) from a Viska Desktop checkout into viska_server/vendor.
# Run it from a checkout where the Viska repository is cloned beside this one as
# `../desktop`, or point VISKA_DESKTOP_DIR at it.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
desktop="${VISKA_DESKTOP_DIR:-$repo/../desktop}"
vendor="$repo/viska_server/vendor"
mkdir -p "$vendor/prompts"
for lang in sv en; do cp "$desktop/src/viska/core/proofread/prompts/$lang.json" "$vendor/prompts/$lang.json"; done
printf '# Synced from desktop/src/viska/core/diarize.py — do not edit here.\n' > "$repo/viska_server/diarize.py"
cat "$desktop/src/viska/core/diarize.py" >> "$repo/viska_server/diarize.py"
cp "$desktop/src/viska/data/hallucinations.json" "$vendor/hallucinations.json"
cp "$desktop/docs/HOST_PROTOCOL.md" "$vendor/HOST_PROTOCOL.md"
cp "$desktop/docs/HOST_PROTOCOL.md" "$repo/docs/HOST_PROTOCOL.md"
"$repo/.venv/bin/python" -I - "$desktop/src/viska/data/models.json" "$vendor/models.json" "$vendor" "$desktop" <<'PY'
import hashlib
import json
import pathlib
import subprocess
import sys
source, destination, vendor, desktop = map(pathlib.Path, sys.argv[1:])
data = json.loads(source.read_text())
data['models'] = [m for m in data['models'] if m.get('engine') == 'fasterwhisper' and str(m.get('format', '')).startswith('ct2')]
destination.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
commit = subprocess.check_output(['git', '-C', str(desktop), 'rev-parse', 'HEAD'], text=True).strip()
if subprocess.check_output(['git', '-C', str(desktop), 'status', '--porcelain'], text=True).strip():
    commit += '+dirty'
files = {str(p.relative_to(vendor)): hashlib.sha256(p.read_bytes()).hexdigest() for p in vendor.rglob('*') if p.is_file() and p.name != 'SOURCE.json'}
(vendor / 'SOURCE.json').write_text(json.dumps({'desktop_commit': commit, 'sha256': files}, indent=2, sort_keys=True) + '\n')
PY
