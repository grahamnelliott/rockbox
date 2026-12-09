"""A small USB/IP client: talks to a USB/IP server as a USB host would.

It lets a test drive a USB device (here the virtual iPod) with no kernel
support: control, bulk, interrupt and isochronous transfers over one TCP
connection. Only what the dock tests need is implemented.
"""
import socket
import struct
import threading

USBIP_VERSION = 0x0111
EPIPE = 32


class UsbError(Exception):
    def __init__(self, status, what=""):
        super().__init__(f"USB transfer failed with status {status} {what}".strip())
        self.status = status


class Stall(UsbError):
    pass


class Timeout(UsbError):
    def __init__(self, what=""):
        super().__init__(-110, what)


def _recvn(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("USB/IP server closed the connection")
        buf += chunk
    return bytes(buf)


def list_devices(host="127.0.0.1", port=3240):
    s = socket.create_connection((host, port), timeout=5)
    s.sendall(struct.pack(">HHI", USBIP_VERSION, 0x8005, 0))
    ver, cmd, status, n = struct.unpack(">HHII", _recvn(s, 12))
    devs = []
    for _ in range(n):
        d = _recvn(s, 312)
        busid = d[256:288].split(b"\0")[0].decode()
        vid, pid = struct.unpack(">HH", d[300:304])
        nif = d[311]
        _recvn(s, 4 * nif)
        devs.append({"busid": busid, "vid": vid, "pid": pid})
    s.close()
    return devs


class Pending:
    def __init__(self, dir_in, npackets):
        self.dir_in = dir_in
        self.npackets = npackets
        self.event = threading.Event()
        self.status = None
        self.data = b""
        self.packets = None


class UsbipDevice:
    def __init__(self, host="127.0.0.1", port=3240, busid="1-1"):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.sendall(struct.pack(">HHI", USBIP_VERSION, 0x8003, 0)
                          + busid.encode().ljust(32, b"\0"))
        ver, cmd, status = struct.unpack(">HHI", _recvn(self.sock, 8))
        if status != 0:
            raise ConnectionError(f"USB/IP import of {busid} refused")
        d = _recvn(self.sock, 312)
        busnum, devnum, self.speed = struct.unpack(">III", d[288:300])
        self.vid, self.pid = struct.unpack(">HH", d[300:304])
        self.devid = busnum << 16 | devnum
        self.sock.settimeout(None)
        self.seq = 0
        self.pending = {}
        self.lock = threading.Lock()
        self.closed = False
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    # ---- wire ----
    def _read_loop(self):
        try:
            while True:
                h = _recvn(self.sock, 48)
                cmd, seq = struct.unpack(">II", h[:8])
                if cmd == 3:
                    status, actual, start, npk, errs = struct.unpack(">iiiii", h[20:40])
                    with self.lock:
                        p = self.pending.pop(seq, None)
                    data = b""
                    packets = None
                    if p is None:
                        raise ConnectionError(f"reply for unknown URB {seq}")
                    if p.dir_in and actual > 0:
                        data = _recvn(self.sock, actual)
                    if p.npackets:
                        raw = _recvn(self.sock, 16 * p.npackets)
                        packets = []
                        pos = 0
                        for i in range(p.npackets):
                            off, ln, act, st = struct.unpack(">IIIi", raw[16 * i:16 * i + 16])
                            if p.dir_in:
                                packets.append((st, data[pos:pos + act]))
                                pos += act
                            else:
                                packets.append((st, act))
                    p.status, p.data, p.packets = status, data, packets
                    p.event.set()
                elif cmd == 4:
                    with self.lock:
                        p = self.pending.pop(("unlink", seq), None)
                    if p:
                        p.status = struct.unpack(">i", h[20:24])[0]
                        p.event.set()
                else:
                    raise ConnectionError(f"unexpected USB/IP reply {cmd}")
        except (ConnectionError, OSError):
            self.closed = True
            with self.lock:
                for p in self.pending.values():
                    p.status = -108
                    p.event.set()
                self.pending.clear()

    def submit(self, ep, dir_in, length=0, data=b"", setup=b"\0" * 8,
               iso_lengths=None, interval=0, flags=0):
        """Queue one transfer and return its handle without waiting."""
        with self.lock:
            self.seq += 1
            seq = self.seq
            npk = len(iso_lengths) if iso_lengths else 0
            p = Pending(dir_in, npk)
            p.seq = seq
            self.pending[seq] = p
            if dir_in:
                buflen = sum(iso_lengths) if iso_lengths else length
                payload = b""
            else:
                buflen = len(data)
                payload = bytes(data)
            msg = struct.pack(">IIIII", 1, seq, self.devid, 1 if dir_in else 0, ep)
            msg += struct.pack(">IiiiI", flags, buflen, 0, npk, interval)
            msg += bytes(setup) + payload
            if iso_lengths:
                off = 0
                for ln in iso_lengths:
                    msg += struct.pack(">IIII", off, ln, 0, 0)
                    off += ln
            self.sock.sendall(msg)
        return p

    def unlink(self, p):
        with self.lock:
            self.seq += 1
            seq = self.seq
            u = Pending(False, 0)
            self.pending[("unlink", seq)] = u
            self.sock.sendall(struct.pack(">IIIII", 2, seq, self.devid, 0, 0)
                              + struct.pack(">I", p.seq) + b"\0" * 24)
        u.event.wait(5)
        with self.lock:
            self.pending.pop(p.seq, None)
        return u.status

    def wait(self, p, timeout=5.0, what=""):
        if not p.event.wait(timeout):
            self.unlink(p)
            if not p.event.is_set():
                raise Timeout(what)
        if p.status == -EPIPE:
            raise Stall(p.status, what)
        if p.status != 0:
            raise UsbError(p.status, what)
        return p

    # ---- transfers ----
    def control(self, bmRequestType, bRequest, wValue=0, wIndex=0, data_or_length=0,
                timeout=5.0):
        dir_in = bool(bmRequestType & 0x80)
        if dir_in:
            length, data = int(data_or_length), b""
        else:
            data = bytes(data_or_length) if not isinstance(data_or_length, int) else b""
            length = len(data)
        setup = struct.pack("<BBHHH", bmRequestType, bRequest, wValue, wIndex, length)
        p = self.submit(0, dir_in, length=length, data=data, setup=setup)
        self.wait(p, timeout, f"control {bmRequestType:02x} {bRequest:02x} {wValue:04x}")
        return p.data if dir_in else length

    def read(self, ep, length, timeout=5.0):
        """Bulk or interrupt IN."""
        p = self.submit(ep & 0x7f, True, length=length)
        return self.wait(p, timeout, f"read ep {ep & 0x7f}").data

    def write(self, ep, data, timeout=5.0):
        """Bulk or interrupt OUT."""
        p = self.submit(ep & 0x7f, False, data=data)
        self.wait(p, timeout, f"write ep {ep & 0x7f}")
        return len(data)

    def iso_read(self, ep, npackets, packet_size, interval=8, timeout=5.0):
        p = self.submit(ep & 0x7f, True, iso_lengths=[packet_size] * npackets,
                        interval=interval)
        self.wait(p, timeout, f"iso read ep {ep & 0x7f}")
        return [d for st, d in p.packets]

    # ---- standard requests ----
    def get_descriptor(self, dtype, index=0, length=255, lang=0):
        return self.control(0x80, 6, dtype << 8 | index, lang, length)

    def get_string(self, index):
        if not index:
            return ""
        d = self.get_descriptor(3, index, 255, 0x0409)
        return d[2:d[0]].decode("utf-16-le", "replace")

    def get_configuration(self):
        return self.control(0x80, 8, 0, 0, 1)[0]

    def set_configuration(self, value):
        return self.control(0x00, 9, value, 0, 0)

    def set_interface(self, interface, alt):
        return self.control(0x01, 11, alt, interface, 0)

    def clear_halt(self, ep_address):
        return self.control(0x02, 1, 0, ep_address, 0)

    def config_descriptor(self, index):
        head = self.get_descriptor(2, index, 9)
        total = struct.unpack("<H", head[2:4])[0]
        return self.get_descriptor(2, index, total)


def parse_config(raw):
    """Split a configuration descriptor into its interfaces and endpoints."""
    cfg = {"value": raw[5], "interfaces": [], "raw": raw}
    pos = 0
    cur = None
    while pos + 2 <= len(raw):
        ln, typ = raw[pos], raw[pos + 1]
        if ln < 2:
            break
        d = raw[pos:pos + ln]
        if typ == 4:
            cur = {"number": d[2], "alt": d[3], "class": d[5], "subclass": d[6],
                   "protocol": d[7], "endpoints": [], "extra": []}
            cfg["interfaces"].append(cur)
        elif typ == 5 and cur is not None:
            cur["endpoints"].append({"address": d[2], "attributes": d[3],
                                     "mps": struct.unpack("<H", d[4:6])[0],
                                     "interval": d[6]})
        elif cur is not None:
            cur["extra"].append(d)
        pos += ln
    return cfg
