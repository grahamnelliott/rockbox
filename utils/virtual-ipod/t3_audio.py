"""Step 3: press play on the iPod and capture what it plays over USB."""
import struct
import sys
import time
import wave
import numpy as np

import vipod
from usbip_client import UsbipDevice, parse_config
from ipod_accessory import Accessory, UsbipHidTransport
from usb_audio import AudioCapture

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS  " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))


def analyse(packets, rate):
    raw = b"".join(d for _, d in packets)
    pcm = np.frombuffer(raw[:len(raw) // 4 * 4], dtype="<i2").reshape(-1, 2)
    span = packets[-1][0] - packets[0][0] if len(packets) > 1 else 0
    out = {"frames": len(pcm), "seconds": span,
           "sizes": sorted(set(len(d) for _, d in packets))}
    if len(pcm) < rate // 2:
        return out, pcm
    win = pcm[-rate:] if len(pcm) >= rate else pcm
    for ch, name in ((0, "left"), (1, "right")):
        x = win[:, ch].astype(float)
        spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
        out[name + "_hz"] = float(np.argmax(spec) * rate / len(x))
        out[name + "_peak"] = int(np.abs(x).max())
    return out, pcm


def save(path, pcm, rate):
    w = wave.open(path, "wb")
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(rate)
    w.writeframes(pcm.astype("<i2").tobytes())
    w.close()


vipod.fixture()
vipod.restart()
dev = UsbipDevice()
cfg = parse_config(dev.config_descriptor(1))
hid = next(i for i in cfg["interfaces"] if i["class"] == 3)
stream = next(i for i in cfg["interfaces"] if i["class"] == 1 and i["endpoints"])
dev.set_configuration(2)
acc = Accessory(UsbipHidTransport(dev, hid["number"], hid["endpoints"][0]["address"]))
cap = AudioCapture(dev, stream["number"], stream["endpoints"][0]["address"])
rates = []


def on_rate(rate):
    rates.append(rate)
    cap.set_rate(rate)


acc.on_sample_rate = on_rate
acc.connect()
check("accessory handshake", True)
cap.start()


def run(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        acc.poll(0.1)


# nothing is playing yet: the stream must run and be silent
m = cap.mark()
run(1.0)
info, pcm = analyse(cap.since(m), 44100)
check("stream runs while nothing plays", info["frames"] > 30000 and not pcm.any(),
      f"{info['frames']} frames of silence in {info['seconds']:.2f} s")

# press play on the iPod: Files > Music > first track
vipod.press("select")
vipod.press("select")
vipod.press("select")
run(1.5)
check("iPod announced the track's sample rate", rates[-1:] == [44100], f"rates {rates}")
m = cap.mark()
run(3.0)
info, pcm = analyse(cap.since(m), 44100)
save("/tmp/capture-44k.wav", pcm, 44100)
rate_seen = info["frames"] / info["seconds"] if info["seconds"] else 0
check("44.1 kHz track arrives at the right pace", abs(rate_seen - 44100) < 900,
      f"{rate_seen:.0f} frames/s, packet sizes {info['sizes']}")
check("44.1 kHz track is the right audio",
      abs(info.get("left_hz", 0) - 1000) < 3 and abs(info.get("right_hz", 0) - 440) < 3,
      f"left {info.get('left_hz')} Hz, right {info.get('right_hz')} Hz, "
      f"peak {info.get('left_peak')}")

# next track is 48 kHz: the iPod must announce the change
vipod.press("next")
run(2.0)
check("iPod announced the new sample rate", rates[-1:] == [48000], f"rates {rates}")
m = cap.mark()
run(3.0)
info, pcm = analyse(cap.since(m), 48000)
save("/tmp/capture-48k.wav", pcm, 48000)
rate_seen = info["frames"] / info["seconds"] if info["seconds"] else 0
check("48 kHz track arrives at the right pace", abs(rate_seen - 48000) < 900,
      f"{rate_seen:.0f} frames/s, packet sizes {info['sizes']}")
check("48 kHz track is the right audio",
      abs(info.get("left_hz", 0) - 600) < 3 and abs(info.get("right_hz", 0) - 880) < 3,
      f"left {info.get('left_hz')} Hz, right {info.get('right_hz')} Hz")

# pause on the iPod: silence again
vipod.press("play")
run(1.0)
m = cap.mark()
run(1.0)
info, pcm = analyse(cap.since(m), 48000)
check("pause gives silence", info["frames"] > 30000 and not pcm.any(),
      f"{info['frames']} frames")

vipod.screenshot("/tmp/vipod-after-audio.png")
check("no stream errors", cap.error is None, str(cap.error))
cap.stop()
dev.close()
print("PASS" if all(results) else "FAIL")
sys.exit(0 if all(results) else 1)
