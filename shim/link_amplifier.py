# link_amplifier.py — transport-agnostic Link Amplifier & hook engine
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   VERIFIED LIVE on this VM: detect_active_interface runs against
#   the real routing table (host0 -> FIBER_ETHERNET, profile payload
#   1420 B / 4 parity / 16 pages). EWMA estimator behaves as coded.
#   HEADLINE — BUS SLOT COLLISION: sync_to_shared_bus writes the
#   profile's recommended_prefetch_pages at bus offset 0x00C, the
#   SAME slot the token-dispatch wiring publishes to (gateway tool
#   writes mode@0x008 + pages@0x00C; the watchdog consumes 0x00C).
#   Two independent writers, one slot, no arbitration: whichever
#   runs last wins, so the selector's adaptive depth and the
#   amplifier's static per-medium depth silently overwrite each
#   other. The medium ID at 0x010 is new and uncontested. Needs an
#   arbitration rule before both run live (e.g. watchdog takes
#   min(selector, amplifier), or the amplifier moves to its own
#   slot) — recorded, not silently resolved here.
#   FURTHER FINDINGS:
#   1. One-way medium ratchet (verified): 6 congested samples
#      (60 ms) promote FIBER -> SATELLITE (EWMA 48.2 ms, jitter
#      19.3 ms); 10 fast samples (10 ms) bring EWMA back to 14.1 ms
#      but record_rtt_sample NEVER demotes — only a fresh
#      detect_active_interface (iface-name path) restores FIBER.
#      Congestion is not a medium: a loaded fiber line reads as a
#      satellite link until the next route probe.
#   2. detect's own RTT rule (ewma > 28 ms -> SATELLITE regardless
#      of interface name) has the same conflation built in.
#   3. Hedged execution hazard: hook_agent_call with
#      critical_control=True on spray profiles invokes the wrapped
#      callable TWICE after 18 ms and cancels the loser. Safe for
#      idempotent reads (page fetches); for a non-idempotent agent
#      call, the cancelled task may already have produced its side
#      effect — the hook must not wrap effectful calls blindly.
#   4. Profile table drift: the draft's prose table lists MTUs
#      1450/1400/1360/1350 B; the code ships 1420/1380/1340/1320 B
#      (~30 B under, plausibly header allowance, undocumented).
#   5. sync_to_shared_bus mmaps the full 16 MiB bus per call and
#      never unmaps before close on the exception path — minor.
import asyncio
import mmap
import os
import re
import socket
import struct
import subprocess
import time
from dataclasses import dataclass
from enum import IntEnum
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple

class LinkMedium(IntEnum):
    FIBER_ETHERNET = 0
    WIFI_MESH      = 1
    CELLULAR_5G    = 2
    SATELLITE_LEO  = 3
    OFFLINE_LOCAL  = 4

@dataclass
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

class UniversalLinkAmplifier:
    def __init__(self, shm_bus_path: str = "/dev/shm/tri_ps_bus"):
        self.shm_bus_path = shm_bus_path
        self.active_medium: LinkMedium = LinkMedium.FIBER_ETHERNET
        self.ewma_rtt_ms: float = 15.0
        self.ewma_jitter_ms: float = 2.0
        self.packet_loss_est: float = 0.0
        self.hook_invocations: int = 0
        self.multipath_sprays: int = 0

    def detect_active_interface(self) -> Tuple[str, LinkMedium]:
        try:
            res = subprocess.run(
                ["ip", "-o", "route", "get", "1.1.1.1"],
                capture_output=True, text=True, timeout=1.5, check=False
            )
            if res.returncode != 0 or not res.stdout:
                self.active_medium = LinkMedium.OFFLINE_LOCAL
                return "none", self.active_medium
            m = re.search(r"\bdev\s+(\S+)", res.stdout)
            iface = m.group(1) if m else "unknown"
            if iface.startswith(("wwan", "rmnet", "usb", "ppp")):
                self.active_medium = LinkMedium.CELLULAR_5G
            elif iface.startswith(("wg", "tun", "starlink")) or self.ewma_rtt_ms > 28.0:
                self.active_medium = LinkMedium.SATELLITE_LEO
            elif iface.startswith("wl"):
                self.active_medium = LinkMedium.WIFI_MESH
            else:
                self.active_medium = LinkMedium.FIBER_ETHERNET
            return iface, self.active_medium
        except Exception:
            self.active_medium = LinkMedium.OFFLINE_LOCAL
            return "error", self.active_medium

    def record_rtt_sample(self, sample_rtt_ms: float, lost: bool = False):
        diff = abs(sample_rtt_ms - self.ewma_rtt_ms)
        self.ewma_jitter_ms = (0.75 * self.ewma_jitter_ms) + (0.25 * diff)
        self.ewma_rtt_ms = (0.80 * self.ewma_rtt_ms) + (0.20 * sample_rtt_ms)
        self.packet_loss_est = (0.85 * self.packet_loss_est) + (0.15 * (1.0 if lost else 0.0))
        if self.ewma_rtt_ms > 35.0 or self.ewma_jitter_ms > 12.0:
            if self.active_medium in (LinkMedium.FIBER_ETHERNET, LinkMedium.WIFI_MESH):
                self.active_medium = LinkMedium.SATELLITE_LEO

    def current_profile(self) -> AmplifierProfile:
        return LINK_PROFILES[self.active_medium]

    def sync_to_shared_bus(self):
        """Publishes amplified prefetch depth & medium ID into /dev/shm/tri_ps_bus for all agents."""
        if not os.path.exists(self.shm_bus_path):
            return
        prof = self.current_profile()
        fd = os.open(self.shm_bus_path, os.O_RDWR)
        try:
            bus = mmap.mmap(fd, 16 * 1024 * 1024)
            # Offset 0x00C = recommended_dmem_prefetch_pages, Offset 0x010 = active LinkMedium ID
            struct.pack_into("<II", bus, 0x00C, prof.recommended_prefetch_pages, int(self.active_medium))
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
                        done, pending = await asyncio.wait({primary}, timeout=0.018)
                        if done:
                            res = next(iter(done)).result()
                        else:
                            hedged = asyncio.create_task(fn(*args, **kwargs))
                            done2, pending2 = await asyncio.wait({primary, hedged}, return_when=asyncio.FIRST_COMPLETED)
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
