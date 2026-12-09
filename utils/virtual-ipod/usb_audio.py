"""Reads the iPod's USB audio stream through the USB/IP test client."""
import threading
import time


class AudioCapture:
    """Keeps isochronous transfers in flight, as a host's audio driver does."""

    def __init__(self, dev, interface, ep, packets_per_urb=8, depth=3, on_audio=None,
                 keep=True):
        self.dev = dev
        self.interface = interface
        self.ep = ep
        self.ppu = packets_per_urb
        self.depth = depth
        self.on_audio = on_audio
        self.keep = keep and on_audio is None
        self.lock = threading.Lock()
        self.packets = []      # (arrival time, bytes)
        self.running = False
        self.thread = None
        self.error = None

    def set_rate(self, rate):
        # USB Audio Class 1: SET_CUR, sampling frequency control, on the endpoint
        self.dev.control(0x22, 0x01, 0x0100, self.ep, rate.to_bytes(3, "little"))

    def get_rate(self):
        return int.from_bytes(self.dev.control(0xA2, 0x81, 0x0100, self.ep, 3), "little")

    def start(self):
        self.dev.set_interface(self.interface, 1)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(5)
        try:
            self.dev.set_interface(self.interface, 0)
        except Exception:
            pass

    def _loop(self):
        flight = []
        try:
            while self.running:
                while len(flight) < self.depth:
                    flight.append(self.dev.submit(self.ep & 0x7f, True,
                                                  iso_lengths=[192] * self.ppu, interval=8))
                p = flight.pop(0)
                self.dev.wait(p, 5.0, "audio")
                now = time.monotonic()
                if self.on_audio:
                    self.on_audio(b"".join(data for status, data in p.packets))
                if self.keep:
                    with self.lock:
                        for status, data in p.packets:
                            self.packets.append((now, data))
        except Exception as e:  # reported by the test
            self.error = e
        for p in flight:
            try:
                self.dev.unlink(p)
            except Exception:
                pass

    def mark(self):
        with self.lock:
            return len(self.packets)

    def since(self, mark):
        with self.lock:
            return list(self.packets[mark:])
