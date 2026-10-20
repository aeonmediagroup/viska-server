#!/usr/bin/env python3
"""Build and sign a Viska Server release; publishing is deliberately separate."""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--previous', help='Previous manifest URL or local file (for next seq)')
    parser.add_argument('--seq', type=int)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--wheel-url', help='Public URL of the wheel (defaults to getviska.app/downloads/<filename>)')
    parser.add_argument('--notes', default='')
    parser.add_argument('--key', type=Path, default=Path(os.environ.get('VISKA_SERVER_SIGNING_KEY', '~/.config/viska-release/viska-server-ed25519.pem')).expanduser())
    args = parser.parse_args()
    if (args.seq is None) == (args.previous is None):
        parser.error('provide exactly one of --seq or --previous')
    if args.previous:
        if args.previous.startswith(('https://', 'http://')):
            with urlopen(args.previous, timeout=15) as response:
                previous = response.read(65537)
            if len(previous) > 65536:
                parser.error('previous manifest is too large')
        else:
            previous = Path(args.previous).read_bytes()
        seq = json.loads(previous)['seq'] + 1
    else:
        seq = args.seq
    if not isinstance(seq, int) or seq < 1:
        parser.error('seq must be positive')
    try:
        key = serialization.load_pem_private_key(args.key.read_bytes(), password=(os.environ.get('VISKA_SERVER_KEY_PASSPHRASE') or '').encode() or None)
    except (OSError, ValueError) as exc:
        parser.error(f'cannot load signing key: {exc}')
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    pinned = (ROOT / 'viska_server/keys/release-ed25519.pub').read_bytes()
    if public != pinned:
        parser.error('signing key does not match pinned release key (run keygen.py first)')
    subprocess.run([sys.executable, '-m', 'build', '--wheel', '--outdir', str(ROOT / 'dist/wheels')], cwd=ROOT, check=True)
    wheels = sorted((ROOT / 'dist/wheels').glob('viska_server-*.whl'), key=lambda p: p.stat().st_mtime)
    if not wheels:
        parser.error('wheel build produced no viska-server wheel')
    wheel = wheels[-1]
    match = re.fullmatch(r'viska_server-([0-9]+(?:\.[0-9]+){2}(?:[a-zA-Z0-9.]*)?)-.+\.whl', wheel.name)
    if not match:
        parser.error(f'unexpected wheel name: {wheel.name}')
    version = match.group(1)
    dest = args.out or ROOT / 'dist/release' / version
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {
        'product': 'viska-server', 'seq': seq, 'version': version,
        'released': datetime.now(timezone.utc).isoformat(),
        'wheel': {'url': args.wheel_url or f'https://getviska.app/downloads/{wheel.name}',
                  'sha256': hashlib.sha256(wheel.read_bytes()).hexdigest(), 'size': wheel.stat().st_size},
        'min_python': '3.10', 'notes': args.notes,
    }
    raw = (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode()
    (dest / 'manifest.json').write_bytes(raw)
    (dest / 'manifest.json.sig').write_text(base64.b64encode(key.sign(raw)).decode() + '\n')
    template = (ROOT / 'deploy/install.sh').read_text()
    if template.count("VISKA_RELEASE_PUBKEY_PEM='__VISKA_RELEASE_PUBKEY__'") != 1:
        parser.error('installer must have exactly one public-key placeholder')
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode='w:gz') as archive:
        for source in [ROOT / 'deploy/config.toml.in', ROOT / 'deploy/uninstall.sh', *sorted((ROOT / 'deploy/bin').iterdir()), *sorted((ROOT / 'deploy/systemd').iterdir())]:
            archive.add(source, arcname=source.relative_to(ROOT / 'deploy'))
    if template.count("VISKA_DEPLOY_BUNDLE_B64='__VISKA_DEPLOY_BUNDLE__'") != 1:
        parser.error('installer must have exactly one deploy bundle placeholder')
    rendered = template.replace("VISKA_RELEASE_PUBKEY_PEM='__VISKA_RELEASE_PUBKEY__'", "VISKA_RELEASE_PUBKEY_PEM='" + public.decode().rstrip('\n') + "'").replace("VISKA_DEPLOY_BUNDLE_B64='__VISKA_DEPLOY_BUNDLE__'", "VISKA_DEPLOY_BUNDLE_B64='" + base64.b64encode(bundle.getvalue()).decode() + "'")
    installer = dest / 'install.sh'
    installer.write_text(rendered)
    installer.chmod(0o755)
    (dest / 'install.sh.sig').write_text(base64.b64encode(key.sign(installer.read_bytes())).decode() + '\n')
    import shutil
    shutil.copy2(wheel, dest / wheel.name)
    print(f'Release {version} seq {seq} written to {dest}')


if __name__ == '__main__':
    main()
