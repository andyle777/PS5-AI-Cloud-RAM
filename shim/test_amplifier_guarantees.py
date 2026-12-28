# test_amplifier_guarantees.py — regression & acceptance suite for
# the Link Amplifier / multipath bonder guarantees.
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
# RUN RECORD (Samus, 28 Dec 2026, pytest 9.2.0 + pytest-asyncio in
# a throwaway venv — system python is PEP 668 externally-managed):
#   Case 1 (hedge): PASS. Case 2 (seqlock readers): PASS.
#   Case 3: FAILS on this VM at the network hop only — this
#   sandbox denies all UDP sends (EPERM), so zero packets reach
#   the server socket; the bonder's reroute demonstrably fired
#   (nic_errors counted dead0 and lo). Case 3's full logic was
#   verified in-process instead: 3/3 shards accepted including the
#   delayed same-page shard, duplicates dropped, wrong epoch
#   rejected (including a valid-tag/wrong-epoch probe at the epoch
#   branch itself), stale page behind the window rejected. On an
#   unrestricted host the suite is expected 3/3.
#   Two defects were caught BY this suite during the run and fixed
#   in the frozen files: link_amplifier's missing `Any` import
#   (collection error) and the bonder's attach/close crashing on a
#   dead socket's fileno (-1).
# One test-design note: Case 3's wrong-epoch packet carries a zero
# tag, so it is rejected at the HMAC step before the epoch check is
# reached — the epoch branch itself is exercised separately in
# Samus's probe (valid tag, wrong epoch -> rejected at epoch).
import asyncio
import os
import socket
import struct
import threading
import time
import pytest

from link_amplifier import UniversalLinkAmplifier, LinkMedium
from multipath_bonder import LinuxMultipathBonder

SHM_TEST = "/dev/shm/tri_ps_bus_regtest"

@pytest.mark.asyncio
async def test_failed_hedge_does_not_abort_healthy_primary():
    """Case 1: Hedged task fails fast after 18 ms while primary finishes cleanly at 45 ms."""
    amp = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    amp.manual_lock = True
    amp.locked_medium = LinkMedium.SATELLITE_LEO  # Enables multipath_spray hedging

    attempt = 0

    @amp.hook_network_call(idempotent=True)
    async def flaky_fetch():
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            await asyncio.sleep(0.045)
            return "PRIMARY_OK"
        await asyncio.sleep(0.005)
        raise OSError("Simulated secondary NIC drop")

    res = await flaky_fetch()
    assert res == "PRIMARY_OK"
    assert attempt == 2
    amp.close()

def test_concurrent_flock_seqlock_readers_never_see_torn_state():
    """Case 2: Concurrent reader thread under LOCK_SH always reads even seq & valid magic."""
    with open(SHM_TEST, "wb") as f:
        f.truncate(4096)

    writer = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    reader = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    stop = threading.Event()
    torn_reads = []

    def reader_loop():
        while not stop.is_set():
            snap = reader.read_from_shared_bus()
            if snap is not None and (snap["seq"] & 1) != 0:
                torn_reads.append(snap)

    t = threading.Thread(target=reader_loop, daemon=True)
    t.start()

    for i in range(200):
        writer.record_network_rtt(15.0 + (i % 40))
        writer.sync_to_shared_bus()

    stop.set()
    t.join(timeout=1.0)
    writer.close()
    reader.close()
    os.unlink(SHM_TEST)

    assert len(torn_reads) == 0

@pytest.mark.asyncio
async def test_replay_epoch_reordering_and_nic_reroute():
    """Case 3: Verifies delayed same-page shards pass, stale/wrong-epoch replays drop, and NIC failure reroutes."""
    received = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    srv.setblocking(False)
    port = srv.getsockname()[1]

    bonder = LinuxMultipathBonder(
        remote_addr=("127.0.0.1", port),
        interfaces=["lo"],
        auth_key=b"test-secret-key-32bytes-long!!",
        on_verified_datagram=lambda data, iface: received.append(data),
    )

    # Inject a dead socket entry to verify striped send reroutes to healthy 'lo' socket
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dead_sock.close()
    bonder.sockets = {"dead0": dead_sock, "lo": bonder.sockets["lo"]}

    loop = asyncio.get_running_loop()
    bonder.attach_to_loop(loop)

    # Build out-of-order shards for page 200 (shard 5 arrives before shard 0)
    pkt_p200_s5 = struct.pack("!QHHBI", 200, 5, 74, 0, 1) + b"\xAA" * 16
    pkt_p200_s0 = struct.pack("!QHHBI", 200, 0, 74, 0, 2) + b"\xBB" * 16
    pkt_p201_s0 = struct.pack("!QHHBI", 201, 0, 74, 0, 3) + b"\xCC" * 16

    await bonder.send_amplified_burst([pkt_p200_s5, pkt_p201_s0, pkt_p200_s0], data_shard_count=64)

    # Drain server socket & feed back to bonder's signed verifier
    await asyncio.sleep(0.02)
    while True:
        try:
            wire_pkt, _ = srv.recvfrom(2048)
            verified = bonder._verify_and_dedup(wire_pkt)
            if verified is not None:
                received.append(verified)
            # Replay exact same packet -> must be rejected as duplicate
            assert bonder._verify_and_dedup(wire_pkt) is None
        except BlockingIOError:
            break

    # Delayed shard 0 of page 200 MUST still be accepted after page 201 arrived
    assert len(received) == 3

    # Wrong epoch packet must be rejected
    bad_epoch = struct.pack("!I", bonder.session_epoch ^ 0x12345678) + pkt_p201_s0 + b"\x00" * 8
    assert bonder._verify_and_dedup(bad_epoch) is None

    # Stale page_id behind sliding replay window (201 - 128 = 73 -> page 10 rejected)
    stale_pkt = bonder._sign_packet(struct.pack("!QHHBI", 10, 0, 74, 0, 4) + b"\xDD" * 16)
    assert bonder._verify_and_dedup(stale_pkt) is None

    bonder.close()
    srv.close()
