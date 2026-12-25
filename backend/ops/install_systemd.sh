#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
OPS_DIR="$SCRIPT_DIR"
BACKEND_DIR="$(cd -- "$OPS_DIR/.." && pwd)"
SYSTEMD_SOURCE_DIR="$OPS_DIR/systemd"
POLKIT_RULES_SOURCE="$OPS_DIR/polkit/50-airqmon-poweroff.rules"

APP_USER="${SUDO_USER:-admin}"
INPUT_USER=""
CONFIG_PATH="/etc/airqmon/airqmon.env"
LAUNCHER_PATH="/usr/local/bin/airqmon-launch"
SYSTEMD_DIR="/etc/systemd/system"
POLKIT_RULES_DIR="/etc/polkit-1/rules.d"
PYTHON_PATH="$BACKEND_DIR/venv/bin/python"
DB_PATH="$BACKEND_DIR/data.db"
APP_ENV_FILE="$BACKEND_DIR/.env"
WEB_HOST="127.0.0.1"
WEB_PORT="8000"
POLL_INTERVAL="5"
DISPLAY_BRIGHTNESS_GPIO="18"
PINCTRL_PATH="/usr/bin/pinctrl"
FORCE_CONFIG="0"
START_TARGET="0"
UNIT_TMP_DIR=""

cleanup() {
    if [[ -n "${UNIT_TMP_DIR:-}" ]]; then
        rm -rf -- "$UNIT_TMP_DIR"
    fi
}

trap cleanup EXIT

usage() {
    cat <<EOF
Usage: sudo bash backend/ops/install_systemd.sh [options]

Options:
  --app-user USER                User for collector, web, alerter, and display
  --input-user USER              User for input service (default: same as --app-user)
  --python PATH                  Python interpreter path
  --db PATH                      SQLite database path
  --app-env-file PATH            Application env file used by web and alerter
  --web-host HOST                Uvicorn host (default: 127.0.0.1)
  --web-port PORT                Uvicorn port (default: 8000)
  --poll-interval SECONDS        Shared collector, alerter, and display interval
  --display-brightness-gpio PIN  GPIO used for display brightness cleanup
  --pinctrl PATH                 pinctrl binary path
  --config-path PATH             Shared AirQMon service config path
  --launcher-path PATH           Installed launcher path
  --systemd-dir PATH             systemd unit directory
  --polkit-dir PATH              polkit rules directory (default: /etc/polkit-1/rules.d)
  --force-config                 Overwrite an existing shared service config
  --start                        Enable and start airqmon.target after install
  --help                         Show this help text
EOF
}

log() {
    printf '%s\n' "$*" >&2
}

fail() {
    log "$*"
    exit 1
}

escape_sed_replacement() {
    printf '%s' "$1" | sed 's/[\/&]/\\&/g'
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --app-user)
                APP_USER="$2"
                shift 2
                ;;
            --input-user)
                INPUT_USER="$2"
                shift 2
                ;;
            --python)
                PYTHON_PATH="$2"
                shift 2
                ;;
            --db)
                DB_PATH="$2"
                shift 2
                ;;
            --app-env-file)
                APP_ENV_FILE="$2"
                shift 2
                ;;
            --web-host)
                WEB_HOST="$2"
                shift 2
                ;;
            --web-port)
                WEB_PORT="$2"
                shift 2
                ;;
            --poll-interval)
                POLL_INTERVAL="$2"
                shift 2
                ;;
            --display-brightness-gpio)
                DISPLAY_BRIGHTNESS_GPIO="$2"
                shift 2
                ;;
            --pinctrl)
                PINCTRL_PATH="$2"
                shift 2
                ;;
            --config-path)
                CONFIG_PATH="$2"
                shift 2
                ;;
            --launcher-path)
                LAUNCHER_PATH="$2"
                shift 2
                ;;
            --systemd-dir)
                SYSTEMD_DIR="$2"
                shift 2
                ;;
            --polkit-dir)
                POLKIT_RULES_DIR="$2"
                shift 2
                ;;
            --force-config)
                FORCE_CONFIG="1"
                shift
                ;;
            --start)
                START_TARGET="1"
                shift
                ;;
            --help)
                usage
                exit 0
                ;;
            *)
                usage
                fail "Unknown option: $1"
                ;;
        esac
    done
}

require_root() {
    if [[ "$EUID" -ne 0 ]]; then
        fail "Run this installer with sudo or as root."
    fi
}

validate_inputs() {
    if [[ -z "$INPUT_USER" ]]; then
        INPUT_USER="$APP_USER"
    fi

    [[ "$APP_USER" =~ ^[a-zA-Z0-9._-]+$ ]] || fail "Invalid --app-user value: $APP_USER"
    [[ "$INPUT_USER" =~ ^[a-zA-Z0-9._-]+$ ]] || fail "Invalid --input-user value: $INPUT_USER"

    if [[ "$INPUT_USER" != "root" && "$INPUT_USER" != "$APP_USER" ]]; then
        log "Warning: --input-user ($INPUT_USER) differs from --app-user ($APP_USER); non-root layout toggling requires both services to run as the same user."
    fi

    command -v systemctl >/dev/null 2>&1 || fail "systemctl was not found. This installer is intended for systemd-based Linux systems."
    [[ -d "$BACKEND_DIR/src" ]] || fail "Missing source directory at $BACKEND_DIR/src"
    [[ -f "$OPS_DIR/airqmon-launch.sh" ]] || fail "Missing launcher script at $OPS_DIR/airqmon-launch.sh"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon.target" ]] || fail "Missing target unit at $SYSTEMD_SOURCE_DIR/airqmon.target"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon-collector.service" ]] || fail "Missing collector unit in $SYSTEMD_SOURCE_DIR"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon-web.service" ]] || fail "Missing web unit in $SYSTEMD_SOURCE_DIR"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon-alerter.service" ]] || fail "Missing alerter unit in $SYSTEMD_SOURCE_DIR"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon-display.service" ]] || fail "Missing display unit in $SYSTEMD_SOURCE_DIR"
    [[ -f "$SYSTEMD_SOURCE_DIR/airqmon-input.service" ]] || fail "Missing input unit in $SYSTEMD_SOURCE_DIR"
    if [[ "$INPUT_USER" != "root" ]]; then
        [[ -f "$POLKIT_RULES_SOURCE" ]] || fail "Missing polkit rule template at $POLKIT_RULES_SOURCE"
    fi
    [[ -x "$PYTHON_PATH" ]] || fail "Python interpreter was not found or is not executable: $PYTHON_PATH"
}

render_unit() {
    local source_path="$1"
    local target_path="$2"
    local service_user="$3"
    local escaped_user

    escaped_user="$(escape_sed_replacement "$service_user")"
    sed "s/^User=.*/User=${escaped_user}/" "$source_path" >"$target_path"
}

write_config() {
    local config_dir
    config_dir="$(dirname -- "$CONFIG_PATH")"
    install -d -m 755 "$config_dir"

    if [[ -f "$CONFIG_PATH" && "$FORCE_CONFIG" != "1" ]]; then
        log "Keeping existing AirQMon service config at $CONFIG_PATH"
        if grep -Eq '^[[:space:]]*AIRQMON_WEB_HOST=0\.0\.0\.0([[:space:]]|$)' "$CONFIG_PATH"; then
            log "Warning: $CONFIG_PATH still sets AIRQMON_WEB_HOST=0.0.0.0. Change it to 127.0.0.1 (or rerun with --force-config) unless direct LAN access without a reverse proxy is intended."
        fi
        return
    fi

    cat >"$CONFIG_PATH" <<EOF
# Shared runtime settings used by the AirQMon systemd wrapper.
AIRQMON_BACKEND_DIR=$BACKEND_DIR
AIRQMON_PYTHON=$PYTHON_PATH
AIRQMON_DB_PATH=$DB_PATH
AIRQMON_APP_ENV_FILE=$APP_ENV_FILE

AIRQMON_WEB_HOST=$WEB_HOST
AIRQMON_WEB_PORT=$WEB_PORT

AIRQMON_POLL_INTERVAL=$POLL_INTERVAL

AIRQMON_DISPLAY_BRIGHTNESS_GPIO=$DISPLAY_BRIGHTNESS_GPIO
AIRQMON_PINCTRL=$PINCTRL_PATH
EOF
    chmod 644 "$CONFIG_PATH"
    log "Wrote AirQMon service config to $CONFIG_PATH"
}

install_launcher() {
    install -d -m 755 "$(dirname -- "$LAUNCHER_PATH")"
    install -m 755 "$OPS_DIR/airqmon-launch.sh" "$LAUNCHER_PATH"
    log "Installed launcher to $LAUNCHER_PATH"
}

install_units() {
    UNIT_TMP_DIR="$(mktemp -d)"

    render_unit "$SYSTEMD_SOURCE_DIR/airqmon-collector.service" "$UNIT_TMP_DIR/airqmon-collector.service" "$APP_USER"
    render_unit "$SYSTEMD_SOURCE_DIR/airqmon-web.service" "$UNIT_TMP_DIR/airqmon-web.service" "$APP_USER"
    render_unit "$SYSTEMD_SOURCE_DIR/airqmon-alerter.service" "$UNIT_TMP_DIR/airqmon-alerter.service" "$APP_USER"
    render_unit "$SYSTEMD_SOURCE_DIR/airqmon-display.service" "$UNIT_TMP_DIR/airqmon-display.service" "$APP_USER"
    render_unit "$SYSTEMD_SOURCE_DIR/airqmon-input.service" "$UNIT_TMP_DIR/airqmon-input.service" "$INPUT_USER"

    install -d -m 755 "$SYSTEMD_DIR"
    install -m 644 "$UNIT_TMP_DIR/airqmon-collector.service" "$SYSTEMD_DIR/airqmon-collector.service"
    install -m 644 "$UNIT_TMP_DIR/airqmon-web.service" "$SYSTEMD_DIR/airqmon-web.service"
    install -m 644 "$UNIT_TMP_DIR/airqmon-alerter.service" "$SYSTEMD_DIR/airqmon-alerter.service"
    install -m 644 "$UNIT_TMP_DIR/airqmon-display.service" "$SYSTEMD_DIR/airqmon-display.service"
    install -m 644 "$UNIT_TMP_DIR/airqmon-input.service" "$SYSTEMD_DIR/airqmon-input.service"
    install -m 644 "$SYSTEMD_SOURCE_DIR/airqmon.target" "$SYSTEMD_DIR/airqmon.target"
    rm -rf -- "$UNIT_TMP_DIR"
    UNIT_TMP_DIR=""
    log "Installed AirQMon systemd units into $SYSTEMD_DIR"
}

install_polkit_rule() {
    local target_rule="$POLKIT_RULES_DIR/50-airqmon-poweroff.rules"
    if [[ "$INPUT_USER" == "root" ]]; then
        rm -f "$target_rule"
        return
    fi

    if [[ "$POLKIT_RULES_DIR" == "/etc/polkit-1/rules.d" ]] && \
       ! command -v polkitd >/dev/null 2>&1 && \
       [[ ! -x /usr/lib/polkit-1/polkitd && ! -x /usr/libexec/polkitd ]]; then
        log "Warning: polkitd was not detected; non-root button shutdown requires polkitd to be installed."
    fi

    local escaped_user
    escaped_user="$(escape_sed_replacement "$INPUT_USER")"
    if [[ ! -d "$POLKIT_RULES_DIR" ]]; then
        install -d -m 755 "$POLKIT_RULES_DIR"
    fi
    UNIT_TMP_DIR="$(mktemp -d)"
    sed "s/__AIRQMON_INPUT_USER__/${escaped_user}/g" "$POLKIT_RULES_SOURCE" >"$UNIT_TMP_DIR/50-airqmon-poweroff.rules"
    install -m 644 "$UNIT_TMP_DIR/50-airqmon-poweroff.rules" "$target_rule"
    rm -rf -- "$UNIT_TMP_DIR"
    UNIT_TMP_DIR=""
    log "Installed scoped polkit poweroff rule for $INPUT_USER at $target_rule"
}

reload_systemd() {
    systemctl daemon-reload
    systemctl enable airqmon.target
    if [[ "$START_TARGET" == "1" ]]; then
        systemctl start airqmon.target
        log "Enabled and started airqmon.target"
    else
        log "Enabled airqmon.target"
    fi
}

print_notes() {
    if [[ ! -f "$APP_ENV_FILE" ]]; then
        log "Warning: $APP_ENV_FILE does not exist yet. Create it from backend/.env.sample before relying on web push alerts."
    fi

    cat <<EOF

AirQMon systemd wrapper installed.

Shared config:
  $CONFIG_PATH

Aggregate target:
  sudo systemctl status airqmon.target
  sudo systemctl restart airqmon.target

Individual logs:
  sudo journalctl -u airqmon-web -f
  sudo journalctl -u airqmon-display -f
EOF
}

main() {
    parse_args "$@"
    require_root
    validate_inputs
    install_launcher
    write_config
    install_units
    install_polkit_rule
    reload_systemd
    print_notes
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
