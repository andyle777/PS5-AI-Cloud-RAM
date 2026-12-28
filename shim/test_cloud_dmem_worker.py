# test_cloud_dmem_worker.py — end-to-end worker-thread benchmark
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   CANNOT RUN on this VM: CloudDMEMBridge construction raises OSError
#   EPERM at arena registration (vm.unprivileged_userfaultfd=0, no
#   CAP_SYS_PTRACE — proven). The draft's own run instructions name
#   the same sysctl gate. On a host with the sysctl on, the suite is
#   coherent — with one expected outcome the draft does not predict:
#   at its default 8% simulated drop, the checksum assertion in
#   run_tensor_access_workload is expected to FAIL on codec-corrupted
#   pages (in-process evidence: 18 of 20 pages corrupt at 8%; see
#   cloud_dmem_streamer.py header). The benchmark is, in effect, the
#   codec's executioner — which makes it a good test once the
#   GF(256) Reed-Solomon fix lands.
#   Telemetry caveat: repeat visits in the trace (10 -> 42 -> 99 x3)
#   read pages already populated in the arena — no fault fires, so
#   they count as neither hits nor misses. The reported hit rate
#   reflects first touches only.
import asyncio
import ctypes
import mmap
import threading
import time
from typing import List, Tuple
import numpy as np

from cloud_dmem_streamer import PAGE_SIZE, AIPagePrefetcher, CloudDMEMClientProtocol
from ps5_uffd_bridge import CloudDMEMBridge
from cloud_dmem_server import CloudWeightBackingStore, CloudDMEMServerProtocol


def run_tensor_access_workload(
    arena_base: int,
    access_sequence: List[int],
    inter_step_sleep_ms: float = 8.0,
) -> List[Tuple[int, float, float]]:
    results: List[Tuple[int, float, float]] = []

    for page_id in access_sequence:
        page_addr = arena_base + (page_id * PAGE_SIZE)

        t0 = time.perf_counter()
        buf = (ctypes.c_float * (PAGE_SIZE // 4)).from_address(page_addr)
        first_val = float(buf[0])
        checksum = float(buf[0] + buf[1023] + buf[16383])
        stall_ms = (time.perf_counter() - t0) * 1000.0

        expected_rng = np.random.default_rng(0xA1C10D + page_id)
        expected_vec = expected_rng.standard_normal(PAGE_SIZE // 4, dtype=np.float32)
        expected_sum = float(expected_vec[0] + expected_vec[1023] + expected_vec[16383])

        if not np.isclose(checksum, expected_sum, atol=1e-5):
            raise AssertionError(
                f"Data corruption on page {page_id}: got {checksum:.6f}, expected {expected_sum:.6f}"
            )

        results.append((page_id, stall_ms, first_val))

        if inter_step_sleep_ms > 0.0:
            time.sleep(inter_step_sleep_ms / 1000.0)

    return results


async def run_end_to_end_benchmark(
    simulated_drop_rate: float = 0.08,
    pacing_us: int = 40,
):
    loop = asyncio.get_running_loop()
    port = 9555
    arena_pages = 256
    arena_size = arena_pages * PAGE_SIZE

    store = CloudWeightBackingStore()
    srv_transport, srv_proto = await loop.create_datagram_endpoint(
        lambda: CloudDMEMServerProtocol(
            store=store,
            pacing_us=pacing_us,
            simulated_drop_rate=simulated_drop_rate,
        ),
        local_addr=("127.0.0.1", port),
    )

    arena_mmap = mmap.mmap(-1, arena_size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    arena_base = ctypes.addressof(ctypes.c_char.from_buffer(arena_mmap))

    prefetcher = AIPagePrefetcher(lookahead_depth=6, max_cache_pages=128)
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

    workload_trace = (
        list(range(0, 16))
        + [10, 42, 99] * 3
        + list(range(16, 28))
    )

    print(f"Running {len(workload_trace)} x 64 KiB DMEM page accesses (Starlink SimDrop={simulated_drop_rate*100:.0f}%)...")

    timings = await loop.run_in_executor(
        None,
        run_tensor_access_workload,
        arena_base,
        workload_trace,
        10.0,
    )

    cold_latencies = [ms for _, ms, _ in timings if ms >= 0.5]
    warm_latencies = [ms for _, ms, _ in timings if ms < 0.5]

    total = prefetcher.cache_hits + prefetcher.cache_misses
    hit_rate = (prefetcher.cache_hits / total) * 100.0 if total else 0.0

    print("\n=== PS5 Cloud DMEM Benchmark Summary ===")
    print(f"Total 64 KiB Pages Hydrated : {len(timings)} (Bit-exact checksum verified)")
    print(f"AI Prefetch Hit Rate        : {hit_rate:.1f}% (Hits={prefetcher.cache_hits}, Cold Misses={prefetcher.cache_misses})")
    print(f"FEC Packet Loss Recoveries  : {prefetcher.fec_recoveries} pages saved from {srv_proto.packets_dropped_sim} dropped shards")
    if cold_latencies:
        print(f"Avg Cold Miss Fault Stall   : {np.mean(cold_latencies):.2f} ms")
    if warm_latencies:
        print(f"Avg Prefetch Hit Fault Stall: {np.mean(warm_latencies):.4f} ms (~{np.mean(warm_latencies)*1000:.1f} µs)")

    bridge.detach_from_loop(loop)
    cli_transport.close()
    srv_transport.close()
    store.close()
    arena_mmap.close()


if __name__ == "__main__":
    asyncio.run(run_end_to_end_benchmark())
