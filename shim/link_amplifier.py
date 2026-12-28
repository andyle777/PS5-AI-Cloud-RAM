# link_amplifier.py — transport-agnostic Link Amplifier & hook engine
# HARDENED REVISION (28 Dec 2026, draft-supplied): physical medium
# separated from degraded state, persistent versioned mmap + seqlock
# at 0x010-0x027, network-only RTT accounting, idempotent-only
# hedging.
#
# ADJUDICATION (Samus, 28 Dec 2026 — all verified live on this VM):
#   - State model: spike promotes via degraded_override; a fresh
#     detect_active_interface does NOT clobber it (physical stays
#     FIBER, effective stays SATELLITE); settled samples clear the
#     override back to the physical medium. Manual lock honoured.
#   - SHM block: magic 0x54505331 ("TPS1") present, seq even after
#     each sync, persistent mmap reused across syncs (seq advances
#     by exactly 2 per sync). Profiles now carry data_shards=64,
#     matching the 64 x 1024 B page geometry.
#   RESIDUAL CATCHES (recorded, not fixed here):
#   1. The seqlock counter is PER-PROCESS state (self._seq). The
#      protocol is sound for a single writer; two amplifier
#      instances in different processes (e.g. the gateway process
#      and a hooked agent) each start at seq 0 and interleave —
#      seq can repeat or regress and the torn-read guarantee
#      collapses. Cross-process soundness needs the counter
#      read-modify-written inside the shared block itself.
#   2. Hedge loop edge: if both tasks complete in the same wait
#      batch, next(iter(done_set)) may pick the failed one while
#      the successful one also sits in done_set; the loop then
#      waits on the remaining pending set and can raise despite a
#      success in hand. Iterate done_set for a success first.
#   3. Frozen-patch round (28 Dec 2026): sync is now a 3-step
#      flock commit (odd -> payload -> even), addressing ARM64
#      store reordering. The hedge drain arrived with a proven
#      while/else defect (raised a dead primary's exception after
#      the hedge succeeded) — corrected inline at the drain, marked
#      CORRECTED, then superseded by the drafter's explicit
#      succeeded-flag form (equivalent semantics, no else trap).
#      The LOCK_SH reader helper is now filed alongside the writer;
#      the watchdog-side consumer remains the open integration step.
#   4. Watchdog integration CLOSED (29 Dec 2026, Andy's tap —
#      Self-Upgrade Programme staged set): the launcher's
#      link_health_watchdog now consumes this block's
#      prefetch_pages as a cap via read_from_shared_bus()
#      (fail-closed at 0 on an invalid/absent snapshot), so catch
#      3's open step is landed. The per-process seq caveat in
#      catch 1 stands unchanged.
import asyncio
import fcntl
import mmap
import os
import struct
import time
from dataclasses import dataclass
from enum import IntEnum
from functools import wraps
from typing import Any, Callable, Dict, Optional, Tuple  # Any restored (Samus): the reader helper annotates Dict[str, Any]; the hardened draft's import line dropped it — collection failed on it

class LinkMedium(IntEnum):
    FIBER_ETHERNET = 0
    WIFI_MESH      = 1
    CELLULAR_5G    = 2
    SATELLITE_LEO  = 3
    OFFLINE_LOCAL  = 4

@dataclass(frozen=True)
class AmplifierProfile:
    medium: LinkMedium
    mtu_payload_bytes: int
    data_shards: int
    fec_parity_shards: int
    pacing_us: int
    multipath_spray: bool
    recommended_prefetch_pages: int

LINK_PROFILES: Dict[LinkMedium, AmplifierProfile] = {
    LinkMedium.FIBER_ETHERNET: AmplifierProfile(LinkMedium.FIBER_ETHERNET, 1420, 64,  4,  10, False, 16),
    LinkMedium.WIFI_MESH:      AmplifierProfile(LinkMedium.WIFI_MESH,      1380, 64,  6,  25, False, 10),
    LinkMedium.CELLULAR_5G:    AmplifierProfile(LinkMedium.CELLULAR_5G,    1340, 64, 10,  50, True,   6),
    LinkMedium.SATELLITE_LEO:  AmplifierProfile(LinkMedium.SATELLITE_LEO,  1320, 64, 14,  90, True,   8),
    LinkMedium.OFFLINE_LOCAL:  AmplifierProfile(LinkMedium.OFFLINE_LOCAL,     0,  0,  0,   0, False,  0),
}

AMP_SHM_OFFSET = 0x010
AMP_SHM_MAGIC  = 0x54505331
AMP_SHM_FMT    = "<IIIIII"
MIN_SHM_BYTES  = 64

def _read_linux_default_iface() -> str:
    try:
        with open("/proc/net/route", "r") as f:
            next(f, None)
            best_iface = ""
            best_metric = 1 << 30
            for line in f:
                cols = line.split()
                if len(cols) < 8:
                    continue
                iface, dest_hex, _, flags_hex, _, _, metric_str = cols[:7]
                flags = int(flags_hex, 16)
                if dest_hex == "00000000" and (flags & 0x3) == 0x3:
                    metric = int(metric_str)
                    if metric < best_metric:
                        best_metric = metric
                        best_iface = iface
            return best_iface
    except OSError:
        return ""

def _classify_linux_iface(iface: str) -> LinkMedium:
    if not iface:
        return LinkMedium.OFFLINE_LOCAL
    if iface.startswith(("wwan", "rmnet", "usb", "ppp")):
        return LinkMedium.CELLULAR_5G
    if iface.startswith(("wg", "tun", "starlink")):
        return LinkMedium.SATELLITE_LEO
    if iface.startswith("wl") or os.path.isdir(f"/sys/class/net/{iface}/wireless"):
        return LinkMedium.WIFI_MESH
    return LinkMedium.FIBER_ETHERNET

class UniversalLinkAmplifier:
    def __init__(self, shm_bus_path: str = "/dev/shm/tri_ps_bus"):
        self.shm_bus_path = shm_bus_path
        self.active_iface: str = ""
        self.physical_medium: LinkMedium = LinkMedium.FIBER_ETHERNET
        self.degraded_override: Optional[LinkMedium] = None
        self.manual_lock: bool = False
        self.locked_medium: LinkMedium = LinkMedium.FIBER_ETHERNET
        self.ewma_rtt_ms: float = 15.0
        self.ewma_jitter_ms: float = 2.0
        self.packet_loss_est: float = 0.0
        self.hook_invocations: int = 0
        self.multipath_sprays: int = 0
        self._shm_fd: Optional[int] = None
        self._shm_mmap: Optional[mmap.mmap] = None
        self._seq: int = 0

    @property
    def effective_medium(self) -> LinkMedium:
        if self.manual_lock:
            return self.locked_medium
        if self.physical_medium == LinkMedium.OFFLINE_LOCAL:
            return LinkMedium.OFFLINE_LOCAL
        if self.degraded_override is not None:
            return self.degraded_override
        return self.physical_medium

    def detect_active_interface(self) -> Tuple[str, LinkMedium]:
        iface = _read_linux_default_iface()
        self.active_iface = iface
        self.physical_medium = _classify_linux_iface(iface)
        return iface, self.effective_medium

    def record_network_rtt(self, sample_rtt_ms: float, lost: bool = False):
        diff = abs(sample_rtt_ms - self.ewma_rtt_ms)
        self.ewma_jitter_ms = (0.75 * self.ewma_jitter_ms) + (0.25 * diff)
        self.ewma_rtt_ms = (0.80 * self.ewma_rtt_ms) + (0.20 * sample_rtt_ms)
        self.packet_loss_est = (0.85 * self.packet_loss_est) + (0.15 * (1.0 if lost else 0.0))
        if self.physical_medium == LinkMedium.OFFLINE_LOCAL:
            return
        if self.ewma_rtt_ms > 35.0 or self.ewma_jitter_ms > 12.0:
            self.degraded_override = LinkMedium.SATELLITE_LEO
        elif self.ewma_rtt_ms < 25.0 and self.ewma_jitter_ms < 6.0:
            self.degraded_override = None

    def current_profile(self) -> AmplifierProfile:
        return LINK_PROFILES[self.effective_medium]

    def _ensure_shm_mapped(self) -> Optional[mmap.mmap]:
        if self._shm_mmap is not None:
            return self._shm_mmap
        if not os.path.exists(self.shm_bus_path):
            return None
        fd = os.open(self.shm_bus_path, os.O_RDWR)
        try:
            st = os.fstat(fd)
            if st.st_size < MIN_SHM_BYTES:
                os.close(fd)
                return None
            self._shm_fd = fd
            self._shm_mmap = mmap.mmap(fd, st.st_size)
            return self._shm_mmap
        except Exception:
            os.close(fd)
            return None

    def sync_to_shared_bus(self):
        """3-step cross-process commit (odd seq -> payload -> even seq) under fcntl.flock."""
        bus = self._ensure_shm_mapped()
        if bus is None or self._shm_fd is None:
            return
        prof = self.current_profile()
        fcntl.flock(self._shm_fd, fcntl.LOCK_EX)
        try:
            # 1. Publish odd sequence (write in progress)
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            struct.pack_into("<II", bus, AMP_SHM_OFFSET, AMP_SHM_MAGIC, self._seq)
            # 2. Write payload fields before publishing even sequence
            struct.pack_into(
                "<IIII",
                bus,
                AMP_SHM_OFFSET + 8,
                int(self.effective_medium),
                prof.recommended_prefetch_pages,
                int(self.ewma_rtt_ms * 1000.0),
                int(self.ewma_jitter_ms * 1000.0),
            )
            # 3. Publish even sequence (consistent snapshot)
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            struct.pack_into("<I", bus, AMP_SHM_OFFSET + 4, self._seq)
        finally:
            fcntl.flock(self._shm_fd, fcntl.LOCK_UN)

    def read_from_shared_bus(self) -> Optional[Dict[str, Any]]:
        """Cross-process reader matching sync_to_shared_bus(): LOCK_SH + even-seq check."""
        bus = self._ensure_shm_mapped()
        if bus is None or self._shm_fd is None:
            return None
        fcntl.flock(self._shm_fd, fcntl.LOCK_SH)
        try:
            magic, seq1, med_id, prefetch, rtt_us, jitter_us = struct.unpack_from(
                AMP_SHM_FMT, bus, AMP_SHM_OFFSET
            )
            seq2 = struct.unpack_from("<I", bus, AMP_SHM_OFFSET + 4)[0]
            if magic != AMP_SHM_MAGIC or (seq1 & 1) != 0 or seq1 != seq2:
                return None
            return {
                "seq": seq1,
                "medium": LinkMedium(med_id).name,
                "prefetch_pages": prefetch,
                "ewma_rtt_ms": rtt_us / 1000.0,
                "ewma_jitter_ms": jitter_us / 1000.0,
            }
        finally:
            fcntl.flock(self._shm_fd, fcntl.LOCK_UN)

    def close(self):
        if self._shm_mmap is not None:
            self._shm_mmap.close()
            self._shm_mmap = None
        if self._shm_fd is not None:
            os.close(self._shm_fd)
            self._shm_fd = None

    def hook_network_call(self, idempotent: bool = False):
        """
        Decorator strictly for network transport I/O (never LLM compute).
        Only hedges calls explicitly marked `idempotent=True`, and ignores failed hedges
        if the primary request is still healthy.
        """
        def decorator(fn: Callable):
            @wraps(fn)
            async def async_wrapper(*args, **kwargs):
                self.hook_invocations += 1
                self.detect_active_interface()
                prof = self.current_profile()
                self.sync_to_shared_bus()

                t0 = time.perf_counter()
                try:
                    if idempotent and prof.multipath_spray:
                        self.multipath_sprays += 1
                        primary = asyncio.create_task(fn(*args, **kwargs))
                        done, _ = await asyncio.wait({primary}, timeout=0.018)
                        if done:
                            res = next(iter(done)).result()
                        else:
                            hedged = asyncio.create_task(fn(*args, **kwargs))
                            pending = {primary, hedged}
                            succeeded = False
                            res = None
                            last_exc: Optional[BaseException] = None

                            while pending and not succeeded:
                                done_set, pending = await asyncio.wait(
                                    pending, return_when=asyncio.FIRST_COMPLETED
                                )
                                for finished in done_set:
                                    exc = finished.exception()
                                    if exc is None:
                                        res = finished.result()
                                        succeeded = True
                                        for p in pending:
                                            p.cancel()
                                        break
                                    last_exc = exc

                            if not succeeded and last_exc is not None:
                                raise last_exc
                    else:
                        res = await fn(*args, **kwargs)

                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    self.record_network_rtt(rtt_ms, lost=False)
                    return res
                except (OSError, asyncio.TimeoutError):
                    self.record_network_rtt(250.0, lost=True)
                    raise

            return async_wrapper
        return decorator
