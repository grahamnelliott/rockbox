"""Step 5: the whole dock program against the virtual iPod and a stand-in Sonos."""
import glob
import os
import socket
import sys
import threading
import time
import urllib.request
import wave
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "dock"))
import vipod
from dockd import Dock, Settings
from ipod_usbip import UsbipIpod

SIMDISK = vipod.SIMDISK
INBOX = "/tmp/dock-inbox"
RATE = 44100
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS  " if ok else "FAIL  ") + name + (f"  ({detail})" if detail else ""))


class StandInSpeaker:
    """Does what a Sonos does with a stream URL: fetch it and 'play' the audio."""

    def __init__(self):
        self.calls = []
        self.chunks = []
        self.lock = threading.Lock()
        self.resp = None
        self.header = None

    def play(self, uri):
        self.calls.append((time.monotonic(), "play", uri))
        self.stop_stream()
        resp = urllib.request.urlopen(uri, timeout=10)
        self.resp = resp
        threading.Thread(target=self._pull, args=(resp,), daemon=True).start()

    def _pull(self, resp):
        try:
            self.header = resp.read(44)
            while True:
                data = resp.read(4096)
                if not data:
                    break
                with self.lock:
                    self.chunks.append((time.monotonic(), data))
        except Exception:
            pass

    def stop_stream(self):
        if self.resp is not None:
            try:
                self.resp.close()
            except Exception:
                pass
            self.resp = None

    def stop(self):
        self.calls.append((time.monotonic(), "stop", None))
        self.stop_stream()

    def mark(self):
        with self.lock:
            return len(self.chunks)

    def heard(self, mark=0):
        with self.lock:
            chunks = list(self.chunks[mark:])
        raw = b"".join(d for _, d in chunks)
        return chunks, np.frombuffer(raw[:len(raw) // 4 * 4], dtype="<i2").reshape(-1, 2)


def tones(pcm):
    out = []
    win = pcm[-RATE:]
    for ch in (0, 1):
        x = win[:, ch].astype(float)
        out.append(float(np.argmax(np.abs(np.fft.rfft(x * np.hanning(len(x))))) * RATE / len(x)))
    return out


def wait_event(dock, name, seconds, after=0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for i, (t, n, kw) in enumerate(dock.events[after:], after):
            if n == name:
                return i, t, kw
        time.sleep(0.05)
    return None


# fixture: two songs on the iPod, one new song waiting in the dock's inbox
vipod.fixture()
os.makedirs(INBOX, exist_ok=True)
for f in glob.glob(os.path.join(INBOX, "*")):
    os.remove(f)
vipod.write_tone(os.path.join(INBOX, "03 synced song.wav"), RATE, 2000, 300)

vipod.restart()
speaker = StandInSpeaker()
ipod = UsbipIpod(INBOX)
dock = Dock(ipod, speaker, Settings(stop_after=4.0, sync_after_idle=3.0, stream_port=8090),
            log=lambda m: print(f"      [{time.monotonic() % 1000:7.2f}] " + m))
threading.Thread(target=dock.run, daemon=True).start()

# docking, then the sync once the iPod has been idle
e = wait_event(dock, "accessory mode", 15)
check("dock sets up accessory mode when the iPod arrives", e is not None)
e = wait_event(dock, "sync done", 40)
check("dock copies the waiting song while the iPod is idle",
      e is not None and e[2].get("copied") == ["03 synced song.wav"], str(e and e[2]))
e2 = wait_event(dock, "accessory mode", 15, after=e[0] if e else 0)
check("dock returns to accessory mode after the sync", e2 is not None)
check("song is on the iPod",
      os.path.exists(os.path.join(SIMDISK, "Music", "03 synced song.wav")))
check("speaker was left alone so far", not speaker.calls)
time.sleep(1.0)

# press play on the iPod: Files > Music > third song
vipod.press("select")
vipod.press("select")
vipod.press("down")
vipod.press("down")
t_press = time.monotonic()
vipod.press("select", pause=0)
e = wait_event(dock, "speaker play", 10)
check("pressing play on the iPod starts the speaker", e is not None and len(speaker.calls) == 1,
      f"{e[1] - t_press:.2f} s after the button" if e else "")
time.sleep(3.0)
chunks, heard = speaker.heard()
first = next((ts for ts, d in chunks if d.count(0) != len(d)), None)
check("speaker receives the synced song",
      len(heard) > RATE and [round(x) for x in tones(heard)] == [2000, 300],
      f"tones {tones(heard) if len(heard) > RATE else None}, "
      f"first sound {first - t_press:.2f} s after the button" if first else "no sound")
rate_seen = len(heard) / (chunks[-1][0] - chunks[0][0])
check("stream keeps real-time pace", abs(rate_seen - RATE) < 1500, f"{rate_seen:.0f} frames/s")

# pause on the iPod: silence, and after a while the speaker is released
n_events = len(dock.events)
vipod.press("play")
t_pause = time.monotonic()
e = wait_event(dock, "speaker stop", 10, after=n_events)
check("pause releases the speaker after the quiet period",
      e is not None and e[2].get("why") == "quiet",
      f"{e[1] - t_pause:.1f} s after pause" if e else "")

# play again
n_events = len(dock.events)
m = speaker.mark()
vipod.press("play")
e = wait_event(dock, "speaker play", 10, after=n_events)
time.sleep(2.5)
chunks, heard = speaker.heard(m)
check("play again restarts the speaker", e is not None and len(heard) > RATE and
      [round(x) for x in tones(heard)] == [2000, 300])

# lift the iPod off the dock, then put it back
n_events = len(dock.events)
ipod.dev.sock.shutdown(socket.SHUT_RDWR)
e = wait_event(dock, "speaker stop", 10, after=n_events)
check("lifting the iPod off stops the speaker", e is not None and e[2].get("why") == "undocked",
      str(e and e[2]))
e = wait_event(dock, "accessory mode", 20, after=n_events)
check("putting it back sets up accessory mode again", e is not None)
time.sleep(1.0)
vipod.screenshot("/tmp/vipod-redocked.png")
n_events = len(dock.events)
m = speaker.mark()
vipod.press("play")
e = wait_event(dock, "speaker play", 10, after=n_events)
time.sleep(2.5)
chunks, heard = speaker.heard(m)
check("play after re-docking reaches the speaker", e is not None and len(heard) > RATE and
      [round(x) for x in tones(heard)] == [2000, 300],
      f"tones {tones(heard) if len(heard) > RATE else None}")

dock.stop()
print("PASS" if all(results) else "FAIL")
sys.exit(0 if all(results) else 1)
