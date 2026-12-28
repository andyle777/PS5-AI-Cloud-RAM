# test_amplifier_guarantees.py — regression & acceptance suite for
# the Link Amplifier / multipath bonder guarantees.
#
# Filed 28 Dec 2026 from Andy's design drafts (tightened version).
# RUN RECORD (Samus, 28 Dec 2026, tightened suite, pytest 9.2.0):
#   Case 1 (hedge race): PASS.
#   Case 2 (correlated seqlock): PASS — non-vacuous: valid reads
#   > 0, seq monotonic across 400 syncs, every snapshot's
#   prefetch_pages matched its medium's LINK_PROFILES entry.
#   Case 3: FAILS at line 144 (len(received) == 3, got 0) on this
#   VM only — the sandbox denies all UDP sends (EPERM). The
#   reroute assertion before it (nic_errors["dead0"] >= 1) PASSED.
#   Every remaining Case 3 segment was verified in-process:
#   valid-MAC wrong-epoch rejected at the epoch branch, stale
#   page behind the window rejected, and the 9,472-shard boundary
#   pump: with _max_seen=16384 the first in-window shard stays
#   deduplicated; with the old 8192 it does NOT (the capacity bug,
#   proven both directions). Expected 3/3 on an unrestricted host.
# RUN RECORD (Samus, 29 Dec 2026, watchdog-cap patch run):
#   Cases 1, 2 PASS (unchanged). Case 4 (NEW — watchdog depth
#   capped by the amplifier's published cap via the seqlock
#   reader): PASS — selector asked 16, CELLULAR_5G cap 6 won.
#   Case 5 (NEW — torn amplifier block, odd seq): PASS — reader
#   rejected the snapshot, watchdog failed closed at depth 0.
#   Case 3: same sandbox-gated failure at the len(received)==3
#   assertion (0 datagrams — UDP sends denied on this VM);
#   unchanged by this patch. libps5_cloud_dmem.so was rebuilt
#   from the filed ps5_cloud_dmem.c with the Makefile's own flags
#   to satisfy the bridge's import-time CDLL (the Makefile itself
#   stops at line 84, "missing separator" — pre-existing defect,
#   recorded, not fixed in this run).
import asyncio
import hashlib
import hmac
import os
import socket
import struct
import threading
import pytest

from link_amplifier import UniversalLinkAmplifier, LinkMedium, LINK_PROFILES, AMP_SHM_MAGIC, AMP_SHM_OFFSET
from multipath_bonder import LinuxMultipathBonder, AUTH_TAG_BYTES
from cloud_dmem_streamer import AIPagePrefetcher
from bd_virtual_drive import FailoverTier
from launch_triple_ps_stack import link_health_watchdog

SHM_TEST = "/dev/shm/tri_ps_bus_regtest"
SHM_WD_TEST = "/dev/shm/tri_ps_bus_wdtest"

@pytest.mark.asyncio
async def test_failed_hedge_does_not_abort_healthy_primary():
    """Case 1: Hedged task fails fast after 18 ms while primary finishes cleanly at 45 ms."""
    amp = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    amp.manual_lock = True
    amp.locked_medium = LinkMedium.SATELLITE_LEO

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

def test_concurrent_flock_seqlock_readers_see_consistent_correlated_snapshots():
    """Case 2: Proves reader achieves valid_reads > 0 with monotonic seq & correlated fields."""
    with open(SHM_TEST, "wb") as f:
        f.truncate(4096)

    writer = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    reader = UniversalLinkAmplifier(shm_bus_path=SHM_TEST)
    stop = threading.Event()

    valid_reads = 0
    inconsistent_snapshots = []
    non_monotonic_seqs = []

    def reader_loop():
        nonlocal valid_reads
        last_seq = 0
        while not stop.is_set():
            snap = reader.read_from_shared_bus()
            if snap is None:
                continue
            valid_reads += 1
            if snap["seq"] < last_seq:
                non_monotonic_seqs.append((last_seq, snap["seq"]))
            last_seq = snap["seq"]

            med = LinkMedium[snap["medium"]]
            expected_prefetch = LINK_PROFILES[med].recommended_prefetch_pages
            if snap["prefetch_pages"] != expected_prefetch:
                inconsistent_snapshots.append(snap)

    t = threading.Thread(target=reader_loop, daemon=True)
    t.start()

    media_cycle = [
        LinkMedium.FIBER_ETHERNET,
        LinkMedium.WIFI_MESH,
        LinkMedium.CELLULAR_5G,
        LinkMedium.SATELLITE_LEO,
    ]
    writer.manual_lock = True
    for i in range(400):
        writer.locked_medium = media_cycle[i % len(media_cycle)]
        writer.ewma_rtt_ms = 10.0 + (i * 0.25)
        writer.sync_to_shared_bus()

    stop.set()
    t.join(timeout=1.0)
    writer.close()
    reader.close()
    os.unlink(SHM_TEST)

    assert valid_reads > 0, "Reader never observed a valid snapshot"
    assert len(non_monotonic_seqs) == 0, f"Sequence regressed: {non_monotonic_seqs}"
    assert len(inconsistent_snapshots) == 0, f"Torn cross-field payload: {inconsistent_snapshots}"

@pytest.mark.asyncio
async def test_replay_epoch_reordering_nic_reroute_and_window_dedup():
    """Case 3: Verifies NIC reroute on live-injected dead socket, valid-MAC epoch rejection, and 128-page dedup."""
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

    loop = asyncio.get_running_loop()
    bonder.attach_to_loop(loop)

    # Inject closed socket AFTER attach_to_loop so sock_sendto raises OSError and reroutes to 'lo'
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dead_sock.close()
    bonder.sockets = {"dead0": dead_sock, "lo": bonder.sockets["lo"]}

    pkt_p200_s5 = struct.pack("!QHHBI", 200, 5, 74, 0, 1) + b"\xAA" * 16
    pkt_p200_s0 = struct.pack("!QHHBI", 200, 0, 74, 0, 2) + b"\xBB" * 16
    pkt_p201_s0 = struct.pack("!QHHBI", 201, 0, 74, 0, 3) + b"\xCC" * 16

    await bonder.send_amplified_burst([pkt_p200_s5, pkt_p201_s0, pkt_p200_s0], data_shard_count=64)
    assert bonder.nic_errors["dead0"] >= 1

    await asyncio.sleep(0.02)
    while True:
        try:
            wire_pkt, _ = srv.recvfrom(2048)
            verified = bonder._verify_and_dedup(wire_pkt)
            if verified is not None:
                received.append(verified)
            assert bonder._verify_and_dedup(wire_pkt) is None
        except BlockingIOError:
            break

    assert len(received) == 3

    # Valid BLAKE2s MAC with wrong session_epoch -> specifically tests epoch check
    bad_epoch_framed = struct.pack("!I", bonder.session_epoch ^ 0x12345678) + pkt_p201_s0
    bad_epoch_tag = hashlib.blake2s(bad_epoch_framed, key=bonder.auth_key, digest_size=AUTH_TAG_BYTES).digest()
    assert bonder._verify_and_dedup(bad_epoch_framed + bad_epoch_tag) is None

    # Stale page_id behind 128-page replay window (201 - 128 = 73 -> page 10 rejected)
    stale_pkt = bonder._sign_packet(struct.pack("!QHHBI", 10, 0, 74, 0, 4) + b"\xDD" * 16)
    assert bonder._verify_and_dedup(stale_pkt) is None

    # Boundary check: pump > 8,192 shards (128 pages * 74 shards = 9,472) and verify first shard is still deduplicated
    first_in_window = bonder._sign_packet(struct.pack("!QHHBI", 300, 0, 74, 0, 1) + b"\xEE" * 16)
    assert bonder._verify_and_dedup(first_in_window) is not None
    for pid in range(300, 428):
        for sidx in range(74):
            if pid == 300 and sidx == 0:
                continue
            sp = bonder._sign_packet(struct.pack("!QHHBI", pid, sidx, 74, 0, 1) + b"\xEE" * 16)
            assert bonder._verify_and_dedup(sp) is not None
    # Still inside 128-page window (427 - 128 = 299 <= 300) -> must still be deduplicated!
    assert bonder._verify_and_dedup(first_in_window) is None

    bonder.close()
    srv.close()

class _StubDrive:
    """Watchdog stand-in: only the attributes the watchdog touches.

    evaluate_failover_tier raises if called — under the manual tier
    lock the watchdog must adopt the locked tier, never evaluate.
    """
    def __init__(self):
        self.current_tier = None
        self.cloud_healthy = False
        self.last_cloud_rtt_ms = 25.0

    def evaluate_failover_tier(self, **kwargs):
        raise AssertionError("watchdog evaluated the tier under a manual lock")


class _StubEvictor:
    def __init__(self):
        self.lru = {}


def _make_watchdog_bus(path: str, selector_pages: int):
    """Fresh bus file + mmap with the launcher header packed:
    stage 0, tier manually locked to TIER_0, dispatch CONTINUOUS_STREAM,
    selector requesting `selector_pages`."""
    import mmap as _mmap
    with open(path, "wb") as f:
        f.truncate(4096)
    fd = os.open(path, os.O_RDWR)
    bus = _mmap.mmap(fd, 4096)
    struct.pack_into(
        "<IIII", bus, 0,
        0,
        0x80000000 | int(FailoverTier.TIER_0_CLOUD_QUIC),
        3,
        selector_pages,
    )
    bus.flush()
    return fd, bus


async def _run_watchdog_ticks(bus, prefetcher, amplifier, seconds: float = 0.3):
    stop = asyncio.Event()
    task = asyncio.create_task(
        link_health_watchdog(
            _StubDrive(), prefetcher, _StubEvictor(), bus, stop,
            interval_sec=0.05, amplifier=amplifier,
        )
    )
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
async def test_watchdog_depth_capped_by_amplifier():
    """Case 4: selector requests 16 pages; the amplifier's published
    cap (CELLULAR_5G profile = 6) wins — effective depth is the cap."""
    fd, bus = _make_watchdog_bus(SHM_WD_TEST, selector_pages=16)
    writer = UniversalLinkAmplifier(shm_bus_path=SHM_WD_TEST)
    writer.manual_lock = True
    writer.locked_medium = LinkMedium.CELLULAR_5G
    writer.sync_to_shared_bus()

    reader = UniversalLinkAmplifier(shm_bus_path=SHM_WD_TEST)
    prefetcher = AIPagePrefetcher(lookahead_depth=8, max_cache_pages=64)
    await _run_watchdog_ticks(bus, prefetcher, reader)

    assert prefetcher.lookahead_depth == LINK_PROFILES[LinkMedium.CELLULAR_5G].recommended_prefetch_pages == 6
    reader.close()
    writer.close()
    bus.close()
    os.close(fd)
    os.unlink(SHM_WD_TEST)


@pytest.mark.asyncio
async def test_watchdog_fails_closed_on_torn_amplifier_block():
    """Case 5: a torn amplifier block (valid magic, odd sequence —
    a write in progress) is rejected by the seqlock reader, and the
    watchdog fails closed: depth 0 despite the selector asking 16."""
    fd, bus = _make_watchdog_bus(SHM_WD_TEST, selector_pages=16)
    struct.pack_into("<II", bus, AMP_SHM_OFFSET, AMP_SHM_MAGIC, 1)  # odd seq = torn
    bus.flush()

    reader = UniversalLinkAmplifier(shm_bus_path=SHM_WD_TEST)
    assert reader.read_from_shared_bus() is None

    prefetcher = AIPagePrefetcher(lookahead_depth=8, max_cache_pages=64)
    await _run_watchdog_ticks(bus, prefetcher, reader)

    assert prefetcher.lookahead_depth == 0
    reader.close()
    bus.close()
    os.close(fd)
    os.unlink(SHM_WD_TEST)
