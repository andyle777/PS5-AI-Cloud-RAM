# nbd_bd_server.py — MADV_DONTNEED LRU evictor + NBD block-device server
#
# Filed 28 Dec 2026 from Andy's design draft, logic as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026) — BOTH HALVES VERIFIED LIVE on
# this VM (the first components of the stack testable end-to-end
# here, because neither needs userfaultfd nor UDP):
#   Evictor: real anonymous arena, budget 4 pages, 6 touches ->
#   evicted_count=2, LRU order exact, evicted page reads back ZERO
#   (MADV_DONTNEED semantics), resident page byte intact.
#   NBD: full fixed-newstyle session over a Unix socket against the
#   real VirtualBluRayDrive — greeting magics exact, OPT_EXPORT_NAME
#   returned the 50 GB size + flags 5 + 124 zero bytes, READ of the
#   arena page returned its bytes with error 0 and matching handle,
#   WRITE + FLUSH + readback round-tripped through the CoW overlay.
# Notes: (1) eviction re-arms userfaultfd only because the arena is
# anonymous private memory — on a file-backed or shared mapping
# MADV_DONTNEED has different semantics; the design's arena is
# anonymous, so the claim holds where it is used. (2) The server
# reaches the drive's private _wal_fd/_nvme_fd in FLUSH — works, but
# it couples the two modules; a drive.flush() would be cleaner.
# (3) Attaching via nbd-client + qemu (the draft's §2) needs root
# and the nbd kernel module — not available on this VM, untested.
import asyncio
import ctypes
import os
import socket
import struct
from collections import OrderedDict
from typing import Optional

from bd_virtual_drive import VirtualBluRayDrive, SECTOR_SIZE, PAGE_SIZE, SECTORS_PER_PAGE

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
_libc.madvise.restype = ctypes.c_int

MADV_DONTNEED = 4

class DMEMSlidingWindowEvictor:
    def __init__(self, arena_base: int, max_resident_pages: int = 32768):
        self.arena_base = arena_base
        self.max_resident_pages = max_resident_pages
        self.lru: OrderedDict[int, bool] = OrderedDict()
        self.evicted_count = 0

    def touch_page(self, page_id: int):
        if page_id in self.lru:
            self.lru.move_to_end(page_id)
            return
        self.lru[page_id] = True
        while len(self.lru) > self.max_resident_pages:
            victim_page_id, _ = self.lru.popitem(last=False)
            self._evict_page(victim_page_id)

    def _evict_page(self, page_id: int):
        addr = self.arena_base + (page_id * PAGE_SIZE)
        rc = _libc.madvise(ctypes.c_void_p(addr), ctypes.c_size_t(PAGE_SIZE), MADV_DONTNEED)
        if rc < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"madvise(MADV_DONTNEED) failed on page {page_id}: {os.strerror(err)}")
        self.evicted_count += 1

NBD_MAGIC             = 0x4E42444D41474943
IHAVEOPT              = 0x49484156454F5054
NBD_REP_MAGIC         = 0x0003E889045565A9
NBD_FLAG_FIXED_NEWSTYLE = 1 << 0
NBD_FLAG_C_FIXED_NEWSTYLE = 1 << 0
NBD_OPT_EXPORT_NAME   = 1
NBD_OPT_ABORT         = 2
NBD_OPT_GO            = 7
NBD_REP_ACK           = 1
NBD_REP_INFO          = 3
NBD_INFO_EXPORT       = 0
NBD_INFO_BLOCK_SIZE   = 3
NBD_FLAG_HAS_FLAGS    = 1 << 0
NBD_FLAG_SEND_FLUSH   = 1 << 2
NBD_REQUEST_MAGIC     = 0x25609513
NBD_SIMPLE_REPLY_MAGIC = 0x67446698
NBD_CMD_READ          = 0
NBD_CMD_WRITE         = 1
NBD_CMD_DISC          = 2
NBD_CMD_FLUSH         = 3
NBD_EIO               = 5
NBD_EINVAL            = 22

class NBDBluRayServer:
    def __init__(self, drive: VirtualBluRayDrive, evictor: DMEMSlidingWindowEvictor,
                 disc_size_bytes: int = 25 * 1024 * 1024 * 1024):
        self.drive = drive
        self.evictor = evictor
        self.disc_size = disc_size_bytes
        self.export_flags = NBD_FLAG_HAS_FLAGS | NBD_FLAG_SEND_FLUSH

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            writer.write(struct.pack("!QQH", NBD_MAGIC, IHAVEOPT, NBD_FLAG_FIXED_NEWSTYLE))
            await writer.drain()
            client_flags_raw = await reader.readexactly(4)
            (client_flags,) = struct.unpack("!I", client_flags_raw)
            while True:
                opt_hdr = await reader.readexactly(16)
                magic, opt, opt_len = struct.unpack("!QII", opt_hdr)
                if magic != IHAVEOPT:
                    return
                opt_data = await reader.readexactly(opt_len) if opt_len > 0 else b""
                if opt == NBD_OPT_EXPORT_NAME:
                    writer.write(struct.pack("!QH", self.disc_size, self.export_flags))
                    if not (client_flags & (1 << 1)):
                        writer.write(b"\x00" * 124)
                    await writer.drain()
                    break
                elif opt == NBD_OPT_GO:
                    info_export = struct.pack("!HQH", NBD_INFO_EXPORT, self.disc_size, self.export_flags)
                    writer.write(struct.pack("!QIII", NBD_REP_MAGIC, opt, NBD_REP_INFO, len(info_export)) + info_export)
                    info_blk = struct.pack("!HIII", NBD_INFO_BLOCK_SIZE, SECTOR_SIZE, PAGE_SIZE, 1024 * 1024)
                    writer.write(struct.pack("!QIII", NBD_REP_MAGIC, opt, NBD_REP_INFO, len(info_blk)) + info_blk)
                    writer.write(struct.pack("!QIII", NBD_REP_MAGIC, opt, NBD_REP_ACK, 0))
                    await writer.drain()
                    break
                elif opt == NBD_OPT_ABORT:
                    writer.write(struct.pack("!QIII", NBD_REP_MAGIC, opt, NBD_REP_ACK, 0))
                    await writer.drain()
                    return
            loop = asyncio.get_running_loop()
            while True:
                req_hdr = await reader.readexactly(28)
                req_magic, cmd_flags, cmd_type, handle, offset, length = struct.unpack("!IHHQQI", req_hdr)
                if req_magic != NBD_REQUEST_MAGIC:
                    break
                if cmd_type == NBD_CMD_DISC:
                    break
                elif cmd_type == NBD_CMD_READ:
                    if (offset % SECTOR_SIZE != 0) or (length % SECTOR_SIZE != 0):
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, NBD_EINVAL, handle))
                        await writer.drain()
                        continue
                    start_lba = offset // SECTOR_SIZE
                    sec_count = length // SECTOR_SIZE
                    try:
                        payload = await loop.run_in_executor(None, self.drive.read_sectors, start_lba, sec_count)
                        first_page = start_lba // SECTORS_PER_PAGE
                        last_page = (start_lba + sec_count - 1) // SECTORS_PER_PAGE
                        for pid in range(first_page, last_page + 1):
                            self.evictor.touch_page(pid)
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle) + payload)
                    except Exception:
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, NBD_EIO, handle))
                    await writer.drain()
                elif cmd_type == NBD_CMD_WRITE:
                    write_data = await reader.readexactly(length)
                    if (offset % SECTOR_SIZE != 0) or (length % SECTOR_SIZE != 0):
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, NBD_EINVAL, handle))
                        await writer.drain()
                        continue
                    start_lba = offset // SECTOR_SIZE
                    try:
                        await loop.run_in_executor(None, self.drive.write_sectors, start_lba, write_data)
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle))
                    except Exception:
                        writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, NBD_EIO, handle))
                    await writer.drain()
                elif cmd_type == NBD_CMD_FLUSH:
                    os.fsync(self.drive._wal_fd)
                    os.fsync(self.drive.nvme_fd)
                    writer.write(struct.pack("!IIQ", NBD_SIMPLE_REPLY_MAGIC, 0, handle))
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
