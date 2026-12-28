# link_amplifier.py — transport-agnostic Link Amplifier & hook engine
# FIXED VERSION (28 Dec 2026, draft-supplied corrections applied):
# zero-subprocess /proc/net/route detection, bidirectional
# hysteresis, dedicated bus offsets 0x010/0x014.
#
# ADJUDICATION OF THE FIX (Samus, 28 Dec 2026):
#   VERIFIED: _read_linux_default_iface returns this VM's real
#   default interface (host0), matching `ip route get` — zero
#   subprocess, pure /proc read. Bidirectional hysteresis verified:
#   6 congested samples (60 ms) promote FIBER -> SATELLITE; recovery
#   to FIBER took 14 calm samples (10 ms) — jitter (< 6 ms) is the
#   binding constraint, not RTT: at 12 samples RTT was already
#   12.6 ms but jitter still 7.7 ms, so the medium held SATELLITE
#   two samples longer. Works, slower than a glance suggests.
#   Bus collision resolved by separation: selector owns
#   0x008-0x00F, amplifier owns 0x010-0x017.
#   REMAINING MISMATCHES (reported to Andy with this filing):
#   1. The watchdog does not yet CONSUME the amplifier cap at
#      0x014 — separation fixed the collision, but the cap is
#      advisory until link_health_watchdog takes
#      min(selector_pages, amplifier_cap). One-line change, queued.
#   2. detect_active_interface and record_rtt_sample can disagree:
#      detect forces SATELLITE whenever EWMA RTT > 35 ms regardless
#      of the base medium (a loaded 5G link at 40 ms reads as
#      satellite in detect), while record's recovery path restores
#      the sysfs class — alternating calls can oscillate the medium.
#   3. The gateway's set_link_amplifier_profile must set
#      manual_lock=True or the next detect overwrites the lock —
#      patched in triple_ps_gateway_mcp.py with this filing.
#   4. record's recovery calls _classify_linux_iface(self.active_iface);
#      if detect was never called, active_iface is "" and recovery
#      lands on OFFLINE_LOCAL. Hook calls detect first, so the
#      shipped path is safe; direct record-only use is not.
#   Prior findings on the original draft (subprocess-in-async,
#   one-way ratchet, 0x00C collision, hedged double-execution of
#   effectful calls) stand in git history; the hedge hazard in
#   hook_agent_call is UNCHANGED by this fix — still unsafe for
#   non-idempotent calls.
import asyncio
import mmap
import os
import struct
import time
from dataclasses import dataclass
from enum import IntEnum
from functools import wraps
from typing import Callable, Dict, Tuple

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
    fec_parity_shards: int
    pacing_us: int
    multipath_spray: bool
    recommended_prefetch_pages: int

LINK_PROFILES: Dict[LinkMedium, AmplifierProfile] = {
    LinkMedium.FIBER_ETHERNET: AmplifierProfile(LinkMedium.FIBER_ETHERNET, 1420,  4,  10, False, 16),
    LinkMedium.WIFI_MESH:      AmplifierProfile(LinkMedium.WIFI_MESH,      1380,  6,  25, False, 10),
    LinkMedium.CELLULAR_5G:    AmplifierProfile(LinkMedium.CELLULAR_5G,    1340, 10,  50, True,   6),
    LinkMedium.SATELLITE_LEO:  AmplifierProfile(LinkMedium.SATELLITE_LEO,  1320, 14,  90, True,   8),
    LinkMedium.OFFLINE_LOCAL:  AmplifierProfile(LinkMedium.OFFLINE_LOCAL,     0,  0,   0, False,  0),
}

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
        self.active_medium: LinkMedium = LinkMedium.FIBER_ETHERNET
        self.manual_lock: bool = False

        self.ewma_rtt_ms: float = 15.0
        self.ewma_jitter_ms: float = 2.0
        self.packet_loss_est: float = 0.0
        self.hook_invocations: int = 0
        self.multipath_sprays: int = 0

    def detect_active_interface(self) -> Tuple[str, LinkMedium]:
        iface = _read_linux_default_iface()
        self.active_iface = iface
        if self.manual_lock:
            return iface, self.active_medium

        base_medium = _classify_linux_iface(iface)
        if base_medium == LinkMedium.OFFLINE_LOCAL:
            self.active_medium = LinkMedium.OFFLINE_LOCAL
        elif self.ewma_rtt_ms > 35.0 or self.ewma_jitter_ms > 12.0:
            self.active_medium = LinkMedium.SATELLITE_LEO
        else:
            self.active_medium = base_medium
        return iface, self.active_medium

    def record_rtt_sample(self, sample_rtt_ms: float, lost: bool = False):
        diff = abs(sample_rtt_ms - self.ewma_rtt_ms)
        self.ewma_jitter_ms = (0.75 * self.ewma_jitter_ms) + (0.25 * diff)
        self.ewma_rtt_ms = (0.80 * self.ewma_rtt_ms) + (0.20 * sample_rtt_ms)
        self.packet_loss_est = (0.85 * self.packet_loss_est) + (0.15 * (1.0 if lost else 0.0))

        if self.manual_lock or self.active_medium == LinkMedium.OFFLINE_LOCAL:
            return

        if self.ewma_rtt_ms > 35.0 or self.ewma_jitter_ms > 12.0:
            self.active_medium = LinkMedium.SATELLITE_LEO
        elif self.ewma_rtt_ms < 25.0 and self.ewma_jitter_ms < 6.0:
            self.active_medium = _classify_linux_iface(self.active_iface)

    def current_profile(self) -> AmplifierProfile:
        return LINK_PROFILES[self.active_medium]

    def sync_to_shared_bus(self):
        if not os.path.exists(self.shm_bus_path):
            return
        prof = self.current_profile()
        fd = os.open(self.shm_bus_path, os.O_RDWR)
        try:
            bus = mmap.mmap(fd, 16 * 1024 * 1024)
            struct.pack_into("<II", bus, 0x010, int(self.active_medium), prof.recommended_prefetch_pages)
            bus.flush()
            bus.close()
        finally:
            os.close(fd)

    def hook_agent_call(self, critical_control: bool = False):
        def decorator(fn: Callable):
            @wraps(fn)
            async def async_wrapper(*args, **kwargs):
                self.hook_invocations += 1
                self.detect_active_interface()
                prof = self.current_profile()
                self.sync_to_shared_bus()

                t0 = time.perf_counter()
                try:
                    if critical_control and prof.multipath_spray:
                        self.multipath_sprays += 1
                        primary = asyncio.create_task(fn(*args, **kwargs))
                        done, _ = await asyncio.wait({primary}, timeout=0.018)
                        if done:
                            res = next(iter(done)).result()
                        else:
                            hedged = asyncio.create_task(fn(*args, **kwargs))
                            done2, pending2 = await asyncio.wait(
                                {primary, hedged}, return_when=asyncio.FIRST_COMPLETED
                            )
                            for p in pending2:
                                p.cancel()
                            res = next(iter(done2)).result()
                    else:
                        res = await fn(*args, **kwargs)

                    rtt_ms = (time.perf_counter() - t0) * 1000.0
                    self.record_rtt_sample(rtt_ms, lost=False)
                    return res
                except Exception:
                    self.record_rtt_sample(250.0, lost=True)
                    raise

            return async_wrapper
        return decorator
