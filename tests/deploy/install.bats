#!/usr/bin/env bats
mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }

setup() {
  export REPO=$(cd "$BATS_TEST_DIRNAME/../.." && pwd)
  export REAL_PYTHON=${VISKA_TEST_PYTHON:-$REPO/.venv/bin/python}
  export VISKA_SERVER_ROOT="$BATS_TEST_TMPDIR/root"
  export STUB="$BATS_TEST_TMPDIR/stub"
  mkdir -p "$STUB" "$VISKA_SERVER_ROOT/proc" "$VISKA_SERVER_ROOT/etc" "$VISKA_SERVER_ROOT/opt"
  printf 'MemTotal:       16000000 kB\n' > "$VISKA_SERVER_ROOT/proc/meminfo"
  export PATH="$STUB:$PATH"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/systemctl"
  printf '#!/bin/sh\nif [ "$1" = -u ]; then printf "0\\n"; exit; fi; exit 0\n' > "$STUB/id"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/useradd"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/chown"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/apt-get"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/ffmpeg"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/nvidia-smi"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/usermod"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/getent"
  printf '#!/bin/sh\ncase "$1" in status) echo "{\\\"Self\\\":{\\\"DNSName\\\":\\\"viska.ts.net.\\\"}}" ;; esac\n' > "$STUB/tailscale"
  printf '#!/bin/sh\nprintf "{\\\"ready\\\":true}"\n' > "$STUB/curl"
  cat > "$STUB/install" <<'SH'
#!/bin/bash
args=()
while (($#)); do
 case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
done
/usr/bin/install "${args[@]}"
SH
  export SELFTEST_CALLS="$BATS_TEST_TMPDIR/selftest-calls"
  export VISKA_CALLS="$BATS_TEST_TMPDIR/viska-calls"
  export UFW_LOG="$BATS_TEST_TMPDIR/ufw-calls"
  cat > "$STUB/python3" <<'SH'
#!/bin/bash
if [[ ${1:-} == -m && ${2:-} == venv && ${3:-} != --help ]]; then
  mkdir -p "$3/bin"
  cat > "$3/bin/python" <<'PY'
#!/bin/sh
if [ "${1:-}" = -m ] && [ "${2:-}" = viska_server ]; then shift 2; exec "$(dirname "$0")/viska-server" "$@"; fi
exit 0
PY
  cat > "$3/bin/viska-server" <<'PY'
#!/bin/sh
printf '%s\n' "$*" >> "${VISKA_CALLS:-/dev/null}"
if [ "$1" = selftest ]; then
  printf 'called\n' >> "$SELFTEST_CALLS"
  if [ "${SELFTEST_FAIL:-0}" = 1 ]; then printf 'RuntimeError: CUDA unavailable\n' >&2; exit 1; fi
  printf 'Model: fake  Device: cpu  Compute type: int8\nLoad: 0.1 s  Inference: 0.2 s  VRAM after load: n/a MB\nOK\n'
fi
exit 0
PY
  chmod +x "$3/bin/"*
else
 exec "$REAL_PYTHON" "$@"
fi
SH
  chmod +x "$STUB/"*
  export WHEEL="$BATS_TEST_TMPDIR/viska_server-0.2.0-py3-none-any.whl"
  touch "$WHEEL"
  export PUBKEY="$BATS_TEST_TMPDIR/public.pem"
  touch "$PUBKEY"
}

@test 'NVIDIA install creates profile, protected config, units and memory limits' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  [ -f "$VISKA_SERVER_ROOT/etc/viska-server/config.toml" ]
  [ -f "$SELFTEST_CALLS" ]
  [[ "$output" == *'Selftest: Model: fake'* ]]
  grep -q 'sv = "kb-whisper-medium-ct2"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  grep -q '^ACCEL=cuda' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -q '^EXPOSE=tailscale' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -q '^MemoryHigh=11200000K' "$VISKA_SERVER_ROOT/etc/systemd/system/viska-server.service.d/10-memory.conf"
  [ -f "$VISKA_SERVER_ROOT/etc/systemd/system/viska-server-update.timer" ]
  [ "$(mode "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env")" = 640 ]
  [ "$(mode "$VISKA_SERVER_ROOT/etc/viska-server/config.toml")" = 640 ]
}

@test 'failed selftest reports installed but unable to transcribe and exits nonzero' {
  export SELFTEST_FAIL=1
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 1 ]
  [ -f "$SELFTEST_CALLS" ]
  [[ "$output" == *'installed but cannot transcribe'* ]]
  [[ "$output" == *'sudo viska-server doctor'* ]]
}

@test 'service not ready does not run selftest and exits nonzero' {
  printf '#!/bin/sh\nprintf "{\\"ready\\":false}"\n' > "$STUB/curl"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 1 ]
  [ ! -f "$SELFTEST_CALLS" ]
  [[ "$output" == *'not run (service did not become ready)'* ]]
}

@test 'second run preserves config and secrets' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  printf 'schema = 1\n# custom\n' > "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  printf 'VISKA_SERVER_TOKEN=preserved\n' > "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -q 'custom' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  grep -q 'preserved' "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env"
}

@test 'migration imports legacy token and cloud key' {
  mkdir -p "$VISKA_SERVER_ROOT/etc/viska-remote"
  printf 'VISKA_REMOTE_TOKEN=oldtoken\nOLLAMA_API_KEY=oldkey\n' > "$VISKA_SERVER_ROOT/etc/viska-remote/env"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -q '^VISKA_SERVER_TOKEN=oldtoken$' "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env"
  grep -q '^OLLAMA_API_KEY=oldkey$' "$VISKA_SERVER_ROOT/etc/viska-server/secrets.env"
}

@test 'domain writes Caddy snippet and main import' {
  # Read stdin like gpg does; exiting early would SIGPIPE the curl in `curl | gpg`.
  printf '#!/bin/sh\ncat >/dev/null\nexit 0\n' > "$STUB/gpg"
  cat > "$STUB/curl" <<'SH'
#!/bin/bash
output=
while (($#)); do
  if [[ $1 == -o ]]; then output=$2; shift 2; else shift; fi
done
if [[ -n $output ]]; then printf 'deb [signed-by=/usr/share/keyrings/caddy-stable-archive-keyring.gpg] https://example.invalid/ stable main\n' > "$output"; else printf '{"ready":true}'; fi
SH
  chmod +x "$STUB/gpg" "$STUB/curl"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --domain viska.example.org
  [ "$status" -eq 0 ]
  grep -q 'reverse_proxy 127.0.0.1:8765' "$VISKA_SERVER_ROOT/etc/caddy/Caddyfile.d/viska-server.caddy"
  grep -Fq 'import Caddyfile.d/*.caddy' "$VISKA_SERVER_ROOT/etc/caddy/Caddyfile"
}

@test 'missing GPU selects CPU with yes' {
  rm "$STUB/nvidia-smi"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -q '^ACCEL=cpu' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
}

@test 'ROCm writes supplementary group drop-in' {
  mkdir -p "$VISKA_SERVER_ROOT/dev"; touch "$VISKA_SERVER_ROOT/dev/kfd"
  printf '#!/bin/sh\nexit 0\n' > "$STUB/rocminfo"
  chmod +x "$STUB/rocminfo"
  rm "$STUB/nvidia-smi"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --ct2-wheel "$WHEEL"
  [ "$status" -eq 0 ]
  grep -q '^SupplementaryGroups=video render' "$VISKA_SERVER_ROOT/etc/systemd/system/viska-server.service.d/20-rocm.conf"
}

# `! grep` does not fail a bats test under errexit; this does.
absent() { if [ -e "$2" ] && grep -q -- "$1" "$2"; then return 1; fi; }

use_active_ufw() {
  cat > "$STUB/ufw" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >> "$UFW_LOG"
if [ "$1" = status ]; then echo 'Status: active'; fi
exit 0
SH
  chmod +x "$STUB/ufw"
}

@test 'default install leaves the local network off and install.env as before' {
  use_active_ufw
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  [ "$(cat "$VISKA_SERVER_ROOT/etc/viska-server/install.env")" = "$(printf 'ACCEL=cuda\nEXPOSE=tailscale\nPUBLIC_URL=https://viska.ts.net')" ]
  absent '^lan ' "$VISKA_CALLS"
  absent 'server.lan' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  absent allow "$UFW_LOG"
  [ ! -e "$VISKA_SERVER_ROOT/var/lib/viska-server/tls" ]
}

@test 'second run of the installer does not switch the local network on' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  before=$(cat "$VISKA_SERVER_ROOT/etc/viska-server/config.toml")
  : > "$VISKA_CALLS"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  [ "$before" = "$(cat "$VISKA_SERVER_ROOT/etc/viska-server/config.toml")" ]
  absent '^lan ' "$VISKA_CALLS"
  absent LAN "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
}

@test 'expose lan enables the certificate and opens the port to private networks only' {
  use_active_ufw
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --expose lan
  [ "$status" -eq 0 ]
  grep -qx 'lan enable --no-restart' "$VISKA_CALLS"
  grep -qx 'allow from 10.0.0.0/8 to any port 8766 proto tcp' "$UFW_LOG"
  grep -qx 'allow from 172.16.0.0/12 to any port 8766 proto tcp' "$UFW_LOG"
  grep -qx 'allow from 192.168.0.0/16 to any port 8766 proto tcp' "$UFW_LOG"
  [ "$(grep -c '^allow' "$UFW_LOG")" -eq 3 ]
  grep -qx 'EXPOSE=lan' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -qx 'LAN_PORT=8766' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  [[ "$output" == *'exposure=lan'* ]]
}

@test 'expose tailscale,lan keeps Tailscale and adds the local network' {
  use_active_ufw
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --expose tailscale,lan
  [ "$status" -eq 0 ]
  grep -qx 'EXPOSE=tailscale,lan' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -qx 'PUBLIC_URL=https://viska.ts.net' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -qx 'lan enable --no-restart' "$VISKA_CALLS"
}

@test 'expose lan without an active firewall adds no rules' {
  printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "$UFW_LOG"\nif [ "$1" = status ]; then echo "Status: inactive"; fi\n' > "$STUB/ufw"
  chmod +x "$STUB/ufw"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --expose lan
  [ "$status" -eq 0 ]
  absent '^allow' "$UFW_LOG"
}

@test 'invalid exposure values are still refused' {
  for value in lan,tailscale tailscale,lan,lan wan 'lan;x'; do
    run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --expose "$value"
    [ "$status" -ne 0 ]
    [[ "$output" == *'Invalid exposure'* ]]
  done
}

@test 'model auto=ID is written to the new config and installed' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --model auto=whisper-large-v3-turbo-ct2
  [ "$status" -eq 0 ]
  grep -qx 'auto = "whisper-large-v3-turbo-ct2"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  grep -q '^models install .*whisper-large-v3-turbo-ct2' "$VISKA_CALLS"
  absent '@[A-Z_]*@' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
}

@test 'without --model auto the auto mapping stays empty' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -qx 'auto = ""' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
}

@test 'cpu flag writes device cpu to a new config' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --cpu
  [ "$status" -eq 0 ]
  grep -qx 'device = "cpu"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  grep -qx 'ACCEL=cpu' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
}

@test 'accel flag writes the chosen device to a new config' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --accel cuda
  [ "$status" -eq 0 ]
  grep -qx 'device = "cuda"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
}

@test 'detected accelerator leaves device on auto' {
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -qx 'ACCEL=cuda' "$VISKA_SERVER_ROOT/etc/viska-server/install.env"
  grep -qx 'device = "auto"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
}

@test 'cpu flag does not rewrite an existing config' {
  mkdir -p "$VISKA_SERVER_ROOT/etc/viska-server"
  printf 'schema = 1\n\n[device]\ndevice = "cuda"\n' > "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY" --cpu
  [ "$status" -eq 0 ]
  grep -qx 'device = "cuda"' "$VISKA_SERVER_ROOT/etc/viska-server/config.toml"
}

@test 'help works without root, shows flags and examples, and changes nothing' {
  printf '#!/bin/sh\nif [ "$1" = -u ]; then printf "1000\\n"; exit; fi; exit 0\n' > "$STUB/id"
  for flag in --help -h; do
    run bash "$REPO/deploy/install.sh" "$flag"
    [ "$status" -eq 0 ]
    [[ "$output" == *'Usage:'* ]]
    for expected in --cpu --accel --expose --domain --languages --model --home --budget --wheel --manifest-url --ct2-wheel --pubkey-file --uninstall --yes 'Examples:' 'default: 1500' 'tailscale,lan'; do
      [[ "$output" == *"$expected"* ]]
    done
  done
  [ ! -e "$VISKA_SERVER_ROOT/etc/viska-server" ]
}

@test 'help is shown before the installation checks' {
  printf '#!/bin/sh\nif [ "$1" = -u ]; then printf "1000\\n"; exit; fi; exit 0\n' > "$STUB/id"
  run bash "$REPO/deploy/install.sh" --yes --help
  [ "$status" -eq 0 ]
  [[ "$output" == *'Usage:'* ]]
  [[ "$output" != *'Run as root'* ]]
}

@test 'health probe is bounded per call' {
  export CURL_LOG="$BATS_TEST_TMPDIR/curl-calls"
  printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "$CURL_LOG"\nprintf "{\\"ready\\":true}"\n' > "$STUB/curl"
  run bash "$REPO/deploy/install.sh" --yes --wheel "$WHEEL" --pubkey-file "$PUBKEY"
  [ "$status" -eq 0 ]
  grep -q -- '--connect-timeout 3 --max-time 5 http://127.0.0.1:8765/health' "$CURL_LOG"
}
