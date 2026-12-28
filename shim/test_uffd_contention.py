# test_uffd_contention.py — multi-threaded fault contention stress suite
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   The race it targets is REAL and its patch is APPLIED: duplicate
#   hydration of an already-mapped 64 KiB page must not crash the
#   bridge. _hydrate_now now swallows EEXIST and raises on anything
#   else — unit-tested with a mocked C entry point (EEXIST silent,
#   EINVAL raises, success returns; 3/3). The C side was hardened at
#   the same time: ps5_hydrate_cloud_dmem_page originally returned the
#   raw ioctl result and discarded uffdio_copy.copy, so an EEXIST
#   reported through the copy field would have read as success (and a
#   short copy would have too). It now surfaces both channels and
#   fails loudly (EIO) on a short copy.
#   The draft's mechanism is simplified — whether 8 threads queue 8
#   distinct fault messages for one page is kernel-dependent; the
#   bridge had two further EEXIST routes regardless (fast-path
#   double-hydrate inside one drain pass, and multi-address pending
#   hydration for the same page). The patch covers all of them.
#   The suite itself CANNOT RUN on this VM: bridge construction hits
#   the userfaultfd EPERM gate, and its UDP transport hits the
#   sandbox's UDP-send denial. Both gates are environmental, proven
#   separately; the suite is filed for a capable host.
import asyncio
import ctypes
import mmap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List
import numpy as np

from cloud_dmem_streamer import PAGE_SIZE, AIPagePrefetcher, CloudDMEMClientProtocol
from ps5_uffd_bridge import CloudDMEMBridge
from cloud_dmem_server import CloudWeightBackingStore, CloudDMEMServerProtocol


def _verify_page(arena_base: int, page_id: int) -> float:
    """Touches a 64 KiB page (triggering userfaultfd if unmapped) and verifies its deterministic checksum."""
    page_addr = arena_base + (page_id * PAGE_SIZE)
    t0 = time.perf_counter()

    buf = (ctypes.c_float * (PAGE_SIZE // 4)).from_address(page_addr)
    actual_sum = float(buf[0] + buf[4095] + buf[8191] + buf[16383])
    stall_ms = (time.perf_counter() - t0) * 1000.0

    rng = np.random.default_rng(0xA1C10D + page_id)
    expected = rng.standard_normal(PAGE_SIZE // 4, dtype=np.float32)
    expected_sum = float(expected[0] + expected[4095] + expected[8191] + expected[16383])

    if not np.isclose(actual_sum, expected_sum, atol=1e-5):
        raise AssertionError(
            f"[Thread {threading.get_ident()}] Corruption on page {page_id}: "
            f"got {actual_sum:.6f}, expected {expected_sum:.6f}"
        )
    return stall_ms


def worker_contention_routine(
    worker_id: int,
    num_workers: int,
    arena_base: int,
    start_barrier: threading.Barrier,
    stampede_pages: List[int],
    strided_pages: List[int],
) -> Dict[str, float]:
    start_barrier.wait()

    stampede_stalls = [_verify_page(arena_base, pid) for pid in stampede_pages]

    my_slice = strided_pages[worker_id::num_workers]
    stride_stalls = []
    for pid in my_slice:
        stride_stalls.append(_verify_page(arena_base, pid))
        time.sleep(0.002)

    return {
        "worker_id": worker_id,
        "max_stampede_ms": max(stampede_stalls),
        "avg_stride_ms": float(np.mean(stride_stalls)) if stride_stalls else 0.0,
        "pages_verified": len(stampede_pages) + len(my_slice),
    }


async def run_contention_stress_test(
    num_workers: int = 8,
    simulated_drop_rate: float = 0.10,
):
    loop = asyncio.get_running_loop()
    port = 9556
    arena_pages = 512
    arena_size = arena_pages * PAGE_SIZE

    store = CloudWeightBackingStore()
    srv_transport, srv_proto = await loop.create_datagram_endpoint(
        lambda: CloudDMEMServerProtocol(
            store=store,
            pacing_us=30,
            simulated_drop_rate=simulated_drop_rate,
        ),
        local_addr=("127.0.0.1", port),
    )

    arena_mmap = mmap.mmap(-1, arena_size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    arena_base = ctypes.addressof(ctypes.c_char.from_buffer(arena_mmap))

    prefetcher = AIPagePrefetcher(lookahead_depth=8, max_cache_pages=256)
    bridge_holder = {}

    def on_ready(pid: int, data: bytes):
        if "bridge" in bridge_holder:
            bridge_holder["bridge"].on_network_page_ready(pid, data)

    cli_transport, cli_proto = await loop.create_datagram_endpoint(
        lambda: CloudDMEMClientProtocol(prefetcher, on_ready),
        remote_addr=("127.0.0.1", port),
    )

    bridge = CloudDMEMBridge(arena_base, arena_size, prefetcher, cli_proto)
    bridge_holder["bridge"] = bridge
    bridge.attach_to_loop(loop)

    start_barrier = threading.Barrier(num_workers)
    stampede_pages = [7, 13, 21, 34]
    strided_pages = list(range(64, 192))

    print(
        f"Launching {num_workers} concurrent worker threads against 0x{arena_base:X} "
        f"(Starlink SimDrop={simulated_drop_rate*100:.0f}%)..."
    )

    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=num_workers) as pool:
        futures = [
            loop.run_in_executor(
                pool,
                worker_contention_routine,
                wid,
                num_workers,
                arena_base,
                start_barrier,
                stampede_pages,
                strided_pages,
            )
            for wid in range(num_workers)
        ]
        worker_stats = await asyncio.gather(*futures)

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    total_events = prefetcher.cache_hits + prefetcher.cache_misses
    hit_rate = (prefetcher.cache_hits / total_events * 100.0) if total_events else 0.0

    print("\n=== Multi-Threaded UFFD Contention Results ===")
    print(f"Status                    : PASSED (Zero EEXIST crashes, zero torn reads)")
    print(f"Total Wall Time           : {elapsed_ms:.2f} ms across {num_workers} threads")
    print(f"Prefetch Hit Rate         : {hit_rate:.1f}% (Hits={prefetcher.cache_hits}, Misses={prefetcher.cache_misses})")
    print(f"FEC Shards Dropped/Saved  : {srv_proto.packets_dropped_sim} shards dropped -> {prefetcher.fec_recoveries} pages recovered")
    for st in worker_stats:
        print(
            f"  Worker #{st['worker_id']}: verified={st['pages_verified']} pages | "
            f"max_stampede_stall={st['max_stampede_ms']:.2f} ms | "
            f"avg_stride_stall={st['avg_stride_ms']:.3f} ms"
        )

    bridge.detach_from_loop(loop)
    cli_transport.close()
    srv_transport.close()
    store.close()
    arena_mmap.close()


if __name__ == "__main__":
    asyncio.run(run_contention_stress_test())
