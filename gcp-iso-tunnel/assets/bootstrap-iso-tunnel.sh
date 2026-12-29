#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

TUNNEL_USER=iso-tunnel
TUNNEL_PUBKEY=
ADMIN_USER=
ADMIN_PUBKEY=
SWAP_SIZE_GB=2
ENABLE_BBR=1
DRY_RUN=0

usage() {
    cat <<'HELP'
Usage: bootstrap-iso-tunnel.sh [options]
  --tunnel-user NAME         Local forwarding account (default iso-tunnel)
  --tunnel-pubkey-file PATH  OpenSSH public keys, required if no keys exist
  --admin-user NAME          Create if missing, without granting sudo
  --admin-pubkey-file PATH   Add public keys for --admin-user
  --swap-size-gb N           Size of a new /swapfile in GiB (default 2, 0 skips)
  --enable-bbr               Set fq and BBR (default)
  --no-bbr                   Skip fq and BBR tuning
  --dry-run                  Print the plan without root or host changes
  --help                     Print this help

Run as root on Ubuntu with 05-iso-tunnel.conf alongside this script.
Existing keys and active swap are preserved. Public keys are never printed.
Verify checks for active swap and BBR/fq even when their setup is skipped.
HELP
}

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

while (($#)); do
    case "$1" in
        --tunnel-user|--tunnel-pubkey-file|--admin-user|--admin-pubkey-file|--swap-size-gb)
            [[ $# -ge 2 && -n $2 && $2 != --* ]] || die "$1 needs a value"
            case "$1" in
                --tunnel-user) TUNNEL_USER=$2 ;;
                --tunnel-pubkey-file) TUNNEL_PUBKEY=$2 ;;
                --admin-user) ADMIN_USER=$2 ;;
                --admin-pubkey-file) ADMIN_PUBKEY=$2 ;;
                --swap-size-gb) SWAP_SIZE_GB=$2 ;;
            esac
            shift ;;
        --enable-bbr) ENABLE_BBR=1 ;;
        --no-bbr) ENABLE_BBR=0 ;;
        --dry-run) DRY_RUN=1 ;;
        --help) usage; exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
    shift
done

validate_user() {
    [[ $1 =~ ^[a-zA-Z_][a-zA-Z0-9_.-]{0,31}$ && $1 != root ]] ||
        die "Expected a non-root POSIX account name (1-32 characters)"
}

validate_user "$TUNNEL_USER"
[[ -z $ADMIN_USER ]] || validate_user "$ADMIN_USER"
[[ $TUNNEL_USER != "$ADMIN_USER" ]] || die "Admin and tunnel accounts must differ"
[[ -z $ADMIN_PUBKEY || -n $ADMIN_USER ]] || die "--admin-pubkey-file requires --admin-user"
[[ $SWAP_SIZE_GB =~ ^[0-9]+$ ]] || die "--swap-size-gb must be a non-negative integer"
while [[ $SWAP_SIZE_GB == 0?* ]]; do SWAP_SIZE_GB=${SWAP_SIZE_GB#0}; done

if ((DRY_RUN)); then
    printf 'DRY RUN (no changes)\n'
    printf 'Check SSH candidate with sshd -t, set /usr/sbin/nologin for %s\n' "$TUNNEL_USER"
    printf 'Resolve UID, validate nft -c -f and enable iso-tunnel-guard.service before SSH\n'
    printf 'Install 05-iso-tunnel.conf, verify and reload active SSH or retain ssh.socket\n'
    if [[ -n $TUNNEL_PUBKEY ]]; then
        printf 'Merge tunnel public keys from %q\n' "$TUNNEL_PUBKEY"
    else
        printf 'Require valid public keys in /home/%s/.ssh/authorized_keys without symlinks at apply time\n' "$TUNNEL_USER"
    fi
    if [[ -n $ADMIN_USER ]]; then
        printf 'Ensure admin %s exists (no sudo changes)\n' "$ADMIN_USER"
        [[ -z $ADMIN_PUBKEY ]] || printf 'Merge admin public keys from %q\n' "$ADMIN_PUBKEY"
    fi
    printf 'Swap size for creation: %s GiB (0 skips), swappiness=10, enable BBR/fq=%s\n' \
        "$SWAP_SIZE_GB" "$ENABLE_BBR"
    exit 0
fi

((EUID == 0)) || die "Run as root, or use --dry-run"
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
template="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/05-iso-tunnel.conf"
ssh_dir=/etc/ssh/sshd_config.d
ssh_conf=$ssh_dir/05-iso-tunnel.conf
guard=/etc/nftables-iso-tunnel-guard.nft
unit=/etc/systemd/system/iso-tunnel-guard.service
tuning=/etc/sysctl.d/99-iso-tunnel-vps.conf
tunnel_home=/home/$TUNNEL_USER

[[ -r $template ]] || die "Missing $template"
for tool in sshd ssh-keygen systemctl runuser flock; do
    command -v "$tool" >/dev/null || die "Missing executable: $tool"
done
if [[ -z $TUNNEL_PUBKEY ]]; then
    existing_keys=$tunnel_home/.ssh/authorized_keys
    [[ ! -L "$tunnel_home/.ssh" && ! -L "$existing_keys" ]] ||
        die "Refusing symlink at $tunnel_home/.ssh or $existing_keys"
    [[ -f $existing_keys && -s $existing_keys ]] ||
        die "No existing tunnel keys. Supply --tunnel-pubkey-file"
    ssh-keygen -lf "$existing_keys" >/dev/null 2>&1 ||
        die "No valid public keys in $existing_keys. Supply --tunnel-pubkey-file"
fi
exec 9>/run/iso-tunnel-bootstrap.lock
flock -n 9 || die "Another bootstrap is running"
stage=$(mktemp -d /etc/.iso-tunnel.XXXXXXXX)
swap_tmp=
cleanup() {
    [[ -z $swap_tmp ]] || rm -f -- "$swap_tmp"
    rm -rf -- "$stage"
}
trap cleanup EXIT

# Copy validated public lines once, before changing accounts or installing packages.
stage_keys() {
    local line
    [[ -f $1 && -r $1 ]] || die "Cannot read public key file: $1"
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line%$'\r'}
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        ssh-keygen -lf - <<< "$line" >/dev/null 2>&1 || die "Invalid public key in $1"
        printf '%s\n' "$line" >> "$2"
    done < "$1"
    [[ -s $2 ]] || die "No public keys in $1"
}
[[ -z $TUNNEL_PUBKEY ]] || stage_keys "$TUNNEL_PUBKEY" "$stage/tunnel.pub"
[[ -z $ADMIN_PUBKEY ]] || stage_keys "$ADMIN_PUBKEY" "$stage/admin.pub"

# Run all writes in a user-controlled home under that user's own UID.
merge_keys() {
    set -euo pipefail
    umask 077
    cd -- "$1" || return 1
    local dst=.ssh/authorized_keys fingerprints line fingerprint
    if [[ -L .ssh || ( -e .ssh && ! -d .ssh ) ]]; then
        printf 'ERROR: refusing symlink or non-directory at %s/.ssh\n' "$1" >&2
        return 1
    fi
    if [[ -L $dst || ( -e $dst && ! -f $dst ) ]]; then
        printf 'ERROR: refusing symlink or non-regular file at %s/%s\n' "$1" "$dst" >&2
        return 1
    fi
    mkdir -p .ssh
    chmod 700 .ssh
    [[ -e $dst ]] || touch "$dst"
    chmod 600 "$dst"
    fingerprints=$(ssh-keygen -lf "$dst" 2>/dev/null | awk '{print $2}' || true)
    while IFS= read -r line; do
        fingerprint=$(ssh-keygen -lf - <<< "$line" | awk '{print $2}')
        if ! grep -Fxq -- "$fingerprint" <<< "$fingerprints"; then
            if [[ -s $dst && -n $(tail -c 1 "$dst") ]]; then printf '\n' >> "$dst"; fi
            printf '%s\n' "$line" >> "$dst"
            fingerprints+=$'\n'"$fingerprint"
        fi
    done
}

# Validate the entire Ubuntu include tree, with exactly one candidate at its
# normal lexical position. No candidate or backup can match the live glob.
mkdir -p "$stage/dropins" "$ssh_dir"
[[ -d /run/sshd ]] || install -d -m 0755 /run/sshd
for snippet in "$ssh_dir"/*.conf; do
    [[ -f $snippet && $snippet != "$ssh_conf" ]] || continue
    ln -s -- "$snippet" "$stage/dropins/"
done
candidate=$stage/dropins/05-iso-tunnel.conf
sed "s/^Match User iso-tunnel$/Match User $TUNNEL_USER/" "$template" > "$candidate"
awk -v dir="$stage/dropins" '
    tolower($1) == "include" {
        found += gsub(/(\/etc\/ssh\/)?sshd_config[.]d\/[*][.]conf/, dir "/*.conf")
    }
    {print}
    END {if (!found) exit 1}
' /etc/ssh/sshd_config > "$stage/sshd_config" || die "Missing Ubuntu sshd_config.d/*.conf Include"

check_sshd() {
    local effective line
    sshd -t "$@" || return 1
    effective=$(sshd -T "$@" -C "user=$TUNNEL_USER,host=localhost,addr=127.0.0.1") || return 1
    # Check the effective settings too. An earlier Match can win even when
    # the candidate passes the syntax test.
    while read -r line; do
        [[ -n $line && $line != Match* ]] || continue
        if ! grep -Fxiq -- "$line" <<< "$effective"; then
            printf 'Unexpected effective SSH setting, expected %s\n' "$line" >&2
            return 1
        fi
    done < "$candidate"
    grep -Fxiq 'maxsessions 0' <<< "$effective"
}
check_sshd -f "$stage/sshd_config" || die "Candidate SSH configuration rejected"

if ! command -v nft >/dev/null; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nftables
fi

if ! id -u "$TUNNEL_USER" >/dev/null 2>&1; then
    useradd -m -d "$tunnel_home" -s /usr/sbin/nologin "$TUNNEL_USER"
fi
ISO_UID="$(id -u "$TUNNEL_USER")"
[[ $ISO_UID =~ ^[1-9][0-9]*$ ]] || die "Invalid tunnel UID"
[[ $(getent passwd "$TUNNEL_USER" | cut -d: -f6) == "$tunnel_home" ]] || die "Unexpected tunnel home"
if [[ -n $ADMIN_USER ]] && id -u "$ADMIN_USER" >/dev/null 2>&1; then
    admin_uid=$(id -u "$ADMIN_USER")
    [[ $admin_uid != 0 && $admin_uid != "$ISO_UID" ]] || die "Unsafe admin UID"
fi
if [[ $(getent passwd "$TUNNEL_USER" | cut -d: -f7) != /usr/sbin/nologin ]]; then
    usermod -s /usr/sbin/nologin "$TUNNEL_USER"
fi

cat > "$stage/guard.nft" <<NFT
table inet iso_tunnel_guard
delete table inet iso_tunnel_guard
table inet iso_tunnel_guard {
    chain output {
        type filter hook output priority filter - 10; policy accept;
        meta skuid $ISO_UID ip daddr 127.0.0.53 udp dport 53 accept
        meta skuid $ISO_UID ip daddr 127.0.0.53 tcp dport 53 accept
        meta nfproto ipv4 meta skuid $ISO_UID fib daddr type local reject with icmp type admin-prohibited
        meta nfproto ipv6 meta skuid $ISO_UID fib daddr type local reject with icmpv6 type admin-prohibited
        meta skuid $ISO_UID ip daddr { 0.0.0.0/8, 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 } reject with icmp type admin-prohibited
        meta skuid $ISO_UID ip6 daddr { ::1/128, ::ffff:0:0/96, fc00::/7, fe80::/10, ff00::/8 } reject with icmpv6 type admin-prohibited
    }
}
NFT
nft -c -f "$stage/guard.nft" || die "Invalid nftables guard"
cat > "$stage/guard.service" <<'UNIT'
[Unit]
Description=Restrict outbound traffic from the SSH tunnel account
# Avoid the default service -> basic.target -> sockets.target ordering cycle.
DefaultDependencies=no
After=local-fs.target nftables.service
After=network-pre.target
# Reapply the guard after nftables replaces the ruleset on restart or reload.
PartOf=nftables.service
ReloadPropagatedFrom=nftables.service
Before=ssh.service sshd.service ssh.socket
Before=shutdown.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/usr/sbin/nft -c -f /etc/nftables-iso-tunnel-guard.nft
ExecStart=/usr/sbin/nft -f /etc/nftables-iso-tunnel-guard.nft
ExecReload=/usr/sbin/nft -c -f /etc/nftables-iso-tunnel-guard.nft
ExecReload=/usr/sbin/nft -f /etc/nftables-iso-tunnel-guard.nft

[Install]
WantedBy=multi-user.target
WantedBy=nftables.service
UNIT

# Publish by rename on the same filesystem. Keep the last distinct version.
publish() {
    local src=$1 dst=$2 mode=$3
    [[ ! -L $dst && ( ! -e $dst || -f $dst ) ]] || die "Unsafe destination: $dst"
    if [[ -f $dst ]]; then
        if cmp -s "$src" "$dst"; then
            chown root:root "$dst"
            chmod "$mode" "$dst"
            return
        fi
        cp -p -- "$dst" "$stage/backup"
        mv -fT -- "$stage/backup" "$dst.bak"
    fi
    install -o root -g root -m "$mode" -- "$src" "$stage/new"
    mv -fT -- "$stage/new" "$dst"
}

publish "$stage/guard.nft" "$guard" 0600
publish "$stage/guard.service" "$unit" 0644
systemctl daemon-reload
systemctl enable iso-tunnel-guard.service
[[ $(systemctl is-enabled iso-tunnel-guard.service) == enabled ]] || die "Guard is not enabled"
systemctl reload-or-restart iso-tunnel-guard.service
systemctl is-active --quiet iso-tunnel-guard.service
nft -n list table inet iso_tunnel_guard > "$stage/live.nft"
grep -Eq "skuid[[:space:]]+$ISO_UID[[:space:]].*reject" "$stage/live.nft" || die "Guard UID not active"

reload_ssh() {
    local service
    for service in ssh.service sshd.service; do
        if systemctl is-active --quiet "$service"; then
            systemctl reload "$service"
            return $?
        fi
    done
    # An idle Ubuntu socket starts a fresh sshd with the new configuration.
    systemctl is-active --quiet ssh.socket
}

if [[ -f $ssh_conf ]]; then cp -p -- "$ssh_conf" "$stage/old-ssh"; fi
publish "$candidate" "$ssh_conf" 0644
if ! check_sshd || ! reload_ssh; then
    if [[ -f $stage/old-ssh ]]; then
        mv -fT -- "$stage/old-ssh" "$ssh_conf"
    else
        rm -f -- "$ssh_conf"
    fi
    if sshd -t; then reload_ssh || true; fi
    die "SSH validation or reload failed. Restored the previous configuration"
fi

if [[ -n $TUNNEL_PUBKEY ]]; then
    runuser -u "$TUNNEL_USER" -- /bin/bash -c "$(declare -f merge_keys); merge_keys \"\$1\"" \
        bash "$tunnel_home" < "$stage/tunnel.pub"
fi
if [[ -n $ADMIN_USER ]]; then
    if ! id -u "$ADMIN_USER" >/dev/null 2>&1; then
        useradd -m -s /bin/bash "$ADMIN_USER"
    fi
    if [[ -n $ADMIN_PUBKEY ]]; then
        admin_home=$(getent passwd "$ADMIN_USER" | cut -d: -f6)
        runuser -u "$ADMIN_USER" -- /bin/bash -c "$(declare -f merge_keys); merge_keys \"\$1\"" \
            bash "$admin_home" < "$stage/admin.pub"
    fi
fi

if [[ $SWAP_SIZE_GB != 0 ]]; then
    [[ ! -L /swapfile ]] || die "Refusing a symlink at /swapfile"
    if [[ ! -e /swapfile ]] && ! awk 'NR>1 {a=1} END{exit !a}' /proc/swaps; then
        swap_tmp=$(mktemp /.iso-swap.XXXXXXXX)
        chmod 600 "$swap_tmp"
        fallocate -l "${SWAP_SIZE_GB}G" "$swap_tmp"
        mkswap "$swap_tmp"
        mv -T -- "$swap_tmp" /swapfile
        swap_tmp=
    fi
    if [[ -e /swapfile ]]; then
        if ! awk '$1=="/swapfile" {a=1} END{exit !a}' /proc/swaps; then
            [[ -f /swapfile && $(blkid -p -s TYPE -o value /swapfile) == swap ]] ||
                die "Existing /swapfile is not swap. Left intact"
            chmod 600 /swapfile
            swapon /swapfile
        fi
        if ! awk '$1=="/swapfile" && $3=="swap" {a=1} END{exit !a}' /etc/fstab; then
            printf '\n/swapfile none swap sw 0 0\n' >> /etc/fstab
        fi
    fi
fi

printf 'vm.swappiness=10\n' > "$stage/sysctl"
bbr_module_conf=/etc/modules-load.d/99-iso-tunnel-bbr.conf
if ((ENABLE_BBR)); then
    if ! grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control; then modprobe tcp_bbr; fi
    printf 'tcp_bbr\n' > "$stage/bbr-mod"
    publish "$stage/bbr-mod" "$bbr_module_conf" 0644
    printf 'net.core.default_qdisc=fq\nnet.ipv4.tcp_congestion_control=bbr\n' >> "$stage/sysctl"
else
    rm -f -- "$bbr_module_conf"
fi
publish "$stage/sysctl" "$tuning" 0644
sysctl -q -p "$tuning"
sync

printf '\nTUNNEL_USER=%s\nTUNNEL_UID=%s\nSSHD_TEST=OK\nNFT_ACTIVE=yes\n' "$TUNNEL_USER" "$ISO_UID"
printf 'BBR=%s (qdisc=%s)\n' "$(sysctl -n net.ipv4.tcp_congestion_control)" "$(sysctl -n net.core.default_qdisc)"
awk '/^SwapTotal:/ {s=$2} /^MemTotal:/ {m=$2} /^MemAvailable:/ {a=$2}
     END {printf "SWAP_MB=%d\nMEM_USED_MB=%d\n", s/1024, (m-a)/1024}' /proc/meminfo
