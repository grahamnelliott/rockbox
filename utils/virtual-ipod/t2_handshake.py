"""Step 2: the dock's accessory program gets through the iPod's handshake."""
import sys
import vipod
from usbip_client import UsbipDevice, parse_config
from ipod_accessory import Accessory, UsbipHidTransport

vipod.restart()
dev = UsbipDevice()
cfg = parse_config(dev.config_descriptor(1))
assert cfg["value"] == 2, cfg["value"]
hid = next(i for i in cfg["interfaces"] if i["class"] == 3)
dev.set_configuration(2)
print("configuration now", dev.get_configuration())
acc = Accessory(UsbipHidTransport(dev, hid["number"], hid["endpoints"][0]["address"]),
                log=print)
acc.connect()
print("identified, authenticated, sample rates sent")
dev.close()
print("PASS")
