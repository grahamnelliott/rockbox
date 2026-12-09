"""Handles on the virtual iPod itself: start it, press its buttons, look at its screen."""
import glob
import os
import subprocess
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
BUILD = os.environ.get("VIPOD_BUILD", os.path.join(ROOT, "build-virtual-ipod"))
SIMDISK = os.path.join(BUILD, "simdisk")
LOG = os.path.join(BUILD, "sim.log")
ENV = dict(os.environ, DISPLAY=os.environ.get("VIPOD_DISPLAY", ":99"), VIPOD_BUILD=BUILD)
KEYS = {"select": "Return", "menu": "Escape", "play": "space", "up": "Up",
        "down": "Down", "next": "Right", "prev": "Left"}


def write_tone(path, rate, left_hz, right_hz, seconds=30):
    """A stereo test tone at half scale, a different pitch in each ear."""
    import numpy as np
    t = np.arange(rate * seconds) / rate
    pcm = np.column_stack([0.5 * np.sin(2 * np.pi * left_hz * t) * 32767,
                           0.5 * np.sin(2 * np.pi * right_hz * t) * 32767]).astype("<i2")
    w = wave.open(path, "wb")
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(rate)
    w.writeframes(pcm.tobytes())
    w.close()


def fixture():
    """Put the iPod's Music folder in its known state: two tones, nothing else."""
    music = os.path.join(SIMDISK, "Music")
    os.makedirs(music, exist_ok=True)
    want = {"01 tone 44k.wav": (44100, 1000, 440), "02 tone 48k.wav": (48000, 600, 880)}
    for f in glob.glob(os.path.join(music, "*")):
        if os.path.basename(f) not in want:
            os.remove(f)
    for name, (rate, left, right) in want.items():
        if not os.path.exists(os.path.join(music, name)):
            write_tone(os.path.join(music, name), rate, left, right)


def restart(debugger=False):
    """Boot the virtual iPod from cold and wait for its USB port."""
    subprocess.run([os.path.join(HERE, "vipod.sh"), "start"] + (["gdb"] if debugger else []),
                   env=ENV, check=True)


def log_text():
    with open(LOG, errors="replace") as f:
        return f.read()


def wait_log(text, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if text in log_text():
            return True
        time.sleep(0.2)
    return False


def _window():
    out = subprocess.run(["xdotool", "search", "--class", "rockbox"], env=ENV,
                         capture_output=True, text=True).stdout.split()
    if not out:
        raise RuntimeError("the virtual iPod's window was not found")
    return out[0]


def press(button, hold=0.12, pause=0.6):
    """Press one of the iPod's buttons: select, menu, play, up, down, next, prev."""
    win = _window()
    subprocess.run(["xdotool", "windowfocus", win], env=ENV, check=False)
    subprocess.run(["xdotool", "keydown", KEYS[button]], env=ENV, check=True)
    time.sleep(hold)
    subprocess.run(["xdotool", "keyup", KEYS[button]], env=ENV, check=True)
    time.sleep(pause)


def screenshot(path):
    subprocess.run(["import", "-window", "root", path], env=ENV, check=True)
    return path
