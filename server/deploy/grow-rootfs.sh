#!/bin/bash
# Installed as /usr/local/sbin/pisonex-grow-rootfs — see pisonex-grow-rootfs.service.
set -uo pipefail

ROOT_DEV="$(findmnt -n -o SOURCE /)"                       # /dev/mmcblk0p2
PART_NAME="$(basename "$(readlink -f "$ROOT_DEV")")"       # mmcblk0p2
PART_NUM="$(cat "/sys/class/block/$PART_NAME/partition")" || exit 1
DISK="/dev/$(basename "$(readlink -f "/sys/class/block/$PART_NAME/..")")"

growpart "$DISK" "$PART_NUM"                               # 0 = grown, 1 = already full size
rc=$?
[ "$rc" -le 1 ] || { echo "growpart failed ($rc) — will retry on the next boot" >&2; exit 1; }

resize2fs "/dev/$PART_NAME" || { echo "resize2fs failed — will retry on the next boot" >&2; exit 1; }
systemctl disable pisonex-grow-rootfs.service
