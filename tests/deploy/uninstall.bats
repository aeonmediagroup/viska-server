#!/usr/bin/env bats
setup() {
  export REPO=$(cd "$BATS_TEST_DIRNAME/../.." && pwd)
  export VISKA_SERVER_ROOT="$BATS_TEST_TMPDIR/root"
  export STUB="$BATS_TEST_TMPDIR/stub"
  mkdir -p "$STUB" "$VISKA_SERVER_ROOT/opt/viska-server/bin" "$VISKA_SERVER_ROOT/etc/systemd/system" "$VISKA_SERVER_ROOT/etc/viska-server" "$VISKA_SERVER_ROOT/var/lib/viska-server"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/systemctl"
  printf '#!/bin/sh\nif [ "$1" = -u ]; then echo 0; fi\n' > "$STUB/id"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/userdel"
  chmod +x "$STUB/"*
  export PATH="$STUB:$PATH"
  touch "$VISKA_SERVER_ROOT/opt/viska-server/bin/viska-server" "$VISKA_SERVER_ROOT/etc/systemd/system/viska-server.service" "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env"
}
@test 'uninstall preserves data without purge' {
  run bash "$REPO/deploy/uninstall.sh" --yes
  [ "$status" -eq 0 ]
  [ -f "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env" ]
  [ ! -f "$VISKA_SERVER_ROOT/etc/systemd/system/viska-server.service" ]
}
@test 'purge removes state and configuration' {
  run bash "$REPO/deploy/uninstall.sh" --yes --purge
  [ "$status" -eq 0 ]
  [ ! -d "$VISKA_SERVER_ROOT/etc/viska-server" ]
  [ ! -d "$VISKA_SERVER_ROOT/opt/viska-server" ]
  [ ! -d "$VISKA_SERVER_ROOT/var/lib/viska-server" ]
}
