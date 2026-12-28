# multipath_bonder.py — multipath datagram striping/duplication
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026): construction is plain stdlib
# socket work; NOT exercised end-to-end here (UDP sends are
# sandbox-denied on this VM). One code/comment drift: the class
# docstring and the send comment claim parity shards are sprayed to
# all links while data shards stripe — the code does not
# distinguish them; without duplicate_all EVERY shard (data and
# parity alike) goes to exactly one socket round-robin. The
# claimed parity-spray behaviour is not implemented.
import asyncio
import socket
from typing import List, Tuple

class MultipathDatagramBonder:
    """
    Stripes & duplicates critical FEC shards across multiple bound local interfaces
    (e.g., Starlink Wi-Fi + 5G USB/wwan) to eliminate beam-handoff stalls.
    """
    def __init__(self, remote_addr: Tuple[str, int], local_bind_ips: List[str]):
        self.remote_addr = remote_addr
        self.sockets: List[socket.socket] = []

        for ip in local_bind_ips:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            sock.bind((ip, 0))
            self.sockets.append(sock)

    async def send_amplified_burst(self, shards: List[bytes], duplicate_all: bool = False):
        loop = asyncio.get_running_loop()
        if not self.sockets:
            return

        for idx, pkt in enumerate(shards):
            if duplicate_all:
                for sock in self.sockets:
                    await loop.sock_sendto(sock, pkt, self.remote_addr)
            else:
                target_sock = self.sockets[idx % len(self.sockets)]
                await loop.sock_sendto(target_sock, pkt, self.remote_addr)

    def close(self):
        for s in self.sockets:
            s.close()
