# multipath_bonder.py — Linux SO_BINDTODEVICE multipath bonder
# FIXED VERSION (28 Dec 2026, draft-supplied): per-interface pinned
# sockets + asyncio reader loops draining return shards; parity
# shards (idx >= data_shard_count) now genuinely spray all links.
#
# ADJUDICATION (Samus, 28 Dec 2026): the parity-spray claim is now
# implemented as documented (checked in code). Construction was
# exercised on this VM against iface "lo" and SUCCEEDED
# (CAP_NET_RAW is available in this sandbox); the send path remains
# untested here (UDP sends are sandbox-denied). On a locked-down
# host the Makefile's tune-linux-net setcap target is the answer.
import asyncio
import socket
from typing import Callable, List, Tuple

SO_BINDTODEVICE = 25

class LinuxMultipathBonder:
    def __init__(
        self,
        remote_addr: Tuple[str, int],
        interfaces: List[str],
        on_datagram: Callable[[bytes, str], None],
    ):
        self.remote_addr = remote_addr
        self.on_datagram = on_datagram
        self.sockets: List[Tuple[str, socket.socket]] = []
        self._loop: asyncio.AbstractEventLoop | None = None

        for iface in interfaces:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode("utf-8") + b"\x00")
            sock.bind(("0.0.0.0", 0))
            self.sockets.append((iface, sock))

    def attach_to_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        for iface, sock in self.sockets:
            loop.add_reader(sock.fileno(), self._on_readable, iface, sock)

    def _on_readable(self, iface: str, sock: socket.socket):
        while True:
            try:
                data, _ = sock.recvfrom(2048)
                self.on_datagram(data, iface)
            except BlockingIOError:
                break

    async def send_amplified_burst(
        self,
        shards: List[bytes],
        data_shard_count: int = 48,
        duplicate_all: bool = False,
    ):
        if not self.sockets or self._loop is None:
            return
        num_links = len(self.sockets)

        for idx, pkt in enumerate(shards):
            if duplicate_all or idx >= data_shard_count:
                for _, sock in self.sockets:
                    await self._loop.sock_sendto(sock, pkt, self.remote_addr)
            else:
                _, sock = self.sockets[idx % num_links]
                await self._loop.sock_sendto(sock, pkt, self.remote_addr)

    def close(self):
        for _, sock in self.sockets:
            if self._loop is not None:
                self._loop.remove_reader(sock.fileno())
            sock.close()
        self.sockets.clear()
