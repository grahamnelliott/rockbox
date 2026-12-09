#!/bin/bash
# Called by the virtual iPod when a USB host takes or returns its disk.
#   disk-hook.sh begin <image> <simdisk dir>   pack the directory into a FAT32 image
#   disk-hook.sh end   <image> <simdisk dir>   unpack the image over the directory
set -e
what=$1 image=$2 dir=$3
export MTOOLS_SKIP_CHECK=1
case "$what" in
begin)
    rm -f "$image"
    truncate -s "${RB_USB_DISK_MB:-256}M" "$image"
    mkfs.vfat -F 32 -n IPOD "$image" >/dev/null
    shopt -s dotglob nullglob
    for f in "$dir"/*; do
        mcopy -s -m -Q -i "$image" "$f" ::
    done
    ;;
end)
    tmp=$(mktemp -d "${dir%/}.usb.XXXXXX")
    mcopy -s -m -n -Q -i "$image" ::/ "$tmp/root" 2>/dev/null || mcopy -s -m -n -Q -i "$image" '::*' "$tmp/root/"
    rsync -a --delete --modify-window=2 "$tmp/root/" "$dir/"
    rm -rf "$tmp"
    touch "$dir"
    ;;
esac
