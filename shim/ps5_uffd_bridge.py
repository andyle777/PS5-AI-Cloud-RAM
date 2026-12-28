# ps5_uffd_bridge.py — ctypes + asyncio bridge: streamer/prefetcher <-> uffd arena
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied (the draft's
# own kernel caveats are preserved at the bottom of this header's
# subject file in the design record; the two that matter operationally:
# never touch the arena from the event-loop thread, and unprivileged
# userfaultfd is sysctl-gated on Ubuntu/Debian >= 5.11).
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   VERIFIED: libps5_cloud_dmem.so builds clean (-fPIC -shared -Wall)
#   and exports all three entry points. ps5_poll_uffd_fault was tested
#   against crafted struct uffd_msg buffers fed through a pipe:
#   PAGEFAULT event parses, address masked to 64 KiB exactly
#   (0x7F123456789A -> 0x7F1234560000); empty nonblocking fd returns 0
#   (EAGAIN path); non-fault event returns -1. The bridge module
#   imports, binds its ctypes signatures, and construction reaches the
#   registration syscall — where this VM stops it with EPERM
#   (vm.unprivileged_userfaultfd=0, no CAP_SYS_PTRACE). The live fault
#   loop is therefore environment-gated here, not code-blocked; the
#   draft's own sysctl caveat names the same gate.
#   FLAGGED 1 (alignment): run_cloud_dmem_runtime's anonymous mmap is
#   only guaranteed page-aligned by the kernel, but the C shim's guard
#   requires a 64 KiB-aligned base. Large mmaps are >=2 MiB-aligned in
#   practice, not by contract — the entrypoint should over-map and
#   trim (the C shim's own trick) to make it a guarantee.
#   FLAGGED 2 (the fence, still standing): this bridge wires the
#   streamer protocol directly into UFFDIO_COPY. The streamer's FEC
#   codec is proven to return silently wrong pages at 2+ data-shard
#   loss, and the packet header's crc/seq field is a truncated
#   timestamp that nothing validates — the hydrate path has NO
#   integrity check. Do not run this live until (a) the codec is true
#   GF(256) Reed-Solomon and (b) a real per-page CRC is verified
#   before any page is hydrated. A memory system that hydrates
#   corrupt pages is worse than one that stalls.
import asyncio
import ctypes
import errno
import mmap
import os
from typing import Dict, Set

from cloud_dmem_streamer import (
    PAGE_SIZE,
    AIPagePrefetcher,
    CloudDMEMClientProtocol,
)

# ============================================================================
# 1. Load libps5_cloud_dmem.so & Bind Exact C Signatures
# ============================================================================
_LIB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libps5_cloud_dmem.so")
_lib = ctypes.CDLL(_LIB_PATH, use_errno=True)

_lib.ps5_register_cloud_dmem_arena.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
_lib.ps5_register_cloud_dmem_arena.restype = ctypes.c_int

_lib.ps5_poll_uffd_fault.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint64)]
_lib.ps5_poll_uffd_fault.restype = ctypes.c_int

_lib.ps5_hydrate_cloud_dmem_page.argtypes = [
    ctypes.c_int,
    ctypes.c_uint64,
    ctypes.c_char_p,
]
_lib.ps5_hydrate_cloud_dmem_page.restype = ctypes.c_int


# ============================================================================
# 2. Async UFFD <-> AI Prefetcher <-> FEC Socket Bridge
# ============================================================================
class CloudDMEMBridge:
    def __init__(
        self,
        arena_base: int,
        arena_size: int,
        prefetcher: AIPagePrefetcher,
        protocol: CloudDMEMClientProtocol,
    ):
        self.arena_base = arena_base
        self.arena_size = arena_size
        self.prefetcher = prefetcher
        self.protocol = protocol

        # Track threads stalled on cold misses awaiting network arrival
        self.pending_faults: Dict[int, Set[int]] = {}  # page_id -> set of fault_page_addrs

        self.uffd = _lib.ps5_register_cloud_dmem_arena(
            ctypes.c_void_p(arena_base),
            ctypes.c_size_t(arena_size),
        )
        if self.uffd < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"ps5_register_cloud_dmem_arena failed: {os.strerror(err)}")

    def attach_to_loop(self, loop: asyncio.AbstractEventLoop):
        """Registers uffd onto asyncio's epoll loop for microsecond fault dispatch."""
        loop.add_reader(self.uffd, self._on_uffd_readable)

    def detach_from_loop(self, loop: asyncio.AbstractEventLoop):
        loop.remove_reader(self.uffd)
        os.close(self.uffd)

    def _hydrate_now(self, fault_page_addr: int, page_bytes: bytes):
        rc = _lib.ps5_hydrate_cloud_dmem_page(
            self.uffd,
            ctypes.c_uint64(fault_page_addr),
            page_bytes,
        )
        if rc < 0:
            err = ctypes.get_errno()
            # EEXIST: a concurrent fault on the same 64 KiB page already
            # hydrated it (multi-threaded contention patch, 28 Dec 2026 —
            # the C shim now surfaces EEXIST from either the ioctl errno
            # or the uffdio_copy.copy field; see ps5_cloud_dmem.c).
            if err == errno.EEXIST:
                return
            raise OSError(err, f"UFFDIO_COPY failed at 0x{fault_page_addr:X}: {os.strerror(err)}")

    def _on_uffd_readable(self):
        """Triggered immediately by epoll when a CPU/GPU thread touches an unmapped 64 KiB page."""
        fault_addr = ctypes.c_uint64(0)
        while True:
            status = _lib.ps5_poll_uffd_fault(self.uffd, ctypes.byref(fault_addr))
            if status == 0:
                break  # EAGAIN: all pending faults drained
            if status < 0:
                err = ctypes.get_errno()
                raise OSError(err, f"ps5_poll_uffd_fault error: {os.strerror(err)}")

            aligned_addr = fault_addr.value
            page_id = (aligned_addr - self.arena_base) >> 16  # 64 KiB page index

            # Always update AI Markov/Stride predictor on every fault
            predicted_pages = self.prefetcher.observe_and_predict(page_id)

            # FAST PATH: Page was already pre-staged by AI prefetcher -> zero Starlink/5G RTT!
            cached = self.prefetcher.page_cache.get(page_id)
            if cached is not None:
                self.prefetcher.cache_hits += 1
                self._hydrate_now(aligned_addr, cached)
                self.protocol.request_pages(predicted_pages)
                continue

            # COLD MISS PATH: Park fault address & request page_id + top predictions immediately
            self.prefetcher.cache_misses += 1
            self.pending_faults.setdefault(page_id, set()).add(aligned_addr)
            self.protocol.request_pages([page_id] + predicted_pages)

    def on_network_page_ready(self, page_id: int, page_bytes: bytes):
        """Callback wired into CloudDMEMClientProtocol when FEC reconstructs a 64 KiB page."""
        waiting_addrs = self.pending_faults.pop(page_id, None)
        if waiting_addrs:
            for addr in waiting_addrs:
                self._hydrate_now(addr, page_bytes)


# ============================================================================
# 3. End-to-End Integration Entrypoint
# ============================================================================
async def run_cloud_dmem_runtime(
    cloud_host: str = "127.0.0.1",
    cloud_port: int = 9555,
    arena_size: int = 64 * 1024 * 1024,  # 64 MiB (1,024 x 64 KiB pages)
):
    loop = asyncio.get_running_loop()

    # Allocate anonymous 64 KiB-aligned virtual arena (in production, pass alias_gpu from ps5_dmem_shim)
    arena_mmap = mmap.mmap(-1, arena_size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    arena_base = ctypes.addressof(ctypes.c_char.from_buffer(arena_mmap))

    prefetcher = AIPagePrefetcher(lookahead_depth=6, max_cache_pages=512)
    bridge_holder: Dict[str, CloudDMEMBridge] = {}

    def handle_page_arrival(page_id: int, page_bytes: bytes):
        if "bridge" in bridge_holder:
            bridge_holder["bridge"].on_network_page_ready(page_id, page_bytes)

    transport, protocol = await loop.create_datagram_endpoint(
        lambda: CloudDMEMClientProtocol(prefetcher, handle_page_arrival),
        remote_addr=(cloud_host, cloud_port),
    )

    bridge = CloudDMEMBridge(arena_base, arena_size, prefetcher, protocol)
    bridge_holder["bridge"] = bridge
    bridge.attach_to_loop(loop)

    print(f"[CloudDMEMBridge] Active at 0x{arena_base:X} ({arena_size // (1024*1024)} MiB) -> {cloud_host}:{cloud_port}")
    try:
        while True:
            await asyncio.sleep(5.0)
            total = prefetcher.cache_hits + prefetcher.cache_misses
            hit_pct = (prefetcher.cache_hits / total * 100.0) if total else 0.0
            print(
                f"[Telemetry] Prefetch Hit Rate: {hit_pct:.1f}% "
                f"(Hits={prefetcher.cache_hits}, Misses={prefetcher.cache_misses}, "
                f"FEC Recoveries={prefetcher.fec_recoveries})"
            )
    finally:
        bridge.detach_from_loop(loop)
        transport.close()
        arena_mmap.close()


if __name__ == "__main__":
    asyncio.run(run_cloud_dmem_runtime())
