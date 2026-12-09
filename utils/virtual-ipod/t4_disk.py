"""Step 4: disk mode. Copy a new song on over USB, let go, and play it."""
import os
import subprocess
import sys
import time
import wave
import numpy as np

import vipod
from usbip_client import UsbipDevice, parse_config
from usb_msc import MassStorage
from ipod_accessory import Accessory, UsbipHidTransport
from usb_audio import AudioCapture

SIMDISK = vipod.SIMDISK
MT = dict(os.environ, MTOOLS_SKIP_CHECK="1")
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS  " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))


new_song = "/tmp/03 new song.wav"
rate = 44100
vipod.write_tone(new_song, rate, 1500, 250, seconds=20)
target = os.path.join(SIMDISK, "Music", os.path.basename(new_song))
vipod.fixture()

vipod.restart()
dev = UsbipDevice()
cfg1 = parse_config(dev.config_descriptor(0))
cfg2 = parse_config(dev.config_descriptor(1))
msc_if = next(i for i in cfg1["interfaces"] if i["class"] == 8)
ep_in = next(e["address"] for e in msc_if["endpoints"] if e["address"] & 0x80)
ep_out = next(e["address"] for e in msc_if["endpoints"] if not e["address"] & 0x80)

# ---- disk mode ----
t0 = time.monotonic()
dev.set_configuration(1)
disk = MassStorage(dev, msc_if["number"], ep_in, ep_out)
print("disk identifies as", disk.inquiry())
ready = False
for _ in range(100):
    if disk.test_unit_ready():
        ready = True
        break
    time.sleep(0.1)
check("iPod hands its disk to the host", ready and vipod.wait_log("host has the disk", 2),
      f"{time.monotonic() - t0:.1f} s after selecting disk mode")
vipod.screenshot("/tmp/vipod-disk-mode.png")
blocks, bsize = disk.read_capacity()
t0 = time.monotonic()
disk.read_image("/tmp/ipod-before.img")
secs = time.monotonic() - t0
mb = blocks * bsize / 1e6
check("host reads the whole disk", os.path.getsize("/tmp/ipod-before.img") == blocks * bsize,
      f"{mb:.0f} MB in {secs:.1f} s, {mb / secs:.0f} MB/s")
listing = subprocess.run(["mdir", "-i", "/tmp/ipod-before.img", "-b", "::Music"],
                         env=MT, capture_output=True, text=True).stdout
check("disk is a FAT volume with the music on it", "01 tone 44k.wav" in listing,
      listing.strip().replace("\n", ", "))

# what a mounted disk and a file copy do, without a kernel: change the
# image with mtools and write the changed blocks back
subprocess.run(["cp", "/tmp/ipod-before.img", "/tmp/ipod-after.img"], check=True)
subprocess.run(["mcopy", "-i", "/tmp/ipod-after.img", new_song, "::Music/"], env=MT, check=True)
t0 = time.monotonic()
written = disk.write_changes("/tmp/ipod-before.img", "/tmp/ipod-after.img")
disk.sync_cache()
check("host writes the new song", written > 0,
      f"{written * bsize / 1e6:.1f} MB in {time.monotonic() - t0:.1f} s")
check("song is not in Rockbox's files yet", not os.path.exists(target))

# does a host-side eject give the disk back?
disk.allow_removal(True)
disk.eject()
gave_back = vipod.wait_log("disk returned to Rockbox", 3)
print("NOTE  eject alone", "returns" if gave_back else "does not return",
      "the disk to Rockbox")

# ---- switch to accessory mode ----
t0 = time.monotonic()
dev.set_configuration(2)
returned = vipod.wait_log("disk returned to Rockbox", 10)
check("switching to accessory mode returns the disk", returned,
      f"{time.monotonic() - t0:.1f} s")
check("new song is in Rockbox's files",
      os.path.exists(target) and os.path.getsize(target) == os.path.getsize(new_song))

hid = next(i for i in cfg2["interfaces"] if i["class"] == 3)
stream = next(i for i in cfg2["interfaces"] if i["class"] == 1 and i["endpoints"])
acc = Accessory(UsbipHidTransport(dev, hid["number"], hid["endpoints"][0]["address"]))
cap = AudioCapture(dev, stream["number"], stream["endpoints"][0]["address"])
acc.on_sample_rate = cap.set_rate
acc.connect()
check("accessory handshake after disk mode", True)
cap.start()
time.sleep(1.0)
vipod.screenshot("/tmp/vipod-after-disk.png")

# press play on the iPod: Files > Music > third track
vipod.press("select")
vipod.press("select")
vipod.press("down")
vipod.press("down")
vipod.screenshot("/tmp/vipod-new-song.png")
vipod.press("select")
end = time.monotonic() + 2.0
while time.monotonic() < end:
    acc.poll(0.1)
m = cap.mark()
end = time.monotonic() + 2.5
while time.monotonic() < end:
    acc.poll(0.1)
raw = b"".join(d for _, d in cap.since(m))
got = np.frombuffer(raw[:len(raw) // 4 * 4], dtype="<i2").reshape(-1, 2)[-rate:]
peaks = []
for ch in (0, 1):
    x = got[:, ch].astype(float)
    peaks.append(float(np.argmax(np.abs(np.fft.rfft(x * np.hanning(len(x))))) * rate / len(x)))
check("the new song plays over USB", abs(peaks[0] - 1500) < 3 and abs(peaks[1] - 250) < 3,
      f"left {peaks[0]} Hz, right {peaks[1]} Hz")
cap.stop()
dev.close()
print("PASS" if all(results) else "FAIL")
sys.exit(0 if all(results) else 1)
