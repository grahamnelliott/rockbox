"""iPod backend for the dock program that reaches the virtual iPod over USB/IP.

The real dock needs the same five operations done with Linux's own drivers:
sysfs bConfigurationValue for the mode, hidraw for the accessory link, ALSA
for the audio, and a mount for the sync.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from usbip_client import UsbipDevice, parse_config
from ipod_accessory import UsbipHidTransport
from usb_audio import AudioCapture
from usb_msc import MassStorage
import time

MT = dict(os.environ, MTOOLS_SKIP_CHECK="1")
SONG_TYPES = (".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".aiff", ".alac")


class UsbipIpod:
    def __init__(self, inbox, host="127.0.0.1", port=3240, dest="Music", workdir="/tmp"):
        self.inbox = inbox
        self.host, self.port = host, port
        self.dest = dest
        self.workdir = workdir
        self.dev = None
        self.on_ipod = None   # names already in the destination folder, once known

    # ---- docking ----
    def wait(self, timeout):
        try:
            self.dev = UsbipDevice(self.host, self.port)
        except OSError:
            time.sleep(timeout)
            return False
        self.cfg1 = parse_config(self.dev.config_descriptor(0))
        self.cfg2 = parse_config(self.dev.config_descriptor(1))
        self.on_ipod = None
        return True

    def present(self):
        return self.dev is not None and not self.dev.closed

    def close(self):
        if self.dev:
            self.dev.close()
            self.dev = None

    # ---- accessory mode ----
    def accessory_mode(self, on_audio):
        self.dev.set_configuration(2)
        hid = next(i for i in self.cfg2["interfaces"] if i["class"] == 3)
        stream = next(i for i in self.cfg2["interfaces"] if i["class"] == 1 and i["endpoints"])
        transport = UsbipHidTransport(self.dev, hid["number"], hid["endpoints"][0]["address"])
        audio = AudioCapture(self.dev, stream["number"], stream["endpoints"][0]["address"],
                             on_audio=on_audio)
        return transport, audio

    # ---- sync ----
    def staged(self):
        if not os.path.isdir(self.inbox):
            return []
        return sorted(f for f in os.listdir(self.inbox)
                      if f.lower().endswith(SONG_TYPES) and not f.startswith("."))

    def sync_pending(self):
        names = self.staged()
        if self.on_ipod is None:
            return bool(names)
        return any(n not in self.on_ipod for n in names)

    def sync(self):
        """Disk mode, copy what is missing (never deletes), leave disk mode."""
        self.dev.set_configuration(1)
        msc = next(i for i in self.cfg1["interfaces"] if i["class"] == 8)
        ep_in = next(e["address"] for e in msc["endpoints"] if e["address"] & 0x80)
        ep_out = next(e["address"] for e in msc["endpoints"] if not e["address"] & 0x80)
        disk = MassStorage(self.dev, msc["number"], ep_in, ep_out)
        for _ in range(150):
            if disk.test_unit_ready():
                break
            time.sleep(0.1)
        else:
            raise OSError("the iPod did not hand over its disk")
        disk.read_capacity()
        before = os.path.join(self.workdir, "dock-ipod-before.img")
        after = os.path.join(self.workdir, "dock-ipod-after.img")
        disk.read_image(before)
        subprocess.run(["cp", before, after], check=True)
        subprocess.run(["mmd", "-i", after, "-D", "s", f"::{self.dest}"], env=MT,
                       capture_output=True)
        listing = subprocess.run(["mdir", "-i", after, "-b", f"::{self.dest}"], env=MT,
                                 capture_output=True, text=True).stdout
        have = {line.rsplit("/", 1)[-1] for line in listing.splitlines() if line.strip()}
        copied = []
        for name in self.staged():
            if name in have:
                continue
            subprocess.run(["mcopy", "-i", after, os.path.join(self.inbox, name),
                            f"::{self.dest}/"], env=MT, check=True)
            copied.append(name)
        if copied:
            disk.write_changes(before, after)
            disk.sync_cache()
        self.on_ipod = have | set(copied)
        os.remove(before)
        os.remove(after)
        return copied
