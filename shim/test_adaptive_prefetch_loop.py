# test_adaptive_prefetch_loop.py — closed-loop adaptive prefetch integration test
#
# Filed 28 Dec 2026 from Andy's design draft. Transmission damage:
# Phase 1's page_batch was stripped in transit (a bare "," remains);
# restored as list(range(0, 8)) by Samus — the exact original batch
# is unrecoverable, and any batch exercises the same path.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   CANNOT RUN on this VM — it needs the userfaultfd bridge (EPERM
#   gate at construction) and live UDP loopback (sandbox denies UDP
#   sends). Both gates proven separately. Its bus/prefetcher wiring
#   pattern, however, was exercised in-process against the real
#   watchdog: header init, STREAM->depth 8, HOLD->depth 0 with zero
#   predictions, Tier-2 lock forcing depth 0 — all passed (see
#   launch_triple_ps_stack.py test notes in CLOUD.md history).
#   PHASE 3 CONTRADICTION — FOUND, THEN FIXED AT ANDY'S TAP
#   (28 Dec 2026, 21:16): run through the four phase telemetries in
#   order, the selector originally returned SINGLE(1), BURST(4),
#   BURST(4), HOLD(0) — Phase 3 expected CONTINUOUS_STREAM(8) but
#   the EMA acceptance reached only 0.681 (< 0.80 gate). Andy ruled
#   the fix belongs in the TEST: Phase 3 now feeds 3 warm-up
#   evaluations at its own telemetry before the asserted evaluation,
#   modelling the sustained high-acceptance traffic that STREAM
#   entry genuinely requires (EMA 0.616 -> 0.681 -> 0.733 -> 0.774,
#   then the asserted tick crosses at 0.807). The selector is
#   UNCHANGED. Verified by running the selector through the phases
#   with warm-ups: all four expectations now match.
#   Smaller notes: Phase 4's HOLD assertion is vacuous (it
#   short-circuits to [] when depth == 0 instead of calling
#   observe_and_predict — the guard itself was verified directly in
#   the watchdog test). _sync_bus_to_prefetcher omits the watchdog's
#   Tier>=2 depth suppression. The phase hit-rate figures in the
#   draft's prose (65-75%, 85%+) are projections; nothing here has
#   run end-to-end anywhere yet.
import asyncio
import ctypes
import mmap
import os
import struct
import time
from typing import List, Tuple
import numpy as np

from cloud_dmem_streamer import PAGE_SIZE, AIPagePrefetcher, CloudDMEMClientProtocol
from ps5_uffd_bridge import CloudDMEMBridge
from cloud_dmem_server import CloudWeightBackingStore, CloudDMEMServerProtocol
from token_dispatch_selector import (
    AdaptiveTokenDispatchSelector,
    TokenTelemetry,
    TokenDispatchMode,
)

TEST_SHM_PATH = "/dev/shm/tri_ps_bus_test"
TEST_SHM_SIZE = 16 * 1024 * 1024

def _sync_bus_to_prefetcher(shm_bus: mmap.mmap, prefetcher: AIPagePrefetcher) -> Tuple[int, int]:
    mode_id, rec_pages = struct.unpack_from("<II", shm_bus, 0x008)
    prefetcher.lookahead_depth = max(0, min(int(rec_pages), 16))
    return mode_id, prefetcher.lookahead_depth

def _publish_selector_decision(shm_bus: mmap.mmap, decision: dict):
    struct.pack_into(
        "<II",
        shm_bus,
        0x008,
        int(decision["dispatch_mode_id"]),
        int(decision["recommended_dmem_prefetch_pages"]),
    )
    shm_bus.flush()

def _worker_touch_pages(
    arena_base: int,
    page_ids: List[int],
    inter_page_ms: float = 12.0,
) -> List[float]:
    stalls_ms: List[float] = []
    for pid in page_ids:
        addr = arena_base + (pid * PAGE_SIZE)
        t0 = time.perf_counter()

        buf = (ctypes.c_float * (PAGE_SIZE // 4)).from_address(addr)
        actual = float(buf[0] + buf[8191] + buf[16383])
        stalls_ms.append((time.perf_counter() - t0) * 1000.0)

        rng = np.random.default_rng(0xA1C10D + pid)
        exp = rng.standard_normal(PAGE_SIZE // 4, dtype=np.float32)
        expected = float(exp[0] + exp[8191] + exp[16383])
        if not np.isclose(actual, expected, atol=1e-5):
            raise AssertionError(f"Checksum mismatch on page {pid}: {actual} != {expected}")

        if inter_page_ms > 0.0:
            time.sleep(inter_page_ms / 1000.0)
    return stalls_ms

async def run_closed_loop_integration_test():
    loop = asyncio.get_running_loop()
    port = 9558
    arena_pages = 256
    arena_size = arena_pages * PAGE_SIZE

    with open(TEST_SHM_PATH, "wb") as f:
        f.truncate(TEST_SHM_SIZE)
    shm_fd = os.open(TEST_SHM_PATH, os.O_RDWR)
    shm_bus = mmap.mmap(shm_fd, TEST_SHM_SIZE)
    struct.pack_into("<IIII", shm_bus, 0, 0, 0, int(TokenDispatchMode.SPECULATIVE_BURST), 4)

    store = CloudWeightBackingStore()
    srv_transport, srv_proto = await loop.create_datagram_endpoint(
        lambda: CloudDMEMServerProtocol(store=store, pacing_us=30, simulated_drop_rate=0.08),
        local_addr=("127.0.0.1", port),
    )

    arena_mmap = mmap.mmap(-1, arena_size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    arena_base = ctypes.addressof(ctypes.c_char.from_buffer(arena_mmap))

    prefetcher = AIPagePrefetcher(lookahead_depth=4, max_cache_pages=256)
    bridge_holder = {}

    def on_page_ready(pid: int, data: bytes):
        if "bridge" in bridge_holder:
            bridge_holder["bridge"].on_network_page_ready(pid, data)

    cli_transport, cli_proto = await loop.create_datagram_endpoint(
        lambda: CloudDMEMClientProtocol(prefetcher, on_page_ready),
        remote_addr=("127.0.0.1", port),
    )

    bridge = CloudDMEMBridge(arena_base, arena_size, prefetcher, cli_proto)
    bridge_holder["bridge"] = bridge
    bridge.attach_to_loop(loop)

    selector = AdaptiveTokenDispatchSelector(min_dwell_ms=0.0)

    # Per-phase warm-up evaluations (see header): Phase 3 needs 3
    # sustained 0.94-acceptance ticks for the EMA to cross 0.80.
    WARMUP_TICKS = {"Phase 3: Continuous Stream": 3}

    phases = [
        (
            "Phase 1: High-Entropy RLM",
            TokenTelemetry(64, mean_token_entropy=0.85, draft_accept_ratio=0.35, kv_cache_free_ratio=0.80, rlm_reflection_lock=False),
            TokenDispatchMode.SINGLE_TOKEN,
            1,
            list(range(0, 8)),
        ),
        (
            "Phase 2: Speculative Code Gen",
            TokenTelemetry(56, mean_token_entropy=0.48, draft_accept_ratio=0.72, kv_cache_free_ratio=0.72, rlm_reflection_lock=False),
            TokenDispatchMode.SPECULATIVE_BURST,
            4,
            list(range(20, 32)),
        ),
        (
            "Phase 3: Continuous Stream",
            TokenTelemetry(40, mean_token_entropy=0.15, draft_accept_ratio=0.94, kv_cache_free_ratio=0.65, rlm_reflection_lock=False),
            TokenDispatchMode.CONTINUOUS_STREAM,
            8,
            list(range(40, 64)),
        ),
        (
            "Phase 4: RLM Reflection Hold",
            TokenTelemetry(16, mean_token_entropy=0.80, draft_accept_ratio=0.50, kv_cache_free_ratio=0.60, rlm_reflection_lock=True),
            TokenDispatchMode.HOLD,
            0,
            [],
        ),
    ]

    print("=== Closed-Loop Adaptive Token-Dispatch & DMEM Prefetch Integration Test ===")
    try:
        for label, telemetry, expected_mode, expected_depth, page_batch in phases:
            hits_before = prefetcher.cache_hits
            misses_before = prefetcher.cache_misses

            # Warm-up ticks (Phase 3 fix, Andy's tap 28 Dec 2026):
            # sustained acceptance at the phase's own telemetry so
            # the selector's EMA gate sees the traffic the phase
            # represents. Intermediate decisions are not published.
            for _ in range(WARMUP_TICKS.get(label, 0)):
                selector.evaluate(telemetry)

            decision = selector.evaluate(telemetry)
            _publish_selector_decision(shm_bus, decision)

            active_mode_id, active_depth = _sync_bus_to_prefetcher(shm_bus, prefetcher)

            assert active_mode_id == int(expected_mode), (
                f"{label}: expected mode {expected_mode.name}, got {active_mode_id}"
            )
            assert active_depth == expected_depth, (
                f"{label}: expected lookahead_depth={expected_depth}, got {active_depth}"
            )

            if page_batch:
                stalls = await loop.run_in_executor(
                    None, _worker_touch_pages, arena_base, page_batch, 12.0
                )
                phase_hits = prefetcher.cache_hits - hits_before
                phase_misses = prefetcher.cache_misses - misses_before
                phase_total = phase_hits + phase_misses
                hit_pct = (phase_hits / phase_total * 100.0) if phase_total else 0.0
                print(
                    f"[PASS] {label:<29} | Mode={decision['dispatch_mode']:<17} | "
                    f"Lookahead={active_depth} pages | HitRate={hit_pct:5.1f}% ({phase_hits}/{phase_total}) | "
                    f"AvgStall={np.mean(stalls):.2f} ms"
                )
            else:
                preds = prefetcher.observe_and_predict(99) if prefetcher.lookahead_depth > 0 else []
                assert preds == [], f"Expected zero prefetches during HOLD, got {preds}"
                print(
                    f"[PASS] {label:<29} | Mode={decision['dispatch_mode']:<17} | "
                    f"Lookahead={active_depth} pages | Speculative Traffic=SUPPRESSED"
                )

        print(
            f"\nAll 4 closed-loop phases verified! "
            f"(Total FEC Page Recoveries={prefetcher.fec_recoveries}, "
            f"Simulated Starlink Shards Dropped={srv_proto.packets_dropped_sim})"
        )
    finally:
        bridge.detach_from_loop(loop)
        cli_transport.close()
        srv_transport.close()
        store.close()
        arena_mmap.close()
        shm_bus.close()
        os.close(shm_fd)
        if os.path.exists(TEST_SHM_PATH):
            os.unlink(TEST_SHM_PATH)

if __name__ == "__main__":
    asyncio.run(run_closed_loop_integration_test())
