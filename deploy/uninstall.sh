#!/usr/bin/env bash
set -euo pipefail
ROOT=${VISKA_SERVER_ROOT:-}
if [[ -n $ROOT ]]; then ROOT=${ROOT%/}; fi
path() { printf '%s%s' "$ROOT" "$1"; }
PURGE=0 YES=0
while (($#)); do
    case $1 in
        --purge) PURGE=1 ;; --yes) YES=1 ;; *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done
[ "$(id -u)" -eq 0 ] || { echo 'Run as root' >&2; exit 1; }
systemctl disable --now viska-server-update.timer viska-server.service || :
systemctl stop viska-server-update.service || :
rm -f "$(path /etc/systemd/system/viska-server.service)" "$(path /etc/systemd/system/viska-server-update.service)" "$(path /etc/systemd/system/viska-server-update.timer)"
rm -rf "$(path /etc/systemd/system/viska-server.service.d)"
rm -f "$(path /opt/viska-server/bin/viska-server)" "$(path /opt/viska-server/bin/viska-server-updater)" "$(path /usr/local/bin/viska-server)"
rm -f "$(path /etc/caddy/Caddyfile.d/viska-server.caddy)"
if command -v caddy >/dev/null 2>&1 && [[ -f $(path /etc/caddy/Caddyfile) ]]; then systemctl reload caddy || :; fi
if [[ -f $(path /etc/viska-server/install.env) ]] && grep -Eqx 'EXPOSE=tailscale(,lan)?' "$(path /etc/viska-server/install.env)" && command -v tailscale >/dev/null 2>&1; then
    if [[ $YES == 1 ]]; then
        echo 'Tailscale serve was not reset; run tailscale serve reset after checking for other services.'
    else
        printf 'Reset all Tailscale serve rules (may affect other services)? [y/N] ' > /dev/tty
        answer=; IFS= read -r answer < /dev/tty || :
        if [[ $answer == [yY]* ]]; then tailscale serve reset; fi
    fi
fi
# Remove exactly the firewall rules install.sh added for the local-network listener.
INSTALL_ENV=$(path /etc/viska-server/install.env)
CONFIG_TOML=$(path /etc/viska-server/config.toml)
# install.env names the rules; a later install run with other arguments may have rewritten it,
# so an enabled [server.lan] table in the config counts as well.
LAN_FROM_ENV=0; LAN_FROM_CONFIG=0
if [[ -f $INSTALL_ENV ]] && grep -Eq '^EXPOSE=(lan|.*,lan)$' "$INSTALL_ENV"; then LAN_FROM_ENV=1; fi
if [[ -f $CONFIG_TOML ]] && grep -q '^\[server\.lan\]' "$CONFIG_TOML"; then LAN_FROM_CONFIG=1; fi
if (( LAN_FROM_ENV || LAN_FROM_CONFIG )) && command -v ufw >/dev/null 2>&1; then
    LAN_PORT=
    if (( LAN_FROM_ENV )); then LAN_PORT=$(sed -n 's/^LAN_PORT=\([0-9][0-9]*\)$/\1/p' "$INSTALL_ENV" | head -n 1); fi
    if [[ -z $LAN_PORT && $LAN_FROM_CONFIG == 1 ]]; then
        LAN_PORT=$(awk '/^\[/{lan=($0=="[server.lan]")} lan && /^port[ \t]*=/{gsub(/[^0-9]/,"",$0); print; exit}' "$CONFIG_TOML")
    fi
    LAN_PORT=${LAN_PORT:-8766}
    for lan_net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do ufw delete allow from "$lan_net" to any port "$LAN_PORT" proto tcp || :; done
fi
if [[ $PURGE == 1 ]]; then
    rm -rf "$(path /opt/viska-server)" "$(path /etc/viska-server)" "$(path /var/lib/viska-server)" "$(path /var/lib/viska-server-updater)"
    if id viska-server >/dev/null 2>&1; then userdel viska-server; fi
fi
systemctl daemon-reload
printf 'Viska Server uninstalled%s.\n' "$(if [[ $PURGE == 1 ]]; then printf ' and purged'; fi)"
