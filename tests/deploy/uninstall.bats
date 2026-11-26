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

@test 'uninstall removes exactly the local-network firewall rules' {
  export UFW_LOG="$BATS_TEST_TMPDIR/ufw-calls"
  printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "$UFW_LOG"\n' > "$STUB/ufw"
  chmod +x "$STUB/ufw"
  printf 'ACCEL=cuda\nEXPOSE=tailscale,lan\nPUBLIC_URL=\nLAN_PORT=8770\n' > "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  run bash "$REPO/deploy/uninstall.sh" --yes
  [ "$status" -eq 0 ]
  [ "$(sort "$UFW_LOG")" = "$(printf 'delete allow from 10.0.0.0/8 to any port 8770 proto tcp\ndelete allow from 172.16.0.0/12 to any port 8770 proto tcp\ndelete allow from 192.168.0.0/16 to any port 8770 proto tcp')" ]
}

@test 'uninstall without the local network never calls ufw' {
  export UFW_LOG="$BATS_TEST_TMPDIR/ufw-calls"
  printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "$UFW_LOG"\n' > "$STUB/ufw"
  chmod +x "$STUB/ufw"
  printf 'ACCEL=cuda\nEXPOSE=none\nPUBLIC_URL=\n' > "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  run bash "$REPO/deploy/uninstall.sh" --yes
  [ "$status" -eq 0 ]
  [ ! -e "$UFW_LOG" ]
}

@test 'uninstall finds the local-network port in the config when install.env was rewritten' {
  export UFW_LOG="$BATS_TEST_TMPDIR/ufw-calls"
  printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "$UFW_LOG"\n' > "$STUB/ufw"
  chmod +x "$STUB/ufw"
  printf 'ACCEL=cuda\nEXPOSE=tailscale\nPUBLIC_URL=\n' > "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  printf 'schema = 1\n[server]\nport = 8765\n\n[server.lan]\nenabled = true\nport = 8771\n\n[updates]\nmode = "auto"\n' > "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  run bash "$REPO/deploy/uninstall.sh" --yes
  [ "$status" -eq 0 ]
  [ "$(sort "$UFW_LOG")" = "$(printf 'delete allow from 10.0.0.0/8 to any port 8771 proto tcp\ndelete allow from 172.16.0.0/12 to any port 8771 proto tcp\ndelete allow from 192.168.0.0/16 to any port 8771 proto tcp')" ]
}
