#!/usr/bin/env python3
"""Generate the offline signing identity once; never display the private key."""
import argparse
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--private', type=Path, default=Path('~/.config/viska-release/viska-server-ed25519.pem').expanduser())
    parser.add_argument('--public', type=Path, default=Path(__file__).resolve().parents[1] / 'viska_server/keys/release-ed25519.pub')
    args = parser.parse_args()
    scaffold = Path(__file__).resolve().parents[1] / 'viska_server/keys/release-ed25519.pub'
    if args.private.exists() or (args.public.exists() and not (args.public == scaffold and args.public.read_bytes() == b'PLACEHOLDER\n')):
        parser.error('refusing to overwrite an existing key')
    args.private.parent.mkdir(parents=True, exist_ok=True)
    args.public.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    password = os.environ.get('VISKA_SERVER_KEY_PASSPHRASE')
    encryption = serialization.BestAvailableEncryption(password.encode()) if password else serialization.NoEncryption()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)
    fd = os.open(args.private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(private)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    try:
        if args.public.exists():
            # A package scaffold may contain only this inert sentinel, not a key.
            args.public.write_bytes(public)
        else:
            with args.public.open('xb') as f:
                f.write(public)
    except BaseException:
        args.private.unlink()
        raise
    print(public.decode(), end='')


if __name__ == '__main__':
    main()
