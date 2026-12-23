#!/usr/bin/env bash
#
# setup-station.sh - get a new station PC ready for collect.py to pull its records
#
# Run it ON the new station, as the user the collector will ssh in as (not root,
# not under sudo: it asks for the sudo password itself when it has to install).
#
#   ./setup-station.sh UR8        UR8 = the station's name in the Shift Report
#
# With nothing on the machine yet:
#
#   wget -qO- https://raw.githubusercontent.com/jonathango-rf/rf-stats/main/setup-station.sh | bash -s -- UR8
#
# What it does, skipping whatever is already in place (so it is safe to run again):
#   1. installs openssh-server, rsync, git and python3 if any is missing
#   2. starts sshd, has it start on boot, and lets it through ufw if that is on
#   3. lets the collector's ssh key log in as this user
#   4. clones rf-stats into ~/Workspace/operator-scripts/rf-stats, or updates it
#   5. saves the station name to ~/.rf-station
#   6. runs `stats.py --export`, the command the collector runs over ssh
# and then prints the two commands to run on the collector to add this station.
#
# Without a name it keeps the one in ~/.rf-station, or asks.

set -euo pipefail

REPO_URL="${RF_STATS_REPO:-https://github.com/jonathango-rf/rf-stats.git}"
# Where collect.py looks for stats.py on a station (its STATION_FOLDER).
DEST="$HOME/Workspace/operator-scripts/rf-stats"
# The collector's public key: ~/.ssh/id_ed25519.pub of the user whose cron runs
# collect.py. Change it here, or pass RF_COLLECTOR_KEY, if the collector moves.
COLLECTOR_KEY="${RF_COLLECTOR_KEY:-ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFvLgNIld/MdXgqwBPCSWrJ8uTIwd1g+VAKI/8MHvJZ5 rf-stats-collector}"
# Where the station software keeps its sessions (CORE_APPS in stats.py).
DATA_DIR="/opt/roboforce-core-apps"
STATION_FILE="$HOME/.rf-station"

say()  { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

ssh_listening() { ss -ltn 2>/dev/null | grep -qE ':22[[:space:]]'; }

# Everything runs from main, called on the last line, so bash has read the whole
# script before any of it runs: a download cut short does nothing, and step 4
# updating this very file cannot change the run in hand.
main() {
    [ "$(id -u)" -ne 0 ] || die "run this as the station's own user, not root or sudo"

    local name="${1:-}"
    if [ -z "$name" ] && [ -s "$STATION_FILE" ]; then
        name="$(tr -d '\n' < "$STATION_FILE")"
    fi
    if [ -z "$name" ]; then
        # From the terminal, as stdin is the script itself when it is piped into bash.
        { read -r -p "Station name (as labelled in the Shift Report): " name < /dev/tty; } 2>/dev/null \
            || die "no station name: run it as  setup-station.sh UR8"
    fi
    [ -n "$name" ] || die "no station name: run it as  setup-station.sh UR8"
    case "$name" in */*) die "a station name cannot have a / in it: $name" ;; esac

    local missing=() tool
    for tool in git rsync python3; do
        command -v "$tool" >/dev/null || missing+=("$tool")
    done
    [ -x /usr/sbin/sshd ] || missing+=(openssh-server)
    if [ "${#missing[@]}" -gt 0 ]; then
        say "Installing ${missing[*]}"
        sudo apt-get update || warn "apt-get update failed; trying the install anyway"
        sudo apt-get install -y "${missing[@]}"
    fi

    # ssh.socket is what is enabled where sshd is started on demand (Ubuntu 24.04).
    if ! ssh_listening || ! { systemctl is-enabled --quiet ssh 2>/dev/null \
                              || systemctl is-enabled --quiet ssh.socket 2>/dev/null; }; then
        say "Starting sshd, now and on every boot"
        sudo systemctl enable --now ssh
    fi
    ssh_listening || die "sshd is not listening on port 22: see  systemctl status ssh"
    if grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
        say "Letting ssh through the firewall"
        sudo ufw allow 22/tcp
    fi

    local keys="$HOME/.ssh/authorized_keys"
    mkdir -p "$HOME/.ssh"
    touch "$keys"
    # sshd ignores the file when anyone else can write to it or to its folder.
    chmod 700 "$HOME/.ssh"
    chmod 600 "$keys"
    if grep -qF "$(awk '{print $2}' <<<"$COLLECTOR_KEY")" "$keys"; then
        say "The collector's key can already log in"
    else
        say "Letting the collector's key log in as $(id -un)"
        # A last line with no newline would otherwise swallow the key.
        [ -z "$(tail -c1 "$keys")" ] || echo >> "$keys"
        printf '%s\n' "$COLLECTOR_KEY" >> "$keys"
    fi

    if [ -d "$DEST/.git" ]; then
        say "Updating $DEST"
        git -C "$DEST" pull --ff-only || warn "could not update $DEST; left as it is"
    elif [ -e "$DEST" ] && [ -n "$(ls -A "$DEST")" ]; then
        die "$DEST is there but is not a clone of rf-stats: move it aside and run this again"
    else
        say "Cloning rf-stats into $DEST"
        mkdir -p "$(dirname "$DEST")"
        git clone "$REPO_URL" "$DEST"
    fi

    if [ "$(cat "$STATION_FILE" 2>/dev/null)" != "$name" ]; then
        say "Naming this station $name"
        printf '%s\n' "$name" > "$STATION_FILE"
    fi

    [ -d "$DATA_DIR" ] || warn "$DATA_DIR is not there: no sessions to collect until the station software is installed"
    say "Running the export the collector will run"
    python3 "$DEST/stats.py" --export || die "the export failed, so collect.py would fail on this station too"

    local ip target
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
    [ -n "$ip" ] || ip="$(hostname -I | awk '{print $1}')"
    target="$(id -un)@$ip"
    say "Station $name is ready. On the collector, in its rf-stats folder, run:"
    cat <<EOF

    ssh -o StrictHostKeyChecking=accept-new $target true
    echo $target >> stations.txt

The first trusts this machine's host key, which collect.py cannot do by itself.
It should be this one:

EOF
    ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null | sed 's/^/    /' || true
}

main "$@"
