# Virtual iPod

Rockbox's iPod classic simulator, built so that its **real USB code** runs and
a USB host can talk to it. It is for testing things that plug into the iPod,
and Rockbox's own USB behaviour, without the iPod on the desk.

It was made to develop the wall dock: a small computer that charges the iPod,
copies new songs onto it, and sends what it plays to a Sonos speaker.

## What runs

The stock simulator has no USB at all. Built with `-DSIM_VIRTUAL_USB` it
compiles the same files the iPod runs:

- `firmware/usb.c` (the USB thread: plug detection, taking and returning the disk)
- `firmware/usbstack/usb_core.c` (enumeration, the control endpoint)
- the class drivers: mass storage, HID, USB audio, and the iPod accessory
  mode (`usb_iap.c` and `iap/`)

Underneath them, in place of the iPod's USB chip, sits a virtual controller
(`firmware/target/hosted/sdl/usb-drv-usbip.c`) that serves the device over
[USB/IP](https://docs.kernel.org/usb/usbip_protocol.html) on TCP port 3240.
Anything that speaks USB/IP can be the host: the Python client here, or a
Linux machine with `usbip attach -r <address> -b 1-1`.

The simulator keeps its files in a folder, not on a disk, so for disk mode
`usb-sim.c` asks `disk-hook.sh` to pack that folder into a FAT32 image when the
host takes the disk, and to unpack it when the host lets go.

## Use

On Debian or Ubuntu:

```sh
utils/virtual-ipod/vipod.sh deps     # once, as root
utils/virtual-ipod/vipod.sh build    # about 2 minutes, into build-virtual-ipod/
utils/virtual-ipod/vipod.sh test     # all tests, about 2 minutes
utils/virtual-ipod/vipod.sh start    # leave it running to poke at
```

It runs headless on a virtual screen. `vipod.py` presses the iPod's buttons
and takes screenshots, which is how the tests "press play on the iPod".

Settings, as environment variables: `VIPOD_BUILD` (build folder),
`RB_USBIP_PORT`, `RB_USBIP_BIND` (default 127.0.0.1; use 0.0.0.0 to let another
machine attach), `RB_USBIP_DEBUG` (log every transfer), `RB_USB_DISK_MB` (size
of the disk shown to the host, default 256).

## Files

| File | What it is |
| --- | --- |
| `usbip_client.py` | A USB host in Python: control, bulk, interrupt and isochronous transfers over USB/IP. |
| `ipod_accessory.py` | The dock's side of the iPod Accessory Protocol: identify, authenticate, sample rates. Transport is separate, so the same code can use Linux hidraw on the real dock. |
| `usb_audio.py` | Reads the iPod's USB audio stream. |
| `usb_msc.py` | A small disk driver (SCSI over bulk) for disk mode. |
| `dock/dockd.py` | The dock program: accessory mode, live stream for the speaker, start and stop of the speaker, sync when the iPod is idle. |
| `dock/ipod_usbip.py` | The dock program's link to the virtual iPod. The real dock needs the same operations done through Linux drivers. |
| `t1_enumerate.py` | The device shows up with both configurations. |
| `t2_handshake.py` | The accessory handshake completes. |
| `t3_audio.py` | Press play: the right audio arrives at 44.1 and 48 kHz, pause is silent. |
| `t4_disk.py` | Disk mode: copy a song on, switch back, the song plays. |
| `t5_dock.py` | The dock program end to end with a stand-in speaker. |

## What this does and does not prove

It runs Rockbox's real USB and accessory code, so the conversation between the
dock and Rockbox is tested for real: descriptors, the handshake, sample-rate
changes, the audio packets, the hand-over of the disk.

It does not include the iPod's hardware or the code below the USB stack: the
USB controller driver, timing on a 216 MHz ARM, the storage driver, power and
charging, the connector. A Linux kernel's own drivers (`snd-usb-audio`,
`usbhid`, `usb-storage`) are not exercised by the Python client either; attach
a Linux machine over USB/IP for that. And a real Sonos is replaced by a program
that fetches the stream.

Apple's firmware would reject the accessory program here: it sends a
placeholder certificate, which only works because Rockbox does not check it.
