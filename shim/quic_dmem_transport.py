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
#   INHERITED DEFECT: QuicShardReassembler copies the streamer's
#   rotate/XOR codec unchanged — same single-erasure limit, same
#   silent corruption at 2+ data-shard loss. TLS 1.3 AEAD
#   authenticates each datagram as SENT; it cannot detect wrong bytes
#   manufactured by the reassembler AFTER decryption. Encryption is
#   not integrity for reconstructed data. The GF(256) Reed-Solomon
#   fix and a per-page CRC remain the gate for live use.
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
from aioquic.quic.events import DatagramFrameReceived, HandshakeCompleted, QuicEvent

from cloud_dmem_streamer import PAGE_SIZE, AIPagePrefetcher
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

_QRNG = np.random.default_rng(0x505335)
Q_FEC_MATRIX = _QRNG.integers(1, 256, size=(Q_PARITY_SHARDS, Q_DATA_SHARDS), dtype=np.uint8)


def encode_page_quic_fec(page_id: int, page_bytes: bytes) -> List[bytes]:
    if len(page_bytes) != PAGE_SIZE:
        raise ValueError(f"Expected {PAGE_SIZE} bytes, got {len(page_bytes)}")

    data_mat = np.frombuffer(page_bytes, dtype=np.uint8).reshape(Q_DATA_SHARDS, Q_SHARD_BYTES)
    parity_mat = np.zeros((Q_PARITY_SHARDS, Q_SHARD_BYTES), dtype=np.uint8)

    for p in range(Q_PARITY_SHARDS):
        acc = np.zeros(Q_SHARD_BYTES, dtype=np.uint8)
        for d in range(Q_DATA_SHARDS):
            coeff = int(Q_FEC_MATRIX[p, d])
            shift = coeff & 7
            mixed = ((data_mat[d] << shift) | (data_mat[d] >> (8 - shift))) ^ coeff
            acc ^= mixed
        parity_mat[p] = acc

    frames = []
    for idx in range(Q_TOTAL_SHARDS):
        is_parity = 1 if idx >= Q_DATA_SHARDS else 0
        payload = data_mat[idx].tobytes() if not is_parity else parity_mat[idx - Q_DATA_SHARDS].tobytes()
        hdr = struct.pack(Q_HEADER_FMT, page_id, idx, Q_TOTAL_SHARDS, is_parity, int(time.monotonic_ns() & 0xFFFFFFFF))
        frames.append(hdr + payload)
    return frames


class QuicShardReassembler:
    def __init__(self):
        self.data_shards: Dict[int, np.ndarray] = {}
        self.parity_shards: Dict[int, np.ndarray] = {}

    def add_shard(self, shard_idx: int, is_parity: int, payload: bytes) -> Optional[bytes]:
        arr = np.frombuffer(payload, dtype=np.uint8)
        if is_parity:
            self.parity_shards[shard_idx - Q_DATA_SHARDS] = arr
        else:
            self.data_shards[shard_idx] = arr

        if len(self.data_shards) == Q_DATA_SHARDS:
            return np.vstack([self.data_shards[i] for i in range(Q_DATA_SHARDS)]).tobytes()

        if len(self.data_shards) + len(self.parity_shards) >= Q_DATA_SHARDS:
            missing = [i for i in range(Q_DATA_SHARDS) if i not in self.data_shards]
            avail_p = sorted(self.parity_shards.keys())
            if len(avail_p) < len(missing):
                return None

            reconstructed = dict(self.data_shards)
            for m_idx, p_idx in zip(missing, avail_p):
                residual = self.parity_shards[p_idx].copy()
                for d_idx, d_arr in self.data_shards.items():
                    coeff = int(Q_FEC_MATRIX[p_idx, d_idx])
                    shift = coeff & 7
                    residual ^= ((d_arr << shift) | (d_arr >> (8 - shift))) ^ coeff

                coeff = int(Q_FEC_MATRIX[p_idx, m_idx])
                shift = coeff & 7
                unxored = residual ^ coeff
                reconstructed[m_idx] = (unxored >> shift) | (unxored << (8 - shift))

            if len(reconstructed) == Q_DATA_SHARDS:
                return np.vstack([reconstructed[i] for i in range(Q_DATA_SHARDS)]).tobytes()
        return None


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
        page_id, shard_idx, _, is_parity, _ = struct.unpack(Q_HEADER_FMT, data[:Q_HEADER_SIZE])
        buf = self.reassembly.setdefault(page_id, QuicShardReassembler())
        page_bytes = buf.add_shard(shard_idx, is_parity, data[Q_HEADER_SIZE:])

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


def make_quic_client_config(cafile: Optional[str] = "dmem_cloud.crt", verify: bool = False) -> QuicConfiguration:
    cfg = QuicConfiguration(
        is_client=True,
        alpn_protocols=["ps5-dmem-fec"],
        max_datagram_frame_size=65536,
        max_datagram_size=QUIC_MAX_MTU,
        migrate_to_preferred_address=True,
        congestion_control_algorithm="bbr",
    )
    if verify and cafile:
        cfg.load_verify_locations(cafile)
    else:
        cfg.verify_mode = ssl.CERT_NONE
    return cfg
