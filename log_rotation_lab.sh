#!/usr/bin/env bash
# Observe a synthetic log writer on Linux without touching system logs.
if [[ ${BASH_SOURCE[0]} != "$0" ]]; then
    echo "Run this lab in its own Bash process." >&2
    return 2
fi
set -Eeu
trap 'exit 2' ERR

if [[ $# != 1 || ( $1 != stale && $1 != reopen ) ]]; then
    echo "Usage: bash log_rotation_lab.sh {stale|reopen}" >&2
    exit 2
fi

umask 077
work=$(mktemp -d)
current="$work/app.log"
archive="$work/app.log.1"
cleanup() {
    exec 3>&-
    rm -f -- "$current" "$archive"
    rmdir -- "$work"
}
trap cleanup EXIT
trap 'exit 2' HUP INT TERM

# Descriptor 3 is inherited by stat. Follow the descriptor to inspect the
# writer's file even after the directory entry disappears.
snapshot() {
    local path_bytes writer_bytes links same_file=no
    path_bytes=$(stat -c %s -- "$current")
    writer_bytes=$(stat -Lc %s /proc/self/fd/3)
    links=$(stat -Lc %h /proc/self/fd/3)
    if [[ "$current" -ef /proc/self/fd/3 ]]; then
        same_file=yes
    fi
    printf '%-12s %10s %12s %6s %10s\n' "$1" "$path_bytes" "$writer_bytes" "$links" "$same_file"
}

exec 3>>"$current"
printf '%4095s\n' 'event-1' >&3
printf '%-12s %10s %12s %6s %10s\n' stage path_bytes writer_bytes links same_file
snapshot initial

mv -- "$current" "$archive"
: >"$current"
snapshot rotated
rm -- "$archive"
snapshot unlinked

if [[ $1 == reopen ]]; then
    exec 3>>"$current"
fi
printf 'event-2\n' >&3
snapshot after_write

# Confirm delivery at the path a reader would actually open.
if grep -Fxq 'event-2' -- "$current"; then
    echo 'OK: event-2 reached app.log'
else
    status=$?
    if [[ $status != 1 ]]; then
        exit 2
    fi
    echo 'REVIEW: event-2 is missing from app.log'
    exit 1
fi
