#!/bin/sh
# Install the wheel the way install.sh and the updater do (venv in <version>.tmp,
# then moved) and check that the installed wrapper still runs the release.
# Usage: scripts/ci-release-layout.sh path/to/viska_server-X.Y.Z-py3-none-any.whl
set -eu
wheel=$1
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
version=$(basename "$wheel" | sed -n 's/^viska_server-\([^-]*\)-.*\.whl$/\1/p')
[ -n "$version" ] || { echo "cannot read version from $wheel" >&2; exit 1; }
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
release="$root/opt/viska-server/releases/$version"
mkdir -p "$root/opt/viska-server/releases" "$root/opt/viska-server/bin"
python3 -m venv "$release.tmp"
"$release.tmp/bin/python" -m pip install --quiet --no-cache-dir "$wheel"
mv "$release.tmp" "$release"
ln -s "$release" "$root/opt/viska-server/current"
install -m 0755 "$repo/deploy/bin/viska-server" "$root/opt/viska-server/bin/viska-server"
got=$(VISKA_SERVER_ROOT="$root" "$root/opt/viska-server/bin/viska-server" version)
[ "$got" = "$version" ] || { echo "wrapper printed '$got', expected '$version'" >&2; exit 1; }
echo "release layout OK: $got"
