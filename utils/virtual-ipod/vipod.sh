#!/bin/bash
# The virtual iPod: Rockbox's iPod classic simulator with its real USB stack,
# reachable as a USB device over USB/IP on 127.0.0.1:3240.
#
#   vipod.sh deps          install build and test tools (Debian/Ubuntu, needs root)
#   vipod.sh build         configure and build into $VIPOD_BUILD
#   vipod.sh start [gdb]   boot it headless (under gdb to get a backtrace on a crash)
#   vipod.sh stop
#   vipod.sh test [name]   run all tests, or one (t1_enumerate ... t5_dock)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
BUILD=${VIPOD_BUILD:-$ROOT/build-virtual-ipod}
export DISPLAY=${VIPOD_DISPLAY:-:99}

# Rockbox shuts down cleanly on SIGTERM, which takes a few seconds. Wait for
# it, so the next start finds the USB port and the disk folder free.
stop_sim() {
    pkill -x rockboxui 2>/dev/null || return 0
    for i in $(seq 1 100); do
        pgrep -x rockboxui >/dev/null || return 0
        sleep 0.1
    done
    pkill -9 -x rockboxui 2>/dev/null || true
    sleep 0.3
}

case "$1" in
deps)
    apt-get update
    apt-get install -y build-essential libsdl2-dev libfreetype-dev zip xvfb xdotool \
        imagemagick gdb dosfstools mtools rsync python3-numpy
    ;;
build)
    mkdir -p "$BUILD"
    cd "$BUILD"
    if [ ! -f Makefile ]; then
        "$ROOT/tools/configure" --target=ipod6g --type=S > configure.log
        sed -i 's/^export EXTRA_DEFINES= -DSIMULATOR/& -DSIM_VIRTUAL_USB/' Makefile
    fi
    grep -q SIM_VIRTUAL_USB Makefile || { echo "Makefile lacks -DSIM_VIRTUAL_USB"; exit 1; }
    make -j"$(nproc)" > make.log 2>&1 || { tail -30 make.log; exit 1; }
    make install >> make.log 2>&1
    echo "built $BUILD/rockboxui"
    ;;
start)
    pgrep -x Xvfb >/dev/null || (nohup Xvfb "$DISPLAY" -screen 0 800x600x24 >/dev/null 2>&1 &)
    sleep 0.5
    stop_sim
    cd "$BUILD"
    export SDL_AUDIODRIVER=dummy
    export RB_USBIP_DEBUG=${RB_USBIP_DEBUG-1}
    export RB_USB_DISK_HOOK=${RB_USB_DISK_HOOK-$HERE/disk-hook.sh}
    export RB_USB_DISK_IMAGE=${RB_USB_DISK_IMAGE-$BUILD/usbdisk.img}
    if [ "$2" = gdb ]; then
        nohup gdb -q -batch -ex "handle SIGUSR1 SIGUSR2 SIGPIPE nostop noprint pass" \
            -ex run -ex "bt 25" ./rockboxui > "$BUILD/sim.log" 2>&1 &
    else
        nohup ./rockboxui > "$BUILD/sim.log" 2>&1 &
    fi
    for i in $(seq 1 80); do
        grep -q "virtual USB port" "$BUILD/sim.log" 2>/dev/null && break
        sleep 0.25
    done
    grep -q "virtual USB port" "$BUILD/sim.log" || {
        echo "the virtual iPod did not start; the end of its log:"
        tail -20 "$BUILD/sim.log"
        exit 1
    }
    sleep 4   # let Rockbox reach its main menu
    ;;
stop)
    stop_sim
    ;;
test)
    cd "$HERE"
    fail=0
    for t in ${2:-t1_enumerate t2_handshake t3_audio t4_disk t5_dock}; do
        echo "== $t"
        VIPOD_BUILD="$BUILD" python3 "$t.py" || fail=1
    done
    [ $fail = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
    exit $fail
    ;;
*)
    sed -n '2,10p' "$0"
    ;;
esac
