# cloud_dmem_server.py — AI Cloud 64 KiB page + FEC responder (UDP)
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   Server logic VERIFIED in-process (its encode path chained directly
#   into the client reassembler, 20 synthetic pages per run):
#     drop 0%  -> 20/20 pages byte-exact
#     drop 2%  -> 13 exact, 7 SILENTLY CORRUPT, 0 missing
#     drop 8%  -> 1 exact, 18 SILENTLY CORRUPT, 1 missing
#   The corruption is the shared codec's (see cloud_dmem_streamer.py
#   header), not this server's — but it falsifies the draft's claim
#   that at 8% loss "the edge client reconstructs every page cleanly":
#   at the advertised operating point, 90% of pages arrive wrong and
#   nothing anywhere raises an error.
#   Live socket test BLOCKED BY THIS ENVIRONMENT, proven with raw
#   sockets: a UDP request reaches a loopback server, but the reply
#   sendto raises PermissionError (EPERM) — this sandbox denies UDP
#   sends. The server's asyncio sendto does not raise synchronously,
#   so the failure is silent from its side (counters increment, zero
#   delivery). Not a code defect; retest on an unrestricted host.
#   Dead config: CloudWeightBackingStore.virtual_pages is stored and
#   never consulted — ANY page_id >= 0 is served (synthetic pages are
#   fabricated for out-of-range ids even when a backing file is
#   mounted). In production that would mask addressing bugs; range-
#   check against virtual_pages before wiring this to real weights.
import asyncio
import mmap
import os
import struct
import time
from collections import OrderedDict
from typing import Dict, Optional, Tuple
import numpy as np

from cloud_dmem_streamer import (
    PAGE_SIZE,
    TOTAL_SHARDS,
    encode_page_fec,
)

REQ_MAGIC = b"REQ!"
REQ_FMT   = "!4sQ"  # magic(4) + page_id(8) = 12 bytes
REQ_SIZE  = struct.calcsize(REQ_FMT)


class CloudWeightBackingStore:
    """
    Serves 64 KiB pages from a memory-mapped model/asset file on the AI Cloud node,
    or synthesizes deterministic FP16/INT8 tensor pages when running in standalone test mode.
    """
    def __init__(self, backing_file: Optional[str] = None, virtual_pages: int = 16384):
        self.virtual_pages = virtual_pages
        self._fd: Optional[int] = None
        self._mmap: Optional[mmap.mmap] = None
        self._file_pages = 0

        # Hot shard cache: caches pre-encoded 56-shard FEC bursts for popular MoE/KV pages
        self.encoded_cache: OrderedDict[int, list[bytes]] = OrderedDict()
        self.max_cached_pages = 256

        if backing_file and os.path.exists(backing_file):
            file_size = os.path.getsize(backing_file)
            self._file_pages = file_size // PAGE_SIZE
            if self._file_pages > 0:
                self._fd = os.open(backing_file, os.O_RDONLY)
                self._mmap = mmap.mmap(self._fd, self._file_pages * PAGE_SIZE, access=mmap.ACCESS_READ)

    def get_encoded_shards(self, page_id: int) -> list[bytes]:
        if page_id in self.encoded_cache:
            self.encoded_cache.move_to_end(page_id)
            return self.encoded_cache[page_id]

        if self._mmap is not None and 0 <= page_id < self._file_pages:
            offset = page_id * PAGE_SIZE
            raw_page = self._mmap[offset : offset + PAGE_SIZE]
        else:
            # Deterministic synthetic 64 KiB page (16,384 float32s seeded by page_id)
            rng = np.random.default_rng(0xA1C10D + page_id)
            raw_page = rng.standard_normal(PAGE_SIZE // 4, dtype=np.float32).tobytes()

        shards = encode_page_fec(page_id, raw_page)

        if len(self.encoded_cache) >= self.max_cached_pages:
            self.encoded_cache.popitem(last=False)
        self.encoded_cache[page_id] = shards
        return shards

    def close(self):
        if self._mmap is not None:
            self._mmap.close()
        if self._fd is not None:
            os.close(self._fd)


class CloudDMEMServerProtocol(asyncio.DatagramProtocol):
    """
    Async UDP/FEC responder tuned for 5G & Starlink satellite links:
    - Deduplicates rapid repeat requests for the same page_id within a 25 ms window.
    - Paces the 56 x 1,384-byte shards slightly so satellite/cellular modem buffers don't overflow.
    - Supports optional simulated packet loss (`drop_rate`) for local Starlink stress testing.
    """
    def __init__(
        self,
        store: CloudWeightBackingStore,
        pacing_us: int = 80,
        simulated_drop_rate: float = 0.0,
    ):
        self.store = store
        self.pacing_sec = pacing_us / 1_000_000.0
        self.simulated_drop_rate = simulated_drop_rate
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.recent_sends: Dict[Tuple[str, int, int], float] = {}
        self.rng = np.random.default_rng(0x5A7E11)

        # Telemetry counters
        self.pages_served = 0
        self.packets_sent = 0
        self.packets_dropped_sim = 0

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Tuple[str, int]):
        if len(data) < REQ_SIZE:
            return
        magic, page_id = struct.unpack(REQ_FMT, data[:REQ_SIZE])
        if magic != REQ_MAGIC:
            return

        # Deduplicate overlapping requests from edge prefetcher within 25 ms
        now = time.monotonic()
        key = (addr[0], addr[1], page_id)
        if now - self.recent_sends.get(key, 0.0) < 0.025:
            return
        self.recent_sends[key] = now

        asyncio.create_task(self._stream_page_fec(page_id, addr))

    async def _stream_page_fec(self, page_id: int, addr: Tuple[str, int]):
        if not self.transport:
            return

        shards = self.store.get_encoded_shards(page_id)
        for pkt in shards:
            if self.simulated_drop_rate > 0.0 and self.rng.random() < self.simulated_drop_rate:
                self.packets_dropped_sim += 1
                continue

            self.transport.sendto(pkt, addr)
            self.packets_sent += 1

            # Micro-pacing prevents 56-packet burst drops on Starlink/5G ring buffers
            if self.pacing_sec > 0.0:
                await asyncio.sleep(self.pacing_sec)

        self.pages_served += 1


async def run_cloud_dmem_server(
    bind_host: str = "0.0.0.0",
    bind_port: int = 9555,
    backing_file: Optional[str] = None,
    pacing_us: int = 80,
    simulated_drop_rate: float = 0.08,  # Default 8% simulated Starlink packet loss
):
    loop = asyncio.get_running_loop()
    store = CloudWeightBackingStore(backing_file=backing_file)

    transport, protocol = await loop.create_datagram_endpoint(
        lambda: CloudDMEMServerProtocol(
            store=store,
            pacing_us=pacing_us,
            simulated_drop_rate=simulated_drop_rate,
        ),
        local_addr=(bind_host, bind_port),
    )

    print(
        f"[CloudDMEMServer] Listening on {bind_host}:{bind_port} | "
        f"Pacing={pacing_us}µs/shard | SimDrop={simulated_drop_rate*100:.1f}%"
    )
    try:
        while True:
            await asyncio.sleep(5.0)
            print(
                f"[Server Telemetry] Pages Served={protocol.pages_served} | "
                f"Shards Sent={protocol.packets_sent} | Sim Dropped={protocol.packets_dropped_sim}"
            )
    finally:
        transport.close()
        store.close()


if __name__ == "__main__":
    asyncio.run(run_cloud_dmem_server())
