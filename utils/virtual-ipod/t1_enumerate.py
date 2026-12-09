"""Step 1: the virtual iPod enumerates like the real one should."""
import struct
import sys
import vipod
from usbip_client import UsbipDevice, list_devices, parse_config

CLASS = {1: "audio", 3: "HID", 8: "mass storage", 255: "vendor"}
XFER = {0: "control", 1: "isochronous", 2: "bulk", 3: "interrupt"}

vipod.restart()
print("exported:", list_devices())
dev = UsbipDevice()
dd = dev.get_descriptor(1, 0, 18)
(blen, btype, bcd, cls, sub, proto, mps0, vid, pid, bcddev, imf, ipr, isn, ncfg) = \
    struct.unpack("<BBHBBBBHHHBBBB", dd)
print(f"device {vid:04x}:{pid:04x} usb {bcd:x} ep0 {mps0} configs {ncfg}")
print("  manufacturer:", dev.get_string(imf), "| product:", dev.get_string(ipr),
      "| serial:", dev.get_string(isn))
ok = vid == 0x05ac and ncfg == 2
for i in range(ncfg):
    cfg = parse_config(dev.config_descriptor(i))
    print(f"configuration {cfg['value']}: {len(cfg['raw'])} bytes")
    for itf in cfg["interfaces"]:
        eps = ", ".join(f"{e['address']:02x} {XFER[e['attributes'] & 3]} {e['mps']}"
                        for e in itf["endpoints"])
        print(f"  interface {itf['number']} alt {itf['alt']}: "
              f"{CLASS.get(itf['class'], itf['class'])} "
              f"{itf['subclass']}/{itf['protocol']}  [{eps}]")
print("current configuration:", dev.get_configuration())
dev.close()
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
