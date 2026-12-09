"""The wall dock's program: charge is free, this does sync and Sonos.

While an iPod running Rockbox sits on the dock, this program
  * holds the iPod in accessory mode and does the handshake it needs,
  * captures what the iPod plays over USB and serves it as a live stream,
  * tells the Sonos speaker to play that stream when music starts, and to
    stop when the iPod has been quiet for a while or leaves the dock,
  * when the iPod is idle and new songs are waiting, switches it to disk
    mode, copies them on, and switches back.

The hardware-facing parts are behind two small interfaces so the same logic
runs against the virtual iPod (tested) and the real one (not yet):
  an "ipod" backend: wait(), mode switching, accessory transport, audio, sync
  a "speaker" backend: play(uri), stop()
"""
import http.server
import queue
import socketserver
import struct
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ipod_accessory import Accessory, IapError

DISK_MODE = 1
ACCESSORY_MODE = 2


class Settings:
    def __init__(self, **kw):
        self.stream_host = "127.0.0.1"   # address the speaker can reach
        self.stream_port = 8090
        self.start_after = 0.15          # seconds of sound before the speaker starts
        self.stop_after = 60.0           # seconds of silence before the speaker stops
        self.sync_after_idle = 120.0     # seconds of silence before a sync may start
        self.sync_enabled = True
        self.__dict__.update(kw)


class StreamServer:
    """Serves the captured audio as an endless WAV file, one URL per sample rate."""

    def __init__(self, host, port, log):
        self.log = log
        self.clients = []
        self.lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.do_GET(head=True)

            def do_GET(self, head=False):
                name = self.path.strip("/").split("?")[0]
                if not (name.startswith("ipod-") and name.endswith(".wav")):
                    self.send_error(404)
                    return
                try:
                    rate = int(name[5:-4])
                except ValueError:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                if head:
                    return
                big = 0x7FFFF000
                self.wfile.write(b"RIFF" + struct.pack("<I", big + 36) + b"WAVEfmt " +
                                 struct.pack("<IHHIIHH", 16, 1, 2, rate, rate * 4, 4, 16) +
                                 b"data" + struct.pack("<I", big))
                q = queue.Queue(maxsize=400)
                client = (rate, q)
                with outer.lock:
                    outer.clients.append(client)
                outer.log(f"speaker connected to the {rate} Hz stream")
                try:
                    while True:
                        chunk = q.get(timeout=10)
                        if chunk is None:
                            break
                        self.wfile.write(chunk)
                except (queue.Empty, BrokenPipeError, ConnectionError, OSError):
                    pass
                finally:
                    with outer.lock:
                        if client in outer.clients:
                            outer.clients.remove(client)
                    outer.log("speaker disconnected from the stream")

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = Server(("0.0.0.0", port), Handler)
        self.url_base = f"http://{host}:{port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, rate):
        return f"{self.url_base}/ipod-{rate}.wav"

    def feed(self, rate, pcm):
        with self.lock:
            clients = list(self.clients)
        for r, q in clients:
            try:
                q.put_nowait(pcm if r == rate else None)
            except queue.Full:
                pass  # a stalled listener loses audio rather than delaying the rest

    def end_all(self):
        """End the stream for whoever is listening: the music source is gone."""
        with self.lock:
            clients = list(self.clients)
        for r, q in clients:
            while True:
                try:
                    q.put_nowait(None)
                    break
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass

    def close(self):
        self.end_all()
        self.httpd.shutdown()
        self.httpd.server_close()


class Dock:
    def __init__(self, ipod, speaker, settings=None, log=print):
        self.ipod = ipod
        self.speaker = speaker
        self.s = settings or Settings()
        self.log = log
        self.stream = StreamServer(self.s.stream_host, self.s.stream_port, log)
        self.running = True
        self.state = "empty"
        self.rate = None
        self.speaker_on = False
        self.speaker_rate = None
        self.sound_since = None
        self.quiet_since = None
        self.events = []
        self.lock = threading.Lock()

    def event(self, name, **kw):
        self.events.append((time.monotonic(), name, kw))
        self.log(f"dock: {name} {kw if kw else ''}".rstrip())

    # called from the capture thread with each batch of audio
    def on_audio(self, pcm):
        now = time.monotonic()
        rate = self.rate
        if rate:
            self.stream.feed(rate, pcm)
        with self.lock:
            if pcm.count(0) == len(pcm):
                self.sound_since = None
                if self.quiet_since is None:
                    self.quiet_since = now
            else:
                self.quiet_since = None
                if self.sound_since is None:
                    self.sound_since = now

    def on_rate(self, rate):
        self.audio.set_rate(rate)
        if rate != self.rate:
            self.rate = rate
            self.event("sample rate", rate=rate)

    def speaker_stop(self, why):
        if self.speaker_on:
            self.speaker_on = False
            self.speaker.stop()
            self.event("speaker stop", why=why)

    def enter_accessory_mode(self):
        self.acc_transport, self.audio = self.ipod.accessory_mode(self.on_audio)
        self.acc = Accessory(self.acc_transport)
        self.acc.on_sample_rate = self.on_rate
        self.acc.connect()
        with self.lock:
            self.sound_since = None
            self.quiet_since = time.monotonic()
        self.audio.start()
        self.state = "accessory"
        self.event("accessory mode")

    def leave_accessory_mode(self):
        try:
            self.audio.stop()
            self.acc_transport.close()
        except Exception:
            pass

    def sync(self):
        self.speaker_stop("sync")
        self.stream.end_all()
        self.leave_accessory_mode()
        self.state = "sync"
        self.event("sync start")
        copied = self.ipod.sync()
        self.event("sync done", copied=copied)
        self.enter_accessory_mode()

    def serve_one_docking(self):
        self.enter_accessory_mode()
        while self.running and self.ipod.present():
            self.acc.poll(0.1)
            if self.audio.error:
                raise self.audio.error
            now = time.monotonic()
            with self.lock:
                sound, quiet = self.sound_since, self.quiet_since
            if sound is not None and now - sound >= self.s.start_after and self.rate:
                if not self.speaker_on or self.speaker_rate != self.rate:
                    self.speaker_on = True
                    self.speaker_rate = self.rate
                    self.speaker.play(self.stream.url(self.rate))
                    self.event("speaker play", url=self.stream.url(self.rate))
            if quiet is not None:
                if now - quiet >= self.s.stop_after:
                    self.speaker_stop("quiet")
                if (self.s.sync_enabled and now - quiet >= self.s.sync_after_idle
                        and self.ipod.sync_pending()):
                    self.sync()

    def run(self):
        while self.running:
            if not self.ipod.wait(1.0):
                continue
            self.event("docked")
            try:
                self.serve_one_docking()
            except (IapError, OSError, Exception) as e:  # an undock mid-transfer lands here
                self.log(f"dock: session ended: {type(e).__name__}: {e}")
            self.stream.end_all()
            self.speaker_stop("undocked")
            self.leave_accessory_mode()
            self.ipod.close()
            self.state = "empty"
            self.rate = None
            self.event("undocked")
            time.sleep(0.5)

    def stop(self):
        self.running = False
        self.stream.close()
