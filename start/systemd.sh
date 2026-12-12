#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./start/systemd.sh [mila|observatory|both]

Generate systemd user units for an existing local installation.
Without an argument, choose the services interactively.
Units are written to ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user.
EOF
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

[[ $# -le 1 ]] || die "expected one service choice (see --help)"
choice="${1:-}"
if [[ $# -eq 0 ]]; then
    [[ -t 0 ]] || die "specify mila, observatory or both"
    printf '1) Mila\n2) Observatory\n3) Both\n'
    read -r -p 'Choose [1-3]: ' choice || die "no service selected"
fi

case "$choice" in
    -h|--help) usage; exit 0 ;;
    mila|1) units=(mila.service) ;;
    observatory|2) units=(mila-observatory.service) ;;
    both|3) units=(mila.service mila-observatory.service) ;;
    *) die "expected mila, observatory or both (see --help)" ;;
esac

cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
project_root="$PWD"
[[ "$project_root" != *$'\n'* && "$project_root" != *$'\r'* ]] ||
    die "the project path contains a line break"
[[ -f "$project_root/.venv/bin/python" && -x "$project_root/.venv/bin/python" ]] ||
    die "missing executable .venv/bin/python; run ./start/install.sh first"

unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p -- "$unit_dir"

# Both directives expand % specifiers. ExecStart also parses quoted arguments.
unit_root="${project_root//%/%%}"
unit_python="$unit_root/.venv/bin/python"
unit_python="${unit_python//\\/\\\\}"
unit_python="${unit_python//\"/\\\"}"

temp_file=''
trap 'if [[ -n "$temp_file" ]]; then rm -f -- "$temp_file"; fi' EXIT
for unit in "${units[@]}"; do
    case "$unit" in
        mila.service)
            description='Mila Telegram userbot'
            arguments='main.py'
            ;;
        mila-observatory.service)
            description='Mila Observatory'
            arguments='-m Mila_observatory.server'
            ;;
    esac

    temp_file="$(mktemp -- "$unit_dir/.$unit.XXXXXX")"
    cat > "$temp_file" <<EOF
[Unit]
Description=$description

[Service]
Type=exec
WorkingDirectory=$unit_root/
ExecStart=":$unit_python" -u $arguments
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
EOF
    mv -fT -- "$temp_file" "$unit_dir/$unit"
    temp_file=''
    printf 'Created %s\n' "$unit_dir/$unit"
done

printf '\nTo reload units and enable the selected services:\n'
printf '  systemctl --user daemon-reload\n'
printf '  systemctl --user enable --now %s\n' "${units[*]}"
