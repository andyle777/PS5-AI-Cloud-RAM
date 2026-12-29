# quic_dmem_transport.py — encrypted QUIC datagram transport (aioquic, RFC 9221)
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   API surface VERIFIED against aioquic 1.10.0 (installed and
#   introspected on this VM): every QuicConfiguration field and
#   QuicConnection method the draft uses exists — max_datagram_size,
#   max_datagram_frame_size, migrate_to_preferred_address,
#   get_datagram_frame_capacity, send_datagram_frame — and
#   congestion_control_algorithm="bbr" is accepted. The FEC geometry
#   is exact: 64 x 1,024 B = 65,536 B with zero padding, frames of
#   1,042 B sit inside the 1,200 B default datagram limit, parity
#   10/64 = 15.6%.
#   INHERITED DEFECT — FIXED 28 Dec 2026 (Andy's tap): the original
#   QuicShardReassembler copied the streamer's rotate/XOR codec
#   (single-erasure, silent corruption). It now delegates to the
#   same fec_rs.py GF(256) Reed-Solomon codec as the UDP path —
#   systematic (74,64) — with CRC32(page) in every frame header,
#   verified before release. (The standing caution remains true in
#   general: TLS AEAD authenticates datagrams as sent; integrity of
#   RECONSTRUCTED data comes from the CRC, not the encryption.)
#   LIVE TEST BLOCKED HERE: QUIC rides UDP, and this sandbox denies
#   UDP sends (EPERM, proven with raw sockets) — no handshake was
#   exercised on this VM. Migration/BBR behaviour is configuration-
#   level truth, untested on a real link.
#   0-RTT: see quic_0rtt_tickets.py — the draft's config-builder
#   wiring for tickets does not match aioquic 1.10.0's API (callbacks
#   belong to serve()/connect(); the client resumes via
#   QuicConfiguration.session_ticket). The builders below are the
#   original (pre-0-RTT) versions, which DO match the library.
import asyncio
import ssl
import struct
import time
from typing import Dict, List, Optional, Tuple
import numpy as np

from aioquic.asyncio import connect, serve
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.quic.configuration import QuicConfiguration
from aioquic.tls import SessionTicket
from aioquic.quic.events import DatagramFrameReceived, HandshakeCompleted, QuicEvent

from cloud_dmem_streamer import PAGE_SIZE, AIPagePrefetcher
from fec_rs import RSCodec, RSReassembler
from cloud_dmem_server import CloudWeightBackingStore

# ============================================================================
# 1. QUIC-Tuned FEC Geometry (64 x 1024 B = exact 64 KiB, fits inside 1350 B MTU)
# ============================================================================
Q_DATA_SHARDS   = 64
Q_PARITY_SHARDS = 10
Q_TOTAL_SHARDS  = Q_DATA_SHARDS + Q_PARITY_SHARDS
Q_SHARD_BYTES   = 1024
Q_HEADER_FMT    = "!QHHBI"
Q_HEADER_SIZE   = struct.calcsize(Q_HEADER_FMT)
QUIC_MAX_MTU    = 1350  # Safe across Starlink CGNAT & 5G GTP-U tunnels

_QRS = RSCodec(Q_DATA_SHARDS, Q_PARITY_SHARDS, Q_SHARD_BYTES, PAGE_SIZE)


def encode_page_quic_fec(page_id: int, page_bytes: bytes) -> List[bytes]:
    shards = _QRS.encode_shards(page_bytes)
    crc = _QRS.page_crc(page_bytes)
    frames = []
    for idx in range(Q_TOTAL_SHARDS):
        is_parity = 1 if idx >= Q_DATA_SHARDS else 0
        hdr = struct.pack(Q_HEADER_FMT, page_id, idx, Q_TOTAL_SHARDS, is_parity, crc)
        frames.append(hdr + shards[idx].tobytes())
    return frames


class QuicShardReassembler:
    """RS-backed: releases a page only after GF(256) reconstruction
    AND CRC32 verification. .failed marks a CRC mismatch — the page
    is withheld, never handed to the bridge."""
    def __init__(self):
        self._rs = RSReassembler(_QRS)

    @property
    def data_shards(self):
        return {i: s for i, s in self._rs.shards.items() if i < Q_DATA_SHARDS}

    @property
    def failed(self) -> bool:
        return self._rs.failed

    def add_shard(self, shard_idx: int, is_parity: int, payload: bytes, page_crc: int = None) -> Optional[bytes]:
        return self._rs.add_shard(shard_idx, payload, page_crc)


# ============================================================================
# 2. Encrypted QUIC Datagram Client (Drop-in Replacement for CloudDMEMBridge)
# ============================================================================
class QuicDMEMClientProtocol(QuicConnectionProtocol):
    def __init__(self, *args, prefetcher: AIPagePrefetcher, on_page_ready, **kwargs):
        super().__init__(*args, **kwargs)
        self.prefetcher = prefetcher
        self.on_page_ready = on_page_ready
        self.reassembly: Dict[int, QuicShardReassembler] = {}
        self.handshake_done = asyncio.Event()

    def quic_event_received(self, event: QuicEvent):
        if isinstance(event, HandshakeCompleted):
            self.handshake_done.set()
        elif isinstance(event, DatagramFrameReceived):
            self._handle_datagram(event.data)

    def request_pages(self, page_ids: List[int]):
        if not page_ids or self._quic.get_datagram_frame_capacity() is None:
            return
        now = time.monotonic()
        for pid in page_ids:
            self.prefetcher.inflight[pid] = now
            self._quic.send_datagram_frame(b"REQ!" + struct.pack("!Q", pid))
        self.transmit()

    def _handle_datagram(self, data: bytes):
        if len(data) < Q_HEADER_SIZE:
            return
        page_id, shard_idx, _, is_parity, page_crc = struct.unpack(Q_HEADER_FMT, data[:Q_HEADER_SIZE])
        buf = self.reassembly.setdefault(page_id, QuicShardReassembler())
        page_bytes = buf.add_shard(shard_idx, is_parity, data[Q_HEADER_SIZE:], page_crc)

        if buf.failed:
            self.prefetcher.crc_failures += 1
            del self.reassembly[page_id]
            return

        if page_bytes is not None:
            if is_parity == 1 and len(buf.data_shards) < Q_DATA_SHARDS:
                self.prefetcher.fec_recoveries += 1
            del self.reassembly[page_id]
            self.prefetcher.store_page(page_id, page_bytes)
            self.on_page_ready(page_id, page_bytes)


# ============================================================================
# 3. Encrypted QUIC Datagram Server (AI Cloud Responder)
# ============================================================================
class QuicDMEMServerProtocol(QuicConnectionProtocol):
    def __init__(self, *args, store: CloudWeightBackingStore, pacing_us: int = 50, **kwargs):
        super().__init__(*args, **kwargs)
        self.store = store
        self.pacing_sec = pacing_us / 1_000_000.0
        self.recent_sends: Dict[int, float] = {}
        self.encoded_cache: Dict[int, List[bytes]] = {}

    def quic_event_received(self, event: QuicEvent):
        if isinstance(event, DatagramFrameReceived):
            data = event.data
            if len(data) >= 12 and data[:4] == b"REQ!":
                (page_id,) = struct.unpack("!Q", data[4:12])
                now = time.monotonic()
                if now - self.recent_sends.get(page_id, 0.0) >= 0.025:
                    self.recent_sends[page_id] = now
                    asyncio.create_task(self._send_page_quic_datagrams(page_id))

    async def _send_page_quic_datagrams(self, page_id: int):
        if self._quic.get_datagram_frame_capacity() is None:
            return

        if page_id not in self.encoded_cache:
            if self.store._mmap is not None and 0 <= page_id < self.store._file_pages:
                raw_page = self.store._mmap[page_id * PAGE_SIZE : (page_id + 1) * PAGE_SIZE]
            else:
                rng = np.random.default_rng(0xA1C10D + page_id)
                raw_page = rng.standard_normal(PAGE_SIZE // 4, dtype=np.float32).tobytes()
            self.encoded_cache[page_id] = encode_page_quic_fec(page_id, raw_page)

        for frame in self.encoded_cache[page_id]:
            self._quic.send_datagram_frame(frame)
            self.transmit()
            if self.pacing_sec > 0.0:
                await asyncio.sleep(self.pacing_sec)


# ============================================================================
# 4. Configuration Builders (Enable RFC 9221 Datagrams + Connection Migration)
# ============================================================================
def make_quic_server_config(certfile: str = "dmem_cloud.crt", keyfile: str = "dmem_cloud.key") -> QuicConfiguration:
    cfg = QuicConfiguration(
        is_client=False,
        alpn_protocols=["ps5-dmem-fec"],
        max_datagram_frame_size=65536,
        max_datagram_size=QUIC_MAX_MTU,
        congestion_control_algorithm="bbr",
    )
    cfg.load_cert_chain(certfile, keyfile)
    return cfg


def make_quic_client_config(cafile: Optional[str] = "dmem_cloud.crt", verify: bool = False,
                            session_ticket: Optional[SessionTicket] = None) -> QuicConfiguration:
    cfg = QuicConfiguration(
        is_client=True,
        alpn_protocols=["ps5-dmem-fec"],
        max_datagram_frame_size=65536,
        max_datagram_size=QUIC_MAX_MTU,
        migrate_to_preferred_address=True,
        congestion_control_algorithm="bbr",
    )
    if session_ticket is not None:
        cfg.session_ticket = session_ticket
    if verify and cafile:
        cfg.load_verify_locations(cafile)
    else:
        cfg.verify_mode = ssl.CERT_NONE
    return cfg
