#!/usr/bin/env bash
set -euo pipefail

# release.py replaces this placeholder, or --pubkey-file provides a development key.
VISKA_RELEASE_PUBKEY_PEM='__VISKA_RELEASE_PUBKEY__'
VISKA_RELEASE_PUBKEY_PLACEHOLDER='__VISKA_RELEASE_PUB'"KEY__"
VISKA_DEPLOY_BUNDLE_B64='__VISKA_DEPLOY_BUNDLE__'
VISKA_DEPLOY_BUNDLE_PLACEHOLDER='__VISKA_DEPLOY_BUN'"DLE__"
ROOT=${VISKA_SERVER_ROOT:-}
if [[ -n $ROOT ]]; then ROOT=${ROOT%/}; fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
path() { printf '%s%s' "$ROOT" "$1"; }
fail() { printf 'Viska Server: %s\n' "$*" >&2; exit 1; }
ask() { local reply; printf '%s ' "$1" > /dev/tty; IFS= read -r reply < /dev/tty || :; printf '%s' "$reply"; }
confirm() { local reply; [ "$YES" = 1 ] && return 0; reply=$(ask "$1 [y/N]"); [[ $reply == [yY]* ]]; }
need() { command -v "$1" >/dev/null 2>&1 || fail "Missing required command: $1"; }
usage() {
    cat <<'HELP'
Viska Server installer

Usage: sudo bash install.sh [flags]
       curl -fsSL https://getviska.app/server/install.sh | sudo bash -s -- [flags]

Flags:
  -h, --help                Show this help and exit (no root needed).
  --yes                     Do not ask questions; use the defaults below.
  --cpu                     Install for the CPU only (same as --accel cpu).
  --accel auto|cuda|rocm|cpu
                            Accelerator (default: auto-detect). An explicit value is
                            also written to [device] in a new config.toml. rocm needs
                            --ct2-wheel.
  --expose tailscale|caddy|none|lan
                            How clients reach the server (default: tailscale when it
                            is installed, otherwise none). Add ",lan" to also open the
                            local network, for example tailscale,lan. Off by default.
  --domain DOMAIN           Public host name; implies --expose caddy.
  --public-port 443|8443|10000
                            Tailscale HTTPS port (default: 443).
  --languages sv,en|sv|en|multilingual
                            Languages to install (default: sv,en).
  --model sv=ID | en=ID | auto=ID
                            Catalog model for a language, or for language detection
                            (auto, default: none). May be repeated.
  --home ID|none            Model kept on the GPU (default: the first language model).
  --budget MIB              Soft GPU memory budget in MiB (default: 1500).
  --wheel PATH              Install this local wheel instead of downloading a release.
  --manifest-url URL        Signed release manifest (default: https://getviska.app/server/manifest.json).
  --ct2-wheel PATH|URL      CTranslate2 wheel for ROCm (experimental).
  --pubkey-file PATH        Release public key to use instead of the built-in one.
  --uninstall [--purge] [--yes]
                            Remove the service; see the uninstaller for its options.

The installer downloads the release, Python packages and Whisper models, so it
needs network access. An existing config.toml and secrets are never overwritten.

Examples:
  sudo bash install.sh --yes --cpu                      CPU only, no questions
  sudo bash install.sh --yes --accel cuda               NVIDIA GPU
  sudo bash install.sh --yes --expose tailscale,lan     Tailscale plus the local network
  sudo bash install.sh --yes --expose lan               Local network only
  sudo bash install.sh --domain viska.example.org       Public HTTPS through Caddy
HELP
}
YES=0 LAN=0 EXPOSE='' ACCEL=auto DOMAIN='' PUBLIC_PORT=443 LANGS=sv,en HOME_MODEL='' BUDGET=1500 WHEEL='' CT2_WHEEL='' PUBKEY_FILE=''
MANIFEST_URL=https://getviska.app/server/manifest.json
MODEL_SV='' MODEL_EN='' MODEL_AUTO='' DEVICE=auto
while (($#)); do
    case $1 in
        -h|--help) usage; exit 0 ;;
        --yes) YES=1; shift ;;
        --cpu) ACCEL=cpu; DEVICE=cpu; shift ;;
        --expose|--accel|--domain|--public-port|--languages|--model|--home|--budget|--wheel|--manifest-url|--ct2-wheel|--pubkey-file)
            (($# >= 2)) || fail "Missing argument for $1"
            flag=$1 value=$2; shift 2
            case $flag in
                --expose) EXPOSE=$value; if [[ $value == lan || $value == *,lan ]]; then LAN=1; fi ;; --accel) ACCEL=$value; DEVICE=$value ;; --domain) DOMAIN=$value; EXPOSE=caddy ;;
                --public-port) PUBLIC_PORT=$value ;; --languages) LANGS=$value ;; --home) HOME_MODEL=$value ;;
                --budget) BUDGET=$value ;; --wheel) WHEEL=$value ;; --manifest-url) MANIFEST_URL=$value ;;
                --ct2-wheel) CT2_WHEEL=$value ;; --pubkey-file) PUBKEY_FILE=$value ;;
                --model)
                    case $value in
                        sv=*) MODEL_SV=${value#*=} ;; en=*) MODEL_EN=${value#*=} ;; auto=*) MODEL_AUTO=${value#*=} ;;
                        *) fail "Invalid --model LANG=ID" ;;
                    esac ;;
            esac ;;
        --uninstall)
            if [[ $VISKA_DEPLOY_BUNDLE_B64 != "$VISKA_DEPLOY_BUNDLE_PLACEHOLDER" ]]; then
                uninstall_tmp=$(mktemp -d)
                printf '%s' "$VISKA_DEPLOY_BUNDLE_B64" | base64 -d | tar -xz -C "$uninstall_tmp" uninstall.sh
                bash "$uninstall_tmp/uninstall.sh" "${@:2}"
                result=$?
                rm -rf "$uninstall_tmp"
                exit "$result"
            fi
            exec "$HERE/uninstall.sh" "${@:2}" ;;
        *) fail "Unknown argument: $1" ;;
    esac
done
[[ $PUBLIC_PORT == 443 || $PUBLIC_PORT == 8443 || $PUBLIC_PORT == 10000 ]] || fail 'Invalid public port'
[[ $BUDGET =~ ^[0-9]+$ ]] || fail 'Budget must be a nonnegative integer'
[[ $ACCEL =~ ^(auto|cuda|rocm|cpu)$ ]] || fail 'Invalid accelerator'
EXPOSE_PATTERN='^((tailscale|caddy|none)(,lan)?|lan)$'
[[ -z $EXPOSE || $EXPOSE =~ $EXPOSE_PATTERN ]] || fail 'Invalid exposure'
[[ $MANIFEST_URL == https://* ]] || { [[ -n $WHEEL ]] || fail 'Manifest URL must use HTTPS'; }
[ -z "$DOMAIN" ] || [[ $DOMAIN =~ ^[[:alnum:]-]+(\.[[:alnum:]-]+)+$ ]] || fail 'Invalid domain'
[ "$(id -u)" -eq 0 ] || fail 'Run as root (sudo)'
need python3; need openssl; need systemctl; need apt-get
# The optional local-network listener (lan) is opt-in: without it nothing below changes.
if ((LAN)); then
    EXPOSE=${EXPOSE%,lan}
    if [[ $EXPOSE == lan ]]; then EXPOSE=none; fi
fi
if [ -z "$ROOT" ]; then
    [ -d /run/systemd/system ] || fail 'systemd is required'
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ ${ID:-} == ubuntu || ${ID:-} == debian || " ${ID_LIKE:-} " == *' debian '* ]] || fail 'Ubuntu or Debian required'
    [[ $(uname -m) == x86_64 ]] || fail 'x86_64 is required'
    for disk in /opt /var/lib; do
        free_kb=$(df -Pk "$disk" | awk 'NR==2 {print $4}')
        (( free_kb >= 10485760 )) || fail "At least 10 GB free required on $disk"
    done
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' || fail 'Python 3.10 or later required'
if [[ -z $ROOT ]]; then
    VENV_PROBE=$(mktemp -d)
    if ! python3 -m venv "$VENV_PROBE/check" >/dev/null 2>&1; then apt-get install -y python3-venv; fi
    rm -rf "$VENV_PROBE"
else
    python3 -m venv --help >/dev/null 2>&1 || apt-get install -y python3-venv
fi
if ! command -v ffmpeg >/dev/null 2>&1; then apt-get install -y ffmpeg; fi
nvidia_pci() {
    local vendor device_class device_vendor
    for vendor in "$(path /sys/bus/pci/devices)"/*/vendor; do
        [[ -f $vendor ]] || continue
        IFS= read -r device_class < "${vendor%/vendor}/class" || continue
        IFS= read -r device_vendor < "$vendor" || continue
        [[ $device_vendor == 0x10de && $device_class == 0x03* ]] && return 0
    done
    return 1
}
if [[ $ACCEL == auto ]]; then
    if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
        ACCEL=cuda
    elif nvidia_pci || { command -v lspci >/dev/null 2>&1 && lspci | grep -qi nvidia; }; then
        fail 'NVIDIA GPU detected without working nvidia-smi. On Ubuntu run: sudo ubuntu-drivers install; reboot and rerun, or pass --cpu for an explicit CPU install.'
    elif [[ -e $(path /dev/kfd) ]] && command -v rocminfo >/dev/null 2>&1 && rocminfo >/dev/null 2>&1; then
        ACCEL=rocm
    else
        confirm 'No GPU found; install CPU-only (much slower)?' || fail 'CPU install declined'
        ACCEL=cpu
    fi
fi
if [[ $ACCEL == rocm && -z $CT2_WHEEL ]]; then fail 'ROCm requires --ct2-wheel PATH|URL (experimental)'; fi
if [[ $CT2_WHEEL == http://* ]]; then fail 'ROCm wheel must be a local path or HTTPS URL'; fi
if [[ -z $EXPOSE ]]; then
    if command -v tailscale >/dev/null 2>&1; then EXPOSE=tailscale; else EXPOSE=none; fi
fi
[[ $EXPOSE != caddy || -n $DOMAIN ]] || fail 'Caddy exposure requires --domain DOMAIN'
if [[ $YES != 1 ]]; then
    if [[ $LANGS == sv,en && -z $MODEL_SV && -z $MODEL_EN ]]; then
        selected=$(ask 'Languages (sv,en / sv / en / multilingual) [sv,en]:')
        [[ -z $selected ]] || LANGS=$selected
    fi
fi
MULTILINGUAL=0
if [[ $LANGS == multilingual ]]; then
    MULTILINGUAL=1
    if [[ $YES != 1 && -z $MODEL_SV ]]; then
        printf 'Multilingual model: 1 whisper-large-v3-turbo-ct2; 2 whisper-large-v3-ct2; 3 kb-whisper-medium-ct2; 4 skip\n' > /dev/tty
        selected=$(ask 'Choose [1]:')
        case $selected in ''|1) MODEL_SV=whisper-large-v3-turbo-ct2 ;; 2) MODEL_SV=whisper-large-v3-ct2 ;; 3) MODEL_SV=kb-whisper-medium-ct2 ;; 4) MODEL_SV='' ;; *) fail 'Invalid selection' ;; esac
    else
        MODEL_SV=${MODEL_SV:-whisper-large-v3-turbo-ct2}
    fi
    MODEL_EN=${MODEL_EN:-$MODEL_SV}
    LANGS=sv,en
fi
case "$LANGS" in sv|en|sv,en|en,sv) ;; *) fail 'Languages must be sv,en, sv, en or multilingual' ;; esac
[[ ,$LANGS, == *,sv,* ]] || MODEL_SV=
[[ ,$LANGS, == *,en,* ]] || MODEL_EN=
choose_model() {
    local lang=$1 selection
    if [[ $lang == sv ]]; then
        printf 'Swedish: 1 kb-whisper-small-ct2; 2 kb-whisper-medium-ct2; 3 kb-whisper-large-ct2; 4 skip\n' > /dev/tty
        selection=$(ask 'Choose [2]:')
        case $selection in 1) MODEL_SV=kb-whisper-small-ct2 ;; ''|2) MODEL_SV=kb-whisper-medium-ct2 ;; 3) MODEL_SV=kb-whisper-large-ct2 ;; 4) MODEL_SV= ;; *) fail 'Invalid selection' ;; esac
    else
        printf 'English: 1 whisper-medium-en-ct2; 2 whisper-large-v3-turbo-ct2; 3 whisper-large-v3-ct2; 4 skip\n' > /dev/tty
        selection=$(ask 'Choose [1]:')
        case $selection in ''|1) MODEL_EN=whisper-medium-en-ct2 ;; 2) MODEL_EN=whisper-large-v3-turbo-ct2 ;; 3) MODEL_EN=whisper-large-v3-ct2 ;; 4) MODEL_EN= ;; *) fail 'Invalid selection' ;; esac
    fi
}
if [[ ,$LANGS, == *,sv,* && -z $MODEL_SV && $MULTILINGUAL != 1 ]]; then if [[ $YES == 1 ]]; then MODEL_SV=kb-whisper-medium-ct2; else choose_model sv; fi; fi
if [[ ,$LANGS, == *,en,* && -z $MODEL_EN && $MULTILINGUAL != 1 ]]; then if [[ $YES == 1 ]]; then MODEL_EN=whisper-medium-en-ct2; else choose_model en; fi; fi
if [[ $HOME_MODEL == none ]]; then HOME_MODEL=''; else HOME_MODEL=${HOME_MODEL:-${MODEL_SV:-$MODEL_EN}}; fi
for model in "$MODEL_SV" "$MODEL_EN" "$MODEL_AUTO" "$HOME_MODEL"; do
    [[ -z $model || $model =~ ^[a-zA-Z0-9_-]+$ ]] || fail 'Invalid model ID'
done
if ! id viska-server >/dev/null 2>&1; then useradd --system --home-dir /var/lib/viska-server --shell /usr/sbin/nologin viska-server; fi
if [[ $ACCEL == rocm ]]; then for group in video render; do if getent group "$group" >/dev/null; then usermod -aG "$group" viska-server; fi; done; fi
install -d -m 0755 "$(path /opt/viska-server/bin)" "$(path /opt/viska-server/releases)" "$(path /etc/viska-server/prompts)" "$(path /etc/systemd/system)" "$(path /usr/local/bin)"
install -d -m 0750 -o viska-server -g viska-server "$(path /var/lib/viska-server)" "$(path /var/lib/viska-server/models)" "$(path /var/lib/viska-server/hf)"
install -d -m 0700 "$(path /var/lib/viska-server-updater)"
if [[ -n $PUBKEY_FILE ]]; then PUBKEY=$PUBKEY_FILE; else
    [[ $VISKA_RELEASE_PUBKEY_PEM != "$VISKA_RELEASE_PUBKEY_PLACEHOLDER" ]] || fail 'Installer has no release key; supply --pubkey-file for development'
    PUBKEY=$(mktemp); printf '%s\n' "$VISKA_RELEASE_PUBKEY_PEM" > "$PUBKEY"
fi
WORK=$(mktemp -d)
DEPLOY_DIR=$HERE
if [[ $VISKA_DEPLOY_BUNDLE_B64 != "$VISKA_DEPLOY_BUNDLE_PLACEHOLDER" ]]; then
    DEPLOY_DIR=$WORK/deploy
    mkdir -p "$DEPLOY_DIR"
    printf '%s' "$VISKA_DEPLOY_BUNDLE_B64" | base64 -d | tar -xz -C "$DEPLOY_DIR"
fi
cleanup() { rm -rf "$WORK"; if [[ -z $PUBKEY_FILE ]]; then rm -f "$PUBKEY"; fi; }
trap cleanup EXIT
if [[ -n $WHEEL ]]; then
    [[ -f $WHEEL ]] || fail "Local wheel missing: $WHEEL"
    WHEEL_NAME=$(basename "$WHEEL")
    cp "$WHEEL" "$WORK/$WHEEL_NAME"
    VERSION=$(python3 - "$WHEEL" <<'PY'
import re,sys
m=re.search(r'viska_server-([0-9]+(?:\.[0-9]+){2}(?:[a-zA-Z0-9.]*)?)-', sys.argv[1].rsplit('/',1)[-1])
if not m: raise SystemExit('Invalid Viska Server wheel filename')
print(m.group(1))
PY
)
else
    need curl; need base64
    curl -fsSL --max-filesize 65536 "$MANIFEST_URL" -o "$WORK/manifest.json"
    [[ $(wc -c < "$WORK/manifest.json" | tr -d ' ') -le 65536 ]] || fail 'Manifest too large'
    curl -fsSL --max-filesize 4096 "$MANIFEST_URL.sig" -o "$WORK/manifest.json.sig"
    base64 -d < "$WORK/manifest.json.sig" > "$WORK/signature.bin" || fail 'Invalid manifest signature encoding'
    openssl pkeyutl -verify -pubin -inkey "$PUBKEY" -rawin -in "$WORK/manifest.json" -sigfile "$WORK/signature.bin" >/dev/null || fail 'Manifest signature verification failed (OpenSSL 3 required)'
    python3 - "$WORK/manifest.json" > "$WORK/manifest-fields" <<'PY'
import json,re,sys
m=json.load(open(sys.argv[1]))
w=m['wheel']; v=m['version']
assert m['product']=='viska-server' and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', v)
assert w['url'].startswith('https://') and 0<int(w['size'])<=200*1024*1024
assert re.fullmatch('[0-9a-fA-F]{64}',w['sha256'])
assert isinstance(m.get('seq'), int) and not isinstance(m['seq'],bool) and m['seq']>0
print(v,w['url'],w['sha256'],w['size'],m['seq'])
PY
    read -r VERSION WHEEL_URL SHA SIZE INITIAL_SEQ < "$WORK/manifest-fields"
    WHEEL_NAME=${WHEEL_URL##*/}
    case $WHEEL_NAME in viska_server-*.whl) ;; *) fail 'Invalid wheel filename' ;; esac
    [[ $WHEEL_NAME =~ ^viska_server-[a-zA-Z0-9_.+-]+\.whl$ ]] || fail 'Invalid wheel filename'
    curl -fsSL --max-filesize 209715200 "$WHEEL_URL" -o "$WORK/$WHEEL_NAME"
    [[ $(wc -c < "$WORK/$WHEEL_NAME" | tr -d ' ') == "$SIZE" ]] || fail 'Wheel size mismatch'
    [[ $(openssl dgst -sha256 "$WORK/$WHEEL_NAME" | awk '{print $NF}') == "$SHA" ]] || fail 'Wheel SHA256 mismatch'
    [[ $INITIAL_SEQ =~ ^[0-9]+$ ]] || fail 'Invalid manifest seq'
    if [[ -f $(path /var/lib/viska-server-updater/state.json) ]]; then
        stored_seq=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("seq",0))' "$(path /var/lib/viska-server-updater/state.json)")
        ((INITIAL_SEQ >= stored_seq)) || fail 'Refusing to downgrade installed release'
    fi
fi
RELEASE=$(path "/opt/viska-server/releases/$VERSION")
if [[ ! -x $RELEASE/bin/viska-server ]]; then
    STAGING=${RELEASE}.tmp
    rm -rf "$STAGING"
    python3 -m venv "$STAGING"
    case $ACCEL in cuda) "$STAGING/bin/python" -m pip install "$WORK/${WHEEL_NAME}[cuda]" ;; *) "$STAGING/bin/python" -m pip install "$WORK/$WHEEL_NAME" ;; esac
    if [[ $ACCEL == rocm ]]; then "$STAGING/bin/python" -m pip install "$CT2_WHEEL"; fi
    mv "$STAGING" "$RELEASE"
fi
install -m 0755 "$DEPLOY_DIR/bin/viska-server" "$(path /opt/viska-server/bin/viska-server)"
install -m 0755 "$DEPLOY_DIR/bin/viska-server-updater" "$(path /opt/viska-server/bin/viska-server-updater)"
ln -sfn "$RELEASE" "$(path /opt/viska-server/current)"
ln -sfn "$(path /opt/viska-server/bin/viska-server)" "$(path /usr/local/bin/viska-server)"
ETC=$(path /etc/viska-server)
# Python 3.10 has no tomllib; the release venv carries tomli there.
TOML_PYTHON=python3
if ! python3 -c 'import tomllib' 2>/dev/null && "$RELEASE/bin/python" -c 'import tomli' 2>/dev/null; then
    TOML_PYTHON=$RELEASE/bin/python
fi
if [[ ! -f $ETC/secrets.env ]]; then
    TOKEN=$(openssl rand -base64 48 | tr -d '\n/+=' | cut -c1-48)
    KEY=
    LEGACY=$(path /etc/viska-remote/env)
    if [[ -f $LEGACY ]]; then
        previous_token=$(grep '^VISKA_REMOTE_TOKEN=' "$LEGACY" | head -n 1 | cut -d= -f2- || :)
        [[ -z $previous_token ]] || TOKEN=$previous_token
        KEY=$(grep '^OLLAMA_API_KEY=' "$LEGACY" | head -n 1 | cut -d= -f2- || :)
    elif [[ $YES != 1 ]]; then
        printf 'Ollama Cloud API key (empty skips): ' > /dev/tty
        IFS= read -rs KEY < /dev/tty || :
        printf '\n' > /dev/tty
    fi
    (umask 027; printf 'VISKA_SERVER_TOKEN=%s\nOLLAMA_API_KEY=%s\nOPENAI_COMPAT_API_KEY=\n' "$TOKEN" "$KEY" > "$ETC/secrets.env")
    chown root:viska-server "$ETC/secrets.env"; chmod 0640 "$ETC/secrets.env"
fi
if [[ -f $(path /etc/viska-remote/env) ]] && confirm 'Disable old viska-remote service (same port)?'; then systemctl disable --now viska-remote; fi
PUBLIC_URL=
if [[ $EXPOSE == tailscale ]]; then
    need tailscale
    tailscale serve --bg "--https=$PUBLIC_PORT" http://127.0.0.1:8765
    DNS=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin).get("Self",{}).get("DNSName","").rstrip("."))')
    if [[ -n $DNS ]]; then PUBLIC_URL="https://$DNS"; if [[ $PUBLIC_PORT != 443 ]]; then PUBLIC_URL+=":$PUBLIC_PORT"; fi; fi
elif [[ $EXPOSE == caddy ]]; then
    need curl; need gpg
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
    install -d -m 0755 "$(path /usr/share/keyrings)" "$(path /etc/apt/sources.list.d)"
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --batch --yes --dearmor -o "$(path /usr/share/keyrings/caddy-stable-archive-keyring.gpg)"
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt -o "$(path /etc/apt/sources.list.d/caddy-stable.list)"
    if [[ -n $ROOT ]]; then
        sed -i.bak "s|/usr/share/keyrings/|$ROOT/usr/share/keyrings/|g" "$(path /etc/apt/sources.list.d/caddy-stable.list)"
        rm -f "$(path /etc/apt/sources.list.d/caddy-stable.list.bak)"
    fi
    apt-get update; apt-get install -y caddy
    install -d -m 0755 "$(path /etc/caddy/Caddyfile.d)"
    cat > "$(path /etc/caddy/Caddyfile.d/viska-server.caddy)" <<EOF
$DOMAIN {
    request_body {
        max_size 64MB
    }
    reverse_proxy 127.0.0.1:8765
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Content-Type-Options nosniff
        -Server
    }
    log {
        output file /var/log/caddy/viska-server.log
        format filter {
            wrap json
            fields {
                request>uri query {
                    delete token
                }
            }
        }
    }
}
EOF
    CADDYFILE=$(path /etc/caddy/Caddyfile)
    touch "$CADDYFILE"
    grep -Fxq 'import Caddyfile.d/*.caddy' "$CADDYFILE" || printf '\nimport Caddyfile.d/*.caddy\n' >> "$CADDYFILE"
    if command -v ufw >/dev/null 2>&1 && ufw status | grep -q '^Status: active'; then ufw allow 80/tcp; ufw allow 443/tcp; fi
    systemctl reload caddy
    PUBLIC_URL="https://$DOMAIN"
fi
if [[ ! -f $ETC/config.toml ]]; then
    python3 - "$DEPLOY_DIR/config.toml.in" "$ETC/config.toml" "$MODEL_SV" "$MODEL_EN" "$MODEL_AUTO" "$HOME_MODEL" "$BUDGET" "$PUBLIC_URL" "$MANIFEST_URL" "$DEVICE" <<'PY'
from pathlib import Path
import sys
source, target, sv, en, auto, home, budget, url, manifest, device = sys.argv[1:]
s=Path(source).read_text()
for k,v in {'SV':sv,'EN':en,'AUTO':auto,'HOME':home,'BUDGET':budget,'PUBLIC_URL':url,'MANIFEST_URL':manifest,'DEVICE':device}.items():
    s=s.replace('@'+k+'@', v.replace('\\','\\\\').replace('"','\\"'))
Path(target).write_text(s)
PY
    chown root:viska-server "$ETC/config.toml"; chmod 0640 "$ETC/config.toml"
else
    mapfile -t preserved < <("$TOML_PYTHON" - "$ETC/config.toml" <<'PY'
import sys
try:
    import tomllib
except ImportError:
    import tomli as tomllib
with open(sys.argv[1], "rb") as config_file:
    config = tomllib.load(config_file)
for key in ("sv", "en", "auto"):
    print(config.get("languages", {}).get(key, ""))
PY
)
    if [[ $MODEL_SV != "${preserved[0]}" || $MODEL_EN != "${preserved[1]}" || $MODEL_AUTO != "${preserved[2]}" ]]; then
        printf 'WARNING: model flags differ from preserved config.toml; installing preserved mappings.\n' >&2
    fi
    MODEL_SV=${preserved[0]} MODEL_EN=${preserved[1]} MODEL_AUTO=${preserved[2]}
fi
if ((LAN)); then
    # Opt-in local network: create the certificate, switch the listener on, open the port to private networks.
    "$RELEASE/bin/python" -m viska_server lan enable --no-restart || fail 'Could not enable the local network'
    LAN_PORT=$("$TOML_PYTHON" - "$ETC/config.toml" <<'PY'
import sys
try:
    import tomllib
except ImportError:
    import tomli as tomllib
with open(sys.argv[1], "rb") as config_file:
    print(tomllib.load(config_file).get("server", {}).get("lan", {}).get("port", 8766))
PY
)
    [[ $LAN_PORT =~ ^[0-9]+$ ]] || fail 'Invalid local-network port in config.toml'
    if command -v ufw >/dev/null 2>&1 && ufw status | grep -q '^Status: active'; then
        for lan_net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do ufw allow from "$lan_net" to any port "$LAN_PORT" proto tcp; done
    fi
fi
# One-time changes to a kept config, such as progressive transcription on since 0.3.1.
"$RELEASE/bin/python" -m viska_server migrate || fail 'Could not update config.toml'
EXPOSE_LABEL=$EXPOSE
if ((LAN)); then
    if [[ $EXPOSE == none ]]; then EXPOSE_LABEL=lan; else EXPOSE_LABEL=$EXPOSE,lan; fi
fi
printf 'ACCEL=%s\nEXPOSE=%s\nPUBLIC_URL=%s\n' "$ACCEL" "$EXPOSE_LABEL" "$PUBLIC_URL" > "$ETC/install.env"
if ((LAN)); then printf 'LAN_PORT=%s\n' "$LAN_PORT" >> "$ETC/install.env"; fi
chmod 0644 "$ETC/install.env"
for unit in viska-server.service viska-server-update.service viska-server-update.timer; do
    install -m 0644 "$DEPLOY_DIR/systemd/$unit" "$(path "/etc/systemd/system/$unit")"
done
DROP=$(path /etc/systemd/system/viska-server.service.d)
install -d -m 0755 "$DROP"
MEM_KB=$(awk '/^MemTotal:/ { print $2; exit }' "$(path /proc/meminfo)")
[[ $MEM_KB =~ ^[0-9]+$ ]] || fail 'Cannot read MemTotal from /proc/meminfo'
printf '[Service]\nMemoryHigh=%sK\nMemoryMax=%sK\nMemorySwapMax=0\n' "$((MEM_KB * 70 / 100))" "$((MEM_KB * 85 / 100))" > "$DROP/10-memory.conf"
if [[ $ACCEL == rocm ]]; then printf '[Service]\nSupplementaryGroups=video render\n' > "$DROP/20-rocm.conf"; else rm -f "$DROP/20-rocm.conf"; fi
systemctl daemon-reload
models=()
for model in "$MODEL_SV" "$MODEL_EN" "$MODEL_AUTO"; do
    if [[ -n $model ]]; then
        found=0
        for existing in "${models[@]+"${models[@]}"}"; do [[ $existing != "$model" ]] || found=1; done
        [[ $found == 1 ]] || models+=("$model")
    fi
done
if ((${#models[@]})); then "$(path /opt/viska-server/bin/viska-server)" models install "${models[@]}"; fi
systemctl enable --now viska-server.service
READY=0
# Each probe is bounded, and the whole wait ends after 300 seconds however the probes behave.
HEALTH_DEADLINE=$((SECONDS + 300))
while ((SECONDS < HEALTH_DEADLINE)); do
    if curl -fsS --connect-timeout 3 --max-time 5 http://127.0.0.1:8765/health 2>/dev/null | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("ready") is True else 1)' 2>/dev/null; then READY=1; break; fi
    if [[ -n $ROOT ]]; then break; fi
    sleep 1
done
SELFTEST_RESULT='not run (service did not become ready)'
SELFTEST_OK=0
if [[ $READY == 1 ]]; then
    if SELFTEST_RESULT=$("$(path /opt/viska-server/bin/viska-server)" selftest 2>&1); then
        SELFTEST_OK=1
    fi
fi
systemctl enable --now viska-server-update.timer
printf '\nViska Server %s installed; accelerator=%s, exposure=%s, URL=%s\nSelftest: %s\n' "$VERSION" "$ACCEL" "$EXPOSE_LABEL" "${PUBLIC_URL:-local only}" "$SELFTEST_RESULT"
if [[ -n ${INITIAL_SEQ:-} && ! -f $(path /var/lib/viska-server-updater/state.json) ]]; then
    printf '{"seq":%s,"bad_versions":[]}\n' "$INITIAL_SEQ" > "$(path /var/lib/viska-server-updater/state.json)"
    chmod 0600 "$(path /var/lib/viska-server-updater/state.json)"
fi
configured_url=$("$TOML_PYTHON" - "$ETC/config.toml" <<'PY'
import sys
try:
    import tomllib
except ImportError:
    import tomli as tomllib
with open(sys.argv[1], "rb") as config_file:
    print(tomllib.load(config_file).get("server", {}).get("public_url", ""))
PY
)
if [[ -n $configured_url ]] || ((LAN)); then
    "$(path /opt/viska-server/bin/viska-server)" pair
else
    printf 'Service: %s; local address: http://127.0.0.1:8765\nSet server.public_url and run sudo viska-server pair to pair a client.\n' "$(systemctl is-active viska-server.service || printf unknown)"
fi
if [[ $SELFTEST_OK != 1 ]]; then
    fail "Service is installed but cannot transcribe. Selftest: $SELFTEST_RESULT. Run sudo viska-server doctor, check the driver/CUDA libraries and installed models, then rerun sudo viska-server selftest."
fi
