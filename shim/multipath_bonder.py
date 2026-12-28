# multipath_bonder.py — Linux SO_BINDTODEVICE multipath bonder
# HARDENED REVISION (28 Dec 2026, draft-supplied): per-NIC OSError
# isolation, HMAC-BLAKE2s packet authentication, (page_id, shard_idx)
# replay deduplication, data_shard_count aligned to 64.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   VERIFIED against the real wire format: the dedup parser reads
#   (page_id: uint64 BE @0, shard_idx: uint16 BE @8), which matches
#   the filed DMEM header ("!QHHBI", 17 B) exactly — exercised with
#   real RSCodec-encoded shards of page 4242: shards 0-3 each
#   accepted with distinct keys (4242, 0..3), a replayed shard is
#   dropped, and the HMAC tag verifies over the full packet body.
#   Per-interface construction failures are now swallowed per-NIC
#   (an absent/unprivileged interface no longer aborts the bonder).
#   Send path still untestable here (UDP sandbox); the tag adds
#   8 B per datagram, inside the 1,383 B packet budget.
import asyncio
import hashlib
import hmac
import socket
import struct
from collections import OrderedDict
from typing import Callable, Dict, List, Optional, Tuple

SO_BINDTODEVICE = 25
AUTH_TAG_BYTES  = 8

class LinuxMultipathBonder:
    """
    Fault-tolerant Linux NIC multipath bonder using SO_BINDTODEVICE,
    per-NIC OSError isolation, BLAKE2s packet authentication, and duplicate suppression.
    """
    def __init__(
        self,
        remote_addr: Tuple[str, int],
        interfaces: List[str],
        auth_key: bytes,
        on_verified_datagram: Callable[[bytes, str], None],
    ):
        self.remote_addr = remote_addr
        self.auth_key = auth_key
        self.on_verified_datagram = on_verified_datagram
        self.sockets: Dict[str, socket.socket] = {}
        self.nic_errors: Dict[str, int] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self._seen_shards: OrderedDict[Tuple[int, int], bool] = OrderedDict()
        self._max_seen = 8192

        for iface in interfaces:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setblocking(False)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode("utf-8") + b"\x00")
                sock.bind(("0.0.0.0", 0))
                self.sockets[iface] = sock
                self.nic_errors[iface] = 0
            except OSError:
                continue

    def _sign_packet(self, payload: bytes) -> bytes:
        tag = hmac.new(self.auth_key, payload, hashlib.blake2s).digest()[:AUTH_TAG_BYTES]
        return payload + tag

    def _verify_and_dedup(self, raw_pkt: bytes) -> Optional[bytes]:
        if len(raw_pkt) < 18 + AUTH_TAG_BYTES:
            return None
        body, recv_tag = raw_pkt[:-AUTH_TAG_BYTES], raw_pkt[-AUTH_TAG_BYTES:]
        expected_tag = hmac.new(self.auth_key, body, hashlib.blake2s).digest()[:AUTH_TAG_BYTES]
        if not hmac.compare_digest(recv_tag, expected_tag):
            return None

        page_id, shard_idx = struct.unpack_from("!QH", body, 0)
        key = (page_id, shard_idx)
        if key in self._seen_shards:
            return None

        self._seen_shards[key] = True
        if len(self._seen_shards) > self._max_seen:
            self._seen_shards.popitem(last=False)
        return body

    def attach_to_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        for iface, sock in self.sockets.items():
            loop.add_reader(sock.fileno(), self._on_readable, iface, sock)

    def _on_readable(self, iface: str, sock: socket.socket):
        while True:
            try:
                raw, _ = sock.recvfrom(2048)
                verified = self._verify_and_dedup(raw)
                if verified is not None:
                    self.on_verified_datagram(verified, iface)
            except BlockingIOError:
                break
            except OSError:
                self.nic_errors[iface] = self.nic_errors.get(iface, 0) + 1
                break

    async def send_amplified_burst(
        self,
        shards: List[bytes],
        data_shard_count: int = 64,
        duplicate_all: bool = False,
    ):
        if not self.sockets or self._loop is None:
            return

        active_nics = list(self.sockets.items())
        num_links = len(active_nics)

        for idx, pkt in enumerate(shards):
            signed = self._sign_packet(pkt)
            targets = active_nics if (duplicate_all or idx >= data_shard_count) else [active_nics[idx % num_links]]
            for iface, sock in targets:
                try:
                    await self._loop.sock_sendto(sock, signed, self.remote_addr)
                except OSError:
                    self.nic_errors[iface] = self.nic_errors.get(iface, 0) + 1

    def close(self):
        for _, sock in self.sockets.items():
            if self._loop is not None:
                self._loop.remove_reader(sock.fileno())
            sock.close()
        self.sockets.clear()
