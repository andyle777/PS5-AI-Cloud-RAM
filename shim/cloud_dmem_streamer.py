# cloud_dmem_streamer.py — QUIC/UDP + FEC + Markov/Stride AI Prefetcher
#
# Filed 28 Dec 2026 from Andy's design draft; adjudicated by Samus.
# Transmission note: the __main__ self-test block arrived with its
# indentation stripped; it is restored below to the obviously intended
# form. Everything else is the draft as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026 — run, not reasoned):
#   python3 cloud_dmem_streamer.py  ->  the draft's own FEC assert FAILS.
#   Dropped shards {2,5,33,46,49,50} (4 data + 2 parity): recovery
#   returns bytes, but they do NOT equal the original page — silent
#   corruption, no error raised.
#   Scoped by probe: 0 drops OK; 1 data shard lost OK; 1 parity lost
#   OK; 2 data shards lost -> wrong bytes.
#   ROOT CAUSE: each parity is an XOR of per-shard rotate/XOR mixes.
#   Inverting one parity for one missing shard works only when that
#   shard is the ONLY missing one — with 2+ missing, every parity's
#   residual still contains the other missing shards' mixes, and the
#   "recovery" treats it as clean. This is a single-erasure scheme,
#   NOT the (56,48) any-48-of-56 Reed-Solomon the draft claims; the
#   rotate/XOR mix is not GF(2^8) multiplication. The fix is a true
#   GF(256) Reed-Solomon codec (solve the linear system over GF) —
#   a rewrite of encode/recover, not a patch. DO NOT wire this codec
#   into the dmem hydrate path until that fix lands: a demand-paged
#   memory system that silently returns wrong pages is worse than one
#   that stalls.
#   Prefetcher: VERIFIED on the draft's trace — 66.7% hit rate (8/12),
#   matching a hand trace. Quirk: observe_and_predict never caches the
#   faulted page itself, so first-touch pages miss on every pass in
#   the harness; the real hydrate path must store the faulted page.
#   Header accounting: HEADER_SIZE is 17 bytes, not 18 — a packet is
#   1,383 B, not 1,384 B. Still under the 1450 MTU; comment corrected
#   in CLOUD.md only, draft text below unchanged.
#   GATE FIX LANDED (28 Dec 2026, Andy's tap): the codec below is now
#   a true GF(256) Reed-Solomon (fec_rs.py) — systematic (56,48),
#   any-48-of-56 reconstruction — and every shard header's crc/seq
#   field now carries CRC32(page), verified by the reassembler
#   before a page is released. Battery (fec_rs, this VM): all 56
#   single losses and all 1,540 pairs exact; 300 random 3-8-loss
#   patterns exact; 9 losses -> loud None; a single flipped byte is
#   caught by CRC at 0 and at 4 losses (page withheld, failure
#   flagged). Encode 2.53 ms/page, 6-loss decode 3.39 ms/page. The
#   streamer's own __main__ self-test (6 dropped shards) now PASSES.
#   The fence on hydrate wiring is LIFTED for correctness; the
#   remaining gates are environmental (userfaultfd EPERM here).
#   Transport note: the protocol below is raw UDP datagrams with a
#   "REQ!" request frame — it is not QUIC (no handshake, encryption or
#   streams). The name is aspirational; the jitter behaviour comes
#   from the FEC + prefetch, not from QUIC.
import asyncio
import struct
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
import numpy as np

from fec_rs import RSCodec, RSReassembler

# ============================================================================
# 1. Packet & FEC Constants (Tuned for 5G / Starlink 1450-byte MTU)
# ============================================================================
PAGE_SIZE       = 64 * 1024        # 64 KiB PS5 Cloud DMEM page
DATA_SHARDS     = 48               # 48 * 1366 = 65,568 bytes (covers 65,536 B + 32 B pad)
PARITY_SHARDS   = 8                # +16.7% FEC redundancy (survives 8 lost packets/page)
TOTAL_SHARDS    = DATA_SHARDS + PARITY_SHARDS
SHARD_BYTES     = 1366             # Header (18 B) + 1366 B = 1384 B (< 1450 B Starlink/5G MTU)
HEADER_FMT      = "!QHHBI"         # page_id(8), shard_idx(2), total_shards(2), flags(1), crc/seq(4)
HEADER_SIZE     = struct.calcsize(HEADER_FMT)

# True GF(256) Reed-Solomon codec (fec_rs.py) — systematic (56,48):
# any 48 of the 56 shards reconstruct the page; CRC32(page) rides in
# every shard header and is verified before a page is released.
_RS_CODEC = RSCodec(DATA_SHARDS, PARITY_SHARDS, SHARD_BYTES, PAGE_SIZE)

def encode_page_fec(page_id: int, page_bytes: bytes) -> List[bytes]:
    """Splits a 64 KiB DMEM page into 48 data shards + 8 RS parity shards (1,383 B/packet)."""
    shards = _RS_CODEC.encode_shards(page_bytes)
    crc = _RS_CODEC.page_crc(page_bytes)
    packets = []
    for idx in range(TOTAL_SHARDS):
        is_parity = 1 if idx >= DATA_SHARDS else 0
        hdr = struct.pack(HEADER_FMT, page_id, idx, TOTAL_SHARDS, is_parity, crc)
        packets.append(hdr + shards[idx].tobytes())
    return packets

@dataclass
class ShardReassemblyBuffer:
    """RS-backed reassembly: a page is released only after GF(256)
    reconstruction AND a CRC32 match. On CRC mismatch .failed is set
    and nothing is released — corruption is loud, never hydrated."""
    created_at: float = field(default_factory=time.monotonic)
    _rs: RSReassembler = field(default_factory=lambda: RSReassembler(_RS_CODEC))

    @property
    def data_shards(self):
        return {i: s for i, s in self._rs.shards.items() if i < DATA_SHARDS}

    @property
    def parity_shards(self):
        return {i - DATA_SHARDS: s for i, s in self._rs.shards.items() if i >= DATA_SHARDS}

    @property
    def failed(self) -> bool:
        return self._rs.failed

    def add_shard(self, shard_idx: int, is_parity: int, payload: bytes, page_crc: int = None) -> Optional[bytes]:
        return self._rs.add_shard(shard_idx, payload, page_crc)

# ============================================================================
# 2. Hybrid Stride + Markov AI Prefetch Predictor
# ============================================================================
class AIPagePrefetcher:
    """
    Learns both sequential tensor/asset strides and non-linear MoE/scene page transitions
    to pre-fetch 64 KiB DMEM pages 300-500 ms ahead of Starlink/5G RTT stalls.
    """
    def __init__(self, lookahead_depth: int = 6, max_cache_pages: int = 512):
        self.lookahead_depth = lookahead_depth
        self.max_cache_pages = max_cache_pages
        self.history: deque[int] = deque(maxlen=16)
        self.transitions: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
        self.page_cache: Dict[int, bytes] = {}
        self.inflight: Dict[int, float] = {}

        # Telemetry metrics
        self.cache_hits = 0
        self.cache_misses = 0
        self.fec_recoveries = 0
        self.crc_failures = 0

    def observe_and_predict(self, fault_page_id: int) -> List[int]:
        """Updates stride + Markov transition weights and returns ordered prefetch list."""
        # Adaptive-prefetch guard (28 Dec 2026, draft-supplied wiring):
        # lookahead_depth == 0 (HOLD dispatch mode, set via the shared
        # bus by the token-dispatch selector) emits zero speculative
        # requests. Note the guard appends to history but skips the
        # Markov transition update below, so transitions stop learning
        # while depth is 0 — recorded, behaviour as supplied.
        if self.lookahead_depth <= 0:
            self.history.append(fault_page_id)
            return []
        if self.history:
            prev_page = self.history[-1]
            self.transitions[prev_page][fault_page_id] += 1
        self.history.append(fault_page_id)

        predictions: List[int] = []

        # A. Detect linear stride (e.g., streaming KV-cache or contiguous texture mipmaps)
        if len(self.history) >= 3:
            s1 = self.history[-1] - self.history[-2]
            s2 = self.history[-2] - self.history[-3]
            if s1 == s2 and s1 != 0:
                for step in range(1, self.lookahead_depth + 1):
                    predictions.append(fault_page_id + step * s1)

        # B. Add top Markov transition targets (e.g., recurring MoE experts or level portals)
        next_counts = self.transitions.get(fault_page_id)
        if next_counts:
            ranked = sorted(next_counts.items(), key=lambda kv: kv[1], reverse=True)
            for target_page, _ in ranked[:3]:
                if target_page not in predictions:
                    predictions.append(target_page)

        # Fallback sequential read-ahead if no pattern established yet
        if not predictions:
            predictions = [fault_page_id + i for i in range(1, 4)]

        # Filter out pages already cached or currently in flight over satellite/5G
        now = time.monotonic()
        filtered = [
            p for p in predictions
            if p >= 0 and p not in self.page_cache and (now - self.inflight.get(p, 0.0)) > 0.25
        ]
        return filtered[:self.lookahead_depth]

    def store_page(self, page_id: int, data: bytes):
        if len(self.page_cache) >= self.max_cache_pages:
            # Evict oldest inserted entry (FIFO/LRU approximation)
            oldest_key = next(iter(self.page_cache))
            del self.page_cache[oldest_key]
        self.page_cache[page_id] = data
        self.inflight.pop(page_id, None)

# ============================================================================
# 3. Async QUIC/UDP Edge Client (Bridges AI Cloud -> userfaultfd DMEM Arena)
# ============================================================================
class CloudDMEMClientProtocol(asyncio.DatagramProtocol):
    def __init__(self, prefetcher: AIPagePrefetcher, on_page_ready):
        self.prefetcher = prefetcher
        self.on_page_ready = on_page_ready
        self.reassembly: Dict[int, ShardReassemblyBuffer] = {}
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport):
        self.transport = transport

    def request_pages(self, page_ids: List[int]):
        if not self.transport or not page_ids:
            return
        now = time.monotonic()
        for pid in page_ids:
            self.prefetcher.inflight[pid] = now
            # Compact 12-byte request datagram: magic("REQ!") + page_id(uint64)
            req = b"REQ!" + struct.pack("!Q", pid)
            self.transport.sendto(req)

    def datagram_received(self, data: bytes, addr):
        if len(data) < HEADER_SIZE:
            return
        page_id, shard_idx, total_shards, is_parity, page_crc = struct.unpack(HEADER_FMT, data[:HEADER_SIZE])
        payload = data[HEADER_SIZE:]

        buf = self.reassembly.setdefault(page_id, ShardReassemblyBuffer())
        had_parity = (is_parity == 1)
        page_bytes = buf.add_shard(shard_idx, is_parity, payload, page_crc)

        if buf.failed:
            # CRC mismatch after reconstruction: drop the page loudly.
            # The bridge's stall timeout will re-request it; a corrupt
            # page is NEVER stored or hydrated.
            self.prefetcher.crc_failures += 1
            del self.reassembly[page_id]
            return

        if page_bytes is not None:
            if had_parity and len(buf.data_shards) < DATA_SHARDS:
                self.prefetcher.fec_recoveries += 1
            del self.reassembly[page_id]
            self.prefetcher.store_page(page_id, page_bytes)
            self.on_page_ready(page_id, page_bytes)

# ============================================================================
# 4. Self-Test: Simulating Starlink 10% Packet Loss + AI Prefetch Hit Rate
# ============================================================================
if __name__ == "__main__":
    rng = np.random.default_rng(42)
    prefetcher = AIPagePrefetcher(lookahead_depth=4)
    # 1. Test FEC recovery under 12% random satellite packet loss (6 of 56 shards dropped)
    test_page = rng.bytes(PAGE_SIZE)
    shards = encode_page_fec(page_id=1024, page_bytes=test_page)
    drop_set = set(rng.choice(TOTAL_SHARDS, size=6, replace=False).tolist())
    surviving = [s for idx, s in enumerate(shards) if idx not in drop_set]
    reasm = ShardReassemblyBuffer()
    recovered = None
    for pkt in surviving:
        pid, s_idx, _, is_p, pcrc = struct.unpack(HEADER_FMT, pkt[:HEADER_SIZE])
        recovered = reasm.add_shard(s_idx, is_p, pkt[HEADER_SIZE:], pcrc)
        if recovered is not None:
            break
    assert recovered == test_page, "FEC recovery failed!"
    print(f"[FEC Verified] Reconstructed 64 KiB DMEM page with {len(drop_set)}/{TOTAL_SHARDS} shards dropped.")
    # 2. Test AI Stride + Markov Prefetcher on simulated MoE / Tensor access pattern
    access_trace = [10, 12, 14, 16, 18, 20, 99, 10, 12, 14, 16, 99]
    for p in access_trace:
        if p in prefetcher.page_cache:
            prefetcher.cache_hits += 1
        else:
            prefetcher.cache_misses += 1
        preds = prefetcher.observe_and_predict(p)
        for pred_p in preds:
            prefetcher.store_page(pred_p, b"\x00" * PAGE_SIZE)
    hit_rate = (prefetcher.cache_hits / len(access_trace)) * 100.0
    print(f"[AI Prefetch Verified] Hit Rate: {hit_rate:.1f}% ({prefetcher.cache_hits}/{len(access_trace)} pages pre-staged before fault)")
