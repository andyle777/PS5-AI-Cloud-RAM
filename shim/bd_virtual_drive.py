# bd_virtual_drive.py — emulated PS3 Blu-ray R/W drive over the PS5 dmem pool
#
# Filed 28 Dec 2026 from Andy's design draft, logic as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026) — FUNCTIONAL CORE VERIFIED by an
# in-process test against a real anonymous arena + temp baseline ISO:
#   degraded link (220 ms / 18% loss) -> TIER_1; link down + baseline
#   -> TIER_2; Tier-0 arena read byte-exact with NVMe page mirror
#   written; CoW write/readback exact; WAL = 4,112 B for 2 sectors
#   (2 x (8 B LBA + 2,048 B)); baseline fallback byte-exact.
# Findings, in the file's own terms:
#   1. Threshold drift: the architecture prose triggers downgrade at
#      RTT > 150 ms; this code uses 180 ms. One number must win.
#   2. Tier 3 is unreachable whenever a baseline ISO is mounted —
#      link-down selects TIER_2 even fully offline, while the prose
#      defines Tier 3 as the disconnected mode. Doc/code drift.
#   3. The WAL is WRITE-ONLY: appended on every write, never read
#      back. There is no crash recovery and no journal replay to the
#      cloud on reconnect, both of which the Tier 3 prose promises.
#   4. The NVMe mirror is a synchronous pwrite inside the read path
#      (the comment says asynchronous); cow_sectors grows unbounded.
#   5. Only 2,048 B user-data sectors are handled; the prose's
#      2,352 B raw framing is not implemented (that figure is CD raw
#      framing in any case — BD user sectors are 2,048 B).
#   The SPE DSP assignments (LDC/BIS + AES on SPE #0, Kraken/Zstd on
#   SPE #1) are architecture prose in SYSTEM-ARCHITECTURE.md, not
#   code here — consistent with Cell-DNA's flat SPE doctrine.
import asyncio
import ctypes
import os
import struct
import time
from collections import OrderedDict
from enum import IntEnum
from typing import Dict, Optional

SECTOR_SIZE       = 2048
PAGE_SIZE         = 65536
SECTORS_PER_PAGE  = PAGE_SIZE // SECTOR_SIZE

class FailoverTier(IntEnum):
    TIER_0_CLOUD_QUIC   = 0
    TIER_1_NVME_CACHE   = 1
    TIER_2_BASELINE_ISO = 2
    TIER_3_OFFLINE_SAFE = 3

class VirtualBluRayDrive:
    def __init__(
        self,
        dmem_arena_base: int,
        dmem_arena_pages: int,
        nvme_cache_path: str = "/var/tmp/ps3_bd_nvme.cache",
        baseline_iso_path: Optional[str] = None,
        cow_journal_path: str = "/dev/shm/ps3_bd_cow.wal",
        emulate_2x_timing: bool = False,
    ):
        self.arena_base = dmem_arena_base
        self.arena_pages = dmem_arena_pages
        self.emulate_2x_timing = emulate_2x_timing
        self.current_tier = FailoverTier.TIER_0_CLOUD_QUIC
        self.cow_sectors: Dict[int, bytes] = {}
        self.cow_journal_path = cow_journal_path
        self._wal_fd = os.open(cow_journal_path, os.O_CREAT | os.O_RDWR, 0o644)
        self.nvme_fd = os.open(nvme_cache_path, os.O_CREAT | os.O_RDWR, 0o644)
        self.cached_pages: OrderedDict[int, bool] = OrderedDict()
        self.baseline_fd: Optional[int] = None
        if baseline_iso_path and os.path.exists(baseline_iso_path):
            self.baseline_fd = os.open(baseline_iso_path, os.O_RDONLY)
        self.cloud_healthy = True
        self.last_cloud_rtt_ms = 25.0

    def evaluate_failover_tier(self, cloud_rtt_ms: float, packet_loss: float, link_up: bool) -> FailoverTier:
        self.last_cloud_rtt_ms = cloud_rtt_ms
        if not link_up:
            self.cloud_healthy = False
            self.current_tier = (
                FailoverTier.TIER_2_BASELINE_ISO if self.baseline_fd is not None
                else FailoverTier.TIER_3_OFFLINE_SAFE
            )
        elif cloud_rtt_ms > 180.0 or packet_loss > 0.15:
            self.cloud_healthy = False
            self.current_tier = FailoverTier.TIER_1_NVME_CACHE
        else:
            self.cloud_healthy = True
            self.current_tier = FailoverTier.TIER_0_CLOUD_QUIC
        return self.current_tier

    def read_sectors(self, start_lba: int, sector_count: int) -> bytes:
        t0 = time.perf_counter()
        out = bytearray(sector_count * SECTOR_SIZE)
        for i in range(sector_count):
            lba = start_lba + i
            dst_off = i * SECTOR_SIZE
            if lba in self.cow_sectors:
                out[dst_off : dst_off + SECTOR_SIZE] = self.cow_sectors[lba]
                continue
            page_id = lba // SECTORS_PER_PAGE
            sector_in_page = lba % SECTORS_PER_PAGE
            byte_in_page = sector_in_page * SECTOR_SIZE
            if self.cloud_healthy and page_id < self.arena_pages:
                addr = self.arena_base + (page_id * PAGE_SIZE) + byte_in_page
                sector_bytes = ctypes.string_at(addr, SECTOR_SIZE)
                out[dst_off : dst_off + SECTOR_SIZE] = sector_bytes
                if page_id not in self.cached_pages:
                    full_page = ctypes.string_at(self.arena_base + (page_id * PAGE_SIZE), PAGE_SIZE)
                    os.pwrite(self.nvme_fd, full_page, page_id * PAGE_SIZE)
                    self.cached_pages[page_id] = True
                continue
            if page_id in self.cached_pages:
                data = os.pread(self.nvme_fd, SECTOR_SIZE, lba * SECTOR_SIZE)
                if len(data) == SECTOR_SIZE:
                    out[dst_off : dst_off + SECTOR_SIZE] = data
                    continue
            if self.baseline_fd is not None:
                data = os.pread(self.baseline_fd, SECTOR_SIZE, lba * SECTOR_SIZE)
                if len(data) == SECTOR_SIZE:
                    out[dst_off : dst_off + SECTOR_SIZE] = data
                    continue
            raise IOError(f"SCSI SENSE 0x03/0x11: Unrecovered Blu-ray read error at LBA {lba} (Tier {self.current_tier.name})")
        if self.emulate_2x_timing:
            target_sec = len(out) / (9.0 * 1024.0 * 1024.0)
            elapsed = time.perf_counter() - t0
            if elapsed < target_sec:
                time.sleep(target_sec - elapsed)
        return bytes(out)

    def write_sectors(self, start_lba: int, data: bytes) -> int:
        if len(data) % SECTOR_SIZE != 0:
            raise ValueError(f"Write payload must be a multiple of {SECTOR_SIZE} bytes.")
        sector_count = len(data) // SECTOR_SIZE
        for i in range(sector_count):
            lba = start_lba + i
            sec = data[i * SECTOR_SIZE : (i + 1) * SECTOR_SIZE]
            self.cow_sectors[lba] = sec
            record = struct.pack("<Q", lba) + sec
            os.write(self._wal_fd, record)
        return sector_count

    def close(self):
        os.close(self._wal_fd)
        os.close(self.nvme_fd)
        if self.baseline_fd is not None:
            os.close(self.baseline_fd)
