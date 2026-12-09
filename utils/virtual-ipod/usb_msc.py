"""USB mass storage (bulk-only transport, SCSI) through the USB/IP test client.

Enough of a disk driver to do what the dock's sync does to the iPod: read the
disk, change files, write the changed blocks back, and let go of the disk.
"""
import struct

from usbip_client import Stall, UsbError


class ScsiError(Exception):
    pass


class MassStorage:
    def __init__(self, dev, interface, ep_in, ep_out, lun=0):
        self.dev = dev
        self.interface = interface
        self.ep_in = ep_in
        self.ep_out = ep_out
        self.lun = lun
        self.tag = 0
        self.block_size = 512
        self.blocks = 0

    def command(self, cdb, data_in=0, data_out=b"", timeout=20.0):
        self.tag += 1
        length = data_in or len(data_out)
        flags = 0x80 if data_in else 0
        cbw = struct.pack("<IIIBBB", 0x43425355, self.tag, length, flags, self.lun,
                          len(cdb)) + bytes(cdb).ljust(16, b"\0")
        self.dev.write(self.ep_out, cbw, timeout)
        data = b""
        try:
            if data_in:
                data = self.dev.read(self.ep_in, data_in, timeout)
            elif data_out:
                self.dev.write(self.ep_out, data_out, timeout)
        except Stall:
            self.dev.clear_halt(self.ep_in if data_in else self.ep_out)
        try:
            csw = self.dev.read(self.ep_in, 13, timeout)
        except Stall:
            self.dev.clear_halt(self.ep_in)
            csw = self.dev.read(self.ep_in, 13, timeout)
        sig, tag, residue, status = struct.unpack("<IIIB", csw)
        if sig != 0x53425355 or tag != self.tag:
            raise ScsiError(f"bad status block {csw.hex()}")
        return status, data

    def request_sense(self):
        status, data = self.command([0x03, 0, 0, 0, 18, 0], data_in=18)
        if len(data) < 14:
            return (0, 0, 0)
        return data[2] & 0x0F, data[12], data[13]

    def ok(self, cdb, **kw):
        status, data = self.command(cdb, **kw)
        if status != 0:
            raise ScsiError(f"command {cdb[0]:02x} failed, sense {self.request_sense()}")
        return data

    def test_unit_ready(self):
        status, _ = self.command([0x00, 0, 0, 0, 0, 0])
        if status != 0:
            self.request_sense()
        return status == 0

    def inquiry(self):
        d = self.ok([0x12, 0, 0, 0, 36, 0], data_in=36)
        return d[8:16].decode().strip(), d[16:32].decode().strip(), d[32:36].decode().strip()

    def read_capacity(self):
        d = self.ok([0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0], data_in=8)
        last, self.block_size = struct.unpack(">II", d)
        self.blocks = last + 1
        return self.blocks, self.block_size

    def read(self, lba, count):
        cdb = struct.pack(">BBIBHB", 0x28, 0, lba, 0, count, 0)
        return self.ok(cdb, data_in=count * self.block_size)

    def write(self, lba, data):
        count = len(data) // self.block_size
        cdb = struct.pack(">BBIBHB", 0x2A, 0, lba, 0, count, 0)
        self.ok(cdb, data_out=data)

    def sync_cache(self):
        self.command([0x35, 0, 0, 0, 0, 0, 0, 0, 0, 0])

    def allow_removal(self, allow=True):
        self.command([0x1E, 0, 0, 0, 0 if allow else 1, 0])

    def eject(self):
        # START STOP UNIT with the load/eject bit: what "eject" on a host sends
        return self.command([0x1B, 0, 0, 0, 0x02, 0])[0]

    def read_image(self, path, chunk=128):
        with open(path, "wb") as f:
            lba = 0
            while lba < self.blocks:
                n = min(chunk, self.blocks - lba)
                f.write(self.read(lba, n))
                lba += n

    def write_changes(self, old_path, new_path, chunk=128):
        """Write back only the blocks that differ between two images."""
        size = chunk * self.block_size
        written = 0
        with open(old_path, "rb") as a, open(new_path, "rb") as b:
            lba = 0
            while True:
                x, y = a.read(size), b.read(size)
                if not y:
                    break
                if x != y:
                    self.write(lba, y)
                    written += len(y) // self.block_size
                lba += chunk
        return written
