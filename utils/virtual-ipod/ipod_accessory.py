"""The dock's side of the iPod Accessory Protocol (iAP1) over USB.

Rockbox on the iPod classic offers a second USB configuration that behaves
like Apple's dock mode: a HID interface that carries iAP packets and a USB
audio interface that carries what the iPod plays. The iPod only sends audio
after the accessory has identified itself, "authenticated", and told it
which sample rates it takes. This module does that conversation.

Rockbox does not check the authentication signature, so a placeholder
certificate is enough. Apple's own firmware would refuse it.

The transport is separate from the protocol: UsbipHidTransport talks to the
virtual iPod through the USB/IP test client, HidrawTransport talks to a real
iPod through Linux /dev/hidraw.
"""
import os
import select
import struct
import time

# report id -> size without the id byte (link control byte + data)
OUT_REPORTS_HS = [(0x0D, 5), (0x0E, 9), (0x0F, 13), (0x10, 17), (0x11, 25),
                  (0x12, 49), (0x13, 95), (0x14, 193), (0x15, 255)]
OUT_REPORTS_FS = [(0x05, 8), (0x06, 10), (0x07, 14), (0x08, 20), (0x09, 63)]
MAX_IN_REPORT_HS = 768
MAX_IN_REPORT_FS = 64

LINK_CONTINUE = 1
LINK_MORE = 2

LINGO_GENERAL = 0x00
LINGO_SIMPLE_REMOTE = 0x02
LINGO_EXTENDED = 0x04
LINGO_DIGITAL_AUDIO = 0x0A

GEN_IPOD_ACK = 0x02
GEN_IDENTIFY_DEVICE_LINGOES = 0x13
GEN_GET_ACC_AUTH_INFO = 0x14
GEN_RET_ACC_AUTH_INFO = 0x15
GEN_ACK_ACC_AUTH_INFO = 0x16
GEN_GET_ACC_AUTH_SIG = 0x17
GEN_RET_ACC_AUTH_SIG = 0x18
GEN_ACK_ACC_AUTH_STATUS = 0x19

DA_ACC_ACK = 0x00
DA_IPOD_ACK = 0x01
DA_GET_SAMPLE_RATE_CAPS = 0x02
DA_RET_SAMPLE_RATE_CAPS = 0x03
DA_TRACK_NEW_AUDIO_ATTRIBUTES = 0x04

SAMPLE_RATES = (32000, 44100, 48000)


class IapError(Exception):
    pass


class UsbipHidTransport:
    """HID reports through the USB/IP test client (usbip_client.UsbipDevice)."""

    def __init__(self, dev, interface, ep_in, highspeed=True):
        self.dev = dev
        self.interface = interface
        self.ep_in = ep_in
        self.highspeed = highspeed
        self.pending = None

    def send_report(self, report):
        # HID SET_REPORT, output report
        self.dev.control(0x21, 0x09, 0x0200 | report[0], self.interface, report)

    def recv_report(self, timeout):
        size = MAX_IN_REPORT_HS if self.highspeed else MAX_IN_REPORT_FS
        if self.pending is None:
            self.pending = self.dev.submit(self.ep_in & 0x7f, True, length=size)
        if not self.pending.event.wait(timeout):
            return None
        p, self.pending = self.pending, None
        if p.status != 0:
            raise IapError(f"interrupt transfer failed: {p.status}")
        return p.data

    def close(self):
        if self.pending is not None:
            self.dev.unlink(self.pending)
            self.pending = None


class HidrawTransport:
    """HID reports through Linux hidraw, for the real dock."""

    def __init__(self, path, highspeed=True):
        self.fd = os.open(path, os.O_RDWR)
        self.highspeed = highspeed

    def send_report(self, report):
        os.write(self.fd, report)

    def recv_report(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None
        return os.read(self.fd, 1024)

    def close(self):
        os.close(self.fd)


def build_packet(lingo, command, payload=b""):
    body = bytes([lingo, command]) + bytes(payload)
    if len(body) <= 0xFC:
        head = bytes([len(body)])
    else:
        head = b"\0" + struct.pack(">H", len(body))
    checksum = (-sum(head + body)) & 0xFF
    return b"\x55" + head + body + bytes([checksum])


def parse_packets(buf):
    """Yield (lingo, command, payload) for each packet in a reassembled buffer."""
    pos = 0
    while pos < len(buf):
        if buf[pos] in (0x00, 0xFF):
            pos += 1
            continue
        if buf[pos] != 0x55:
            raise IapError(f"bad start byte {buf[pos]:02x}")
        start = pos + 1
        length = buf[start]
        pos = start + 1
        if length == 0:
            length = struct.unpack(">H", buf[pos:pos + 2])[0]
            pos += 2
        end = pos + length
        if end + 1 > len(buf):
            raise IapError("truncated packet")
        if sum(buf[start:end + 1]) & 0xFF:
            raise IapError("bad checksum")
        lingo = buf[pos]
        if lingo == LINGO_EXTENDED:
            command = struct.unpack(">H", buf[pos + 1:pos + 3])[0]
            payload = buf[pos + 3:end]
        else:
            command = buf[pos + 1]
            payload = buf[pos + 2:end]
        yield lingo, command, bytes(payload)
        pos = end + 1
        # a report is padded with zeros after the packet
        return


class Accessory:
    """One accessory session with the iPod."""

    def __init__(self, transport, log=None, sample_rates=SAMPLE_RATES):
        self.t = transport
        self.log = log or (lambda *a: None)
        self.sample_rates = sample_rates
        self.rx = bytearray()
        self.identified = False
        self.authenticated = False
        self.caps_sent = False
        self.sample_rate = None
        self.on_sample_rate = None
        self.trace = []

    # ---- framing ----
    def send(self, lingo, command, payload=b""):
        packet = build_packet(lingo, command, payload)
        table = OUT_REPORTS_HS if self.t.highspeed else OUT_REPORTS_FS
        biggest = table[-1][1] - 1
        chunks = [packet[i:i + biggest] for i in range(0, len(packet), biggest)]
        for i, chunk in enumerate(chunks):
            rid, size = next(((r, s) for r, s in table if s - 1 >= len(chunk)), table[-1])
            link = (LINK_CONTINUE if i > 0 else 0) | (LINK_MORE if i < len(chunks) - 1 else 0)
            self.t.send_report(bytes([rid, link]) + chunk.ljust(size - 1, b"\0"))
        self.trace.append(("acc", lingo, command, bytes(payload)))
        self.log(f"acc  -> {lingo:02x}:{command:02x} {bytes(payload).hex()}")

    def poll(self, timeout=0.5):
        """Handle at most one incoming packet. Returns it, or None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            report = self.t.recv_report(max(left, 0))
            if report is None:
                return None
            if len(report) < 2:
                continue
            link = report[1]
            if not link & LINK_CONTINUE:
                self.rx.clear()
            self.rx += report[2:]
            if link & LINK_MORE:
                continue
            buf, self.rx = bytes(self.rx), bytearray()
            for lingo, command, payload in parse_packets(buf):
                self.trace.append(("ipod", lingo, command, payload))
                self.log(f"ipod -> {lingo:02x}:{command:02x} {payload.hex()}")
                self.handle(lingo, command, payload)
                return lingo, command, payload

    # ---- protocol ----
    def identify(self):
        lingoes = 1 << LINGO_GENERAL | 1 << LINGO_SIMPLE_REMOTE | 1 << LINGO_DIGITAL_AUDIO
        options = 0b10  # authenticate immediately
        device_id = 0x00000200
        self.identified = self.authenticated = self.caps_sent = False
        self.send(LINGO_GENERAL, GEN_IDENTIFY_DEVICE_LINGOES,
                  struct.pack(">III", lingoes, options, device_id))

    def handle(self, lingo, command, payload):
        if lingo == LINGO_GENERAL:
            if command == GEN_IPOD_ACK and len(payload) >= 2:
                if payload[1] == GEN_IDENTIFY_DEVICE_LINGOES:
                    if payload[0] != 0:
                        raise IapError(f"iPod refused the identification: {payload[0]}")
                    self.identified = True
            elif command == GEN_GET_ACC_AUTH_INFO:
                # authentication 2.0, certificate in one section; a placeholder
                cert = b"dock placeholder certificate"
                self.send(LINGO_GENERAL, GEN_RET_ACC_AUTH_INFO, bytes([2, 0, 0, 0]) + cert)
            elif command == GEN_ACK_ACC_AUTH_INFO:
                if payload[:1] != b"\0":
                    raise IapError("iPod refused the certificate")
            elif command == GEN_GET_ACC_AUTH_SIG:
                self.send(LINGO_GENERAL, GEN_RET_ACC_AUTH_SIG, bytes(64))
            elif command == GEN_ACK_ACC_AUTH_STATUS:
                if payload[:1] != b"\0":
                    raise IapError("iPod refused the signature")
                self.authenticated = True
        elif lingo == LINGO_DIGITAL_AUDIO:
            if command == DA_GET_SAMPLE_RATE_CAPS:
                self.send(LINGO_DIGITAL_AUDIO, DA_RET_SAMPLE_RATE_CAPS,
                          b"".join(struct.pack(">I", r) for r in self.sample_rates))
                self.caps_sent = True
            elif command == DA_TRACK_NEW_AUDIO_ATTRIBUTES:
                rate = struct.unpack(">I", payload[:4])[0]
                self.sample_rate = rate
                # set the stream up first: the iPod sends silence until the
                # USB sample rate matches what it announced here
                if self.on_sample_rate:
                    self.on_sample_rate(rate)
                self.send(LINGO_DIGITAL_AUDIO, DA_ACC_ACK,
                          bytes([0, DA_TRACK_NEW_AUDIO_ATTRIBUTES]))

    def connect(self, timeout=10.0):
        """Identify and wait until the iPod is ready to send audio."""
        self.identify()
        deadline = time.monotonic() + timeout
        while not (self.identified and self.authenticated and self.caps_sent):
            if time.monotonic() > deadline:
                raise IapError(f"handshake timed out (identified={self.identified}, "
                               f"authenticated={self.authenticated}, caps={self.caps_sent})")
            self.poll(0.25)

    def press(self, play_pause=True):
        """Simple Remote: press and release Play/Pause."""
        self.send(LINGO_SIMPLE_REMOTE, 0x00, bytes([0x01 if play_pause else 0x00]))
        self.send(LINGO_SIMPLE_REMOTE, 0x00, bytes([0x00]))
