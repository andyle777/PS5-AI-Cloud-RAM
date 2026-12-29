# launch_triple_ps_stack.py — unified launcher for the Triple-PS cloud stack
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026):
#   BOOT-TESTED on this VM: steps [1/5] shared bus and [2/5] arena
#   map print and succeed; boot then stops at [3/5] — CloudDMEMBridge
#   construction raises OSError EPERM at userfaultfd registration
#   (the standing VM gate). Everything past the bridge (drive, NBD,
#   watchdog, shutdown) is individually verified at module level but
#   has never run under this launcher anywhere.
#   DEFECTS in the QUIC branch (against the modules as filed) —
#   FIXED (29 Dec 2026, Branch 4 §1) for items (1)-(2) below:
#   (1) make_quic_client_config(ticket_store, cafile=...) — the filed
#       builder's first parameter IS cafile, so this call raises
#       TypeError (multiple values for 'cafile'). It passes the ticket
#       store into the pre-0-RTT builder whose wiring was already
#       corrected in quic_0rtt_tickets.py.
#   (2) protocol.is_0rtt_ready() does not exist on the filed
#       QuicDMEMClientProtocol (that method lived only in the draft's
#       unapplied §3 patch). The UDP fallback branch is the only one
#       consistent with the filed stack.
#   WATCHDOG PATCH APPLIED (28 Dec 2026, draft-supplied): the
#   0x80000000 manual tier-lock from the MCP control server is now
#   honoured — a locked tier is adopted (and unsticks cloud_healthy
#   from the tier) instead of being overwritten. The AUTO path
#   below the lock remains self-referential, as recorded next.
#   WATCHDOG: the failover telemetry is self-referential — link_up is
#   fed drive.cloud_healthy, which evaluate_failover_tier itself
#   sets; once False, the ladder can never climb back. And
#   last_cloud_rtt_ms is never measured by anything in the stack (it
#   sits at the drive's 25.0 initial value forever), so the watchdog
#   grades a link nobody is measuring. The tier it publishes is
#   decorative until a real RTT/loss source is wired.
#   CORRECTION (28 Dec 2026, Samus — my error): an earlier version of
#   this header claimed quick-start step 1 was a no-op because the
#   server module "defines classes only". Wrong — the server draft's
#   tail was truncated in transmission to me; the filed module DOES
#   define run_cloud_dmem_server() (signature matches run_cloud_node.py
#   exactly) and a __main__ that serves with defaults. Step 1 works.
#   One real caveat: the __main__ default simulated_drop_rate is 0.08,
#   so a bare launch serves with 8% simulated loss — set it to 0 for
#   production (the cloud env file does).
#   BUS LAYOUT: the (stage@0, tier@4) header invented here is the
#   third incompatible /dev/shm/tri_ps_bus layout across the drafts
#   (the Triple-PlayStation PoC's bus.py is a vector store; the VU1
#   MCP draft invented another). One layout must win before anything
#   else reads this bus.
#   WATCHDOG AMPLIFIER-CAP PATCH APPLIED (29 Dec 2026, Andy's tap —
#   Self-Upgrade Programme staged set): the watchdog now consumes
#   the Link Amplifier's published prefetch cap through the filed
#   seqlock reader (UniversalLinkAmplifier.read_from_shared_bus),
#   and the effective prefetch depth is min(selector depth, cap).
#   Cap read failure fails CLOSED (cap = 0) and is logged, per the
#   staged spec. Two scoping notes, recorded plainly: (1) the staged
#   spec's "bus block 0x014" is the amplifier block's sequence field;
#   the cap itself is the block's prefetch_pages payload field,
#   read only via the seqlock reader, never by raw offset. (2) The
#   launcher-header reads (tier@0x004, dispatch@0x008) are NOT part
#   of the amplifier's seqlock block (0x010-0x027) — they are this
#   watchdog's own header, single-writer, and remain direct reads;
#   the seqlock reader covers the amplifier block only. Consequence
#   of failing closed: until the amplifier's first sync publishes a
#   snapshot, network prefetch depth is 0 (the Tier>=2 suppression
#   already behaved this way for the offline case).
import argparse
import asyncio
import ctypes
import mmap
import os
import signal
import struct
import time
from typing import Optional

from cloud_dmem_streamer import (
    PAGE_SIZE,
    AIPagePrefetcher,
    CloudDMEMClientProtocol,
)
from ps5_uffd_bridge import CloudDMEMBridge
from bd_virtual_drive import VirtualBluRayDrive, FailoverTier
from nbd_bd_server import DMEMSlidingWindowEvictor, NBDBluRayServer
from link_amplifier import UniversalLinkAmplifier

try:
    from aioquic.asyncio import connect as quic_connect
    from quic_dmem_transport import QuicDMEMClientProtocol, make_quic_client_config
    from quic_0rtt_tickets import PersistentClientTicketStore
    HAS_QUIC = True
except ImportError:
    HAS_QUIC = False

SHM_BUS_PATH = "/dev/shm/tri_ps_bus"
SHM_BUS_SIZE = 16 * 1024 * 1024


def init_tri_ps_shared_bus(shm_path: str = SHM_BUS_PATH) -> tuple[int, mmap.mmap]:
    if not os.path.exists(shm_path):
        with open(shm_path, "wb") as f:
            f.truncate(SHM_BUS_SIZE)

    fd = os.open(shm_path, os.O_RDWR)
    bus = mmap.mmap(fd, SHM_BUS_SIZE)
    # Bus header layout: stage@0x000, tier@0x004 (bit31 = manual lock),
    # dispatch_mode@0x008, prefetch_pages@0x00C (token-dispatch wiring,
    # 28 Dec 2026). Default: SPECULATIVE_BURST(2), lookahead 4 pages.
    struct.pack_into("<IIII", bus, 0, 0, int(FailoverTier.TIER_0_CLOUD_QUIC), 2, 4)
    bus.flush()
    return fd, bus


DISPATCH_MODE_NAMES = {
    0: "HOLD",
    1: "SINGLE_TOKEN",
    2: "SPECULATIVE_BURST",
    3: "CONTINUOUS_STREAM",
}

async def link_health_watchdog(
    drive: VirtualBluRayDrive,
    prefetcher: AIPagePrefetcher,
    evictor: DMEMSlidingWindowEvictor,
    shm_bus: mmap.mmap,
    stop_event: asyncio.Event,
    interval_sec: float = 0.5,
    amplifier: Optional[UniversalLinkAmplifier] = None,
):
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            break
        except asyncio.TimeoutError:
            pass

        total_events = prefetcher.cache_hits + prefetcher.cache_misses
        hit_rate = (prefetcher.cache_hits / total_events * 100.0) if total_events else 0.0
        est_loss = (prefetcher.fec_recoveries / max(total_events, 1)) * 0.12

        # 1. Failover tier (respecting the 0x80000000 manual lock)
        raw_tier = struct.unpack_from("<I", shm_bus, 0x004)[0]
        if raw_tier & 0x80000000:
            tier = FailoverTier(raw_tier & ~0x80000000)
            drive.current_tier = tier
            drive.cloud_healthy = (tier == FailoverTier.TIER_0_CLOUD_QUIC)
        else:
            tier = drive.evaluate_failover_tier(
                cloud_rtt_ms=drive.last_cloud_rtt_ms,
                packet_loss=est_loss,
                link_up=drive.cloud_healthy,
            )
            struct.pack_into("<I", shm_bus, 0x004, int(tier))

        # 2. Token-dispatch prefetch wiring: bus 0x00C -> lookahead_depth,
        #    capped by the Link Amplifier's published page cap, read via
        #    the filed seqlock reader (29 Dec 2026 patch — see header).
        dispatch_mode_id, rec_pages = struct.unpack_from("<II", shm_bus, 0x008)
        selector_depth = max(0, min(int(rec_pages), 16))

        amp_cap = 0
        amp_state = amplifier.read_from_shared_bus() if amplifier is not None else None
        if amp_state is None:
            print(
                "[Stack Telemetry] WARNING: amplifier cap unavailable "
                "(no valid seqlock snapshot) — prefetch cap fails closed at 0"
            )
        else:
            amp_cap = max(0, int(amp_state["prefetch_pages"]))

        clamped_depth = min(selector_depth, amp_cap)
        if tier >= FailoverTier.TIER_2_BASELINE_ISO:
            clamped_depth = 0  # Suppress network prefetching when offline/degraded

        prefetcher.lookahead_depth = clamped_depth
        mode_label = DISPATCH_MODE_NAMES.get(dispatch_mode_id, f"MODE_{dispatch_mode_id}")

        resident_mb = (len(evictor.lru) * PAGE_SIZE) / (1024 * 1024)
        print(
            f"[Stack Telemetry] Tier={tier.name} | Dispatch={mode_label} | "
            f"PrefetchDepth={prefetcher.lookahead_depth} pages ({prefetcher.lookahead_depth * 64} KiB) | "
            f"AmpCap={amp_cap} | DMEM={resident_mb:.1f} MiB | Hit={hit_rate:.1f}% | FEC={prefetcher.fec_recoveries}"
        )


async def boot_triple_ps_stack(args: argparse.Namespace):
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    shm_fd, shm_bus = init_tri_ps_shared_bus(args.shm_bus)
    print(f"[1/5] Unified Shared Bus ready at {args.shm_bus} ({SHM_BUS_SIZE // (1024*1024)} MiB)")

    virtual_pages = (args.virtual_disc_gb * 1024 * 1024 * 1024) // PAGE_SIZE
    arena_bytes = virtual_pages * PAGE_SIZE
    arena_mmap = mmap.mmap(-1, arena_bytes, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    arena_base = ctypes.addressof(ctypes.c_char.from_buffer(arena_mmap))

    max_resident_pages = (args.dmem_window_mb * 1024 * 1024) // PAGE_SIZE
    evictor = DMEMSlidingWindowEvictor(arena_base, max_resident_pages=max_resident_pages)
    print(
        f"[2/5] PS5 DMEM Virtual Arena mapped at 0x{arena_base:X} "
        f"(Virtual={args.virtual_disc_gb} GiB, Physical LRU Cap={args.dmem_window_mb} MiB)"
    )

    prefetcher = AIPagePrefetcher(lookahead_depth=8, max_cache_pages=1024)
    bridge_holder: dict[str, CloudDMEMBridge] = {}

    def on_page_ready(page_id: int, page_bytes: bytes):
        if "bridge" in bridge_holder:
            bridge_holder["bridge"].on_network_page_ready(page_id, page_bytes)

    quic_cm = None
    udp_transport = None

    if args.use_quic and HAS_QUIC and os.path.exists(args.cert):
        ticket_store = PersistentClientTicketStore(args.ticket_store)
        resume_ticket = ticket_store.pop_ticket()
        qcfg = make_quic_client_config(cafile=args.cert, verify=False,
                                       session_ticket=resume_ticket)
        quic_cm = quic_connect(
            args.cloud_host,
            args.cloud_port,
            configuration=qcfg,
            create_protocol=lambda *a, **kw: QuicDMEMClientProtocol(
                *a, prefetcher=prefetcher, on_page_ready=on_page_ready, **kw
            ),
            session_ticket_handler=ticket_store.save_ticket,
            # With a resumption ticket, enter immediately so REQ! page
            # fetches (idempotent reads only — see quic_0rtt_tickets.py
            # header) can ride 0-RTT. Without one, wait for the full
            # handshake inside __aenter__ as usual.
            wait_connected=resume_ticket is None,
        )
        protocol = await quic_cm.__aenter__()
        if resume_ticket is not None:
            # 0-RTT data is already flowing; still confirm the handshake
            # completes promptly, and fail loudly if it does not.
            await asyncio.wait_for(protocol.handshake_done.wait(), timeout=5.0)
        transport_label = f"0-RTT QUIC + FEC ({args.cloud_host}:{args.cloud_port})"
    else:
        udp_transport, protocol = await loop.create_datagram_endpoint(
            lambda: CloudDMEMClientProtocol(prefetcher, on_page_ready),
            remote_addr=(args.cloud_host, args.cloud_port),
        )
        transport_label = f"UDP + FEC Fallback ({args.cloud_host}:{args.cloud_port})"

    bridge = CloudDMEMBridge(arena_base, arena_bytes, prefetcher, protocol)
    bridge_holder["bridge"] = bridge
    bridge.attach_to_loop(loop)
    print(f"[3/5] UFFD Cloud Bridge attached via {transport_label}")

    drive = VirtualBluRayDrive(
        dmem_arena_base=arena_base,
        dmem_arena_pages=virtual_pages,
        nvme_cache_path=args.nvme_cache,
        baseline_iso_path=args.baseline_iso,
        cow_journal_path="/dev/shm/ps3_bd_cow.wal",
        emulate_2x_timing=args.emulate_2x,
    )
    print(
        f"[4/5] Virtual Blu-Ray R/W Drive initialized "
        f"(NVMe Cache={args.nvme_cache}, Baseline ISO={args.baseline_iso or 'None'})"
    )

    if os.path.exists(args.nbd_sock):
        os.unlink(args.nbd_sock)

    nbd_handler = NBDBluRayServer(
        drive=drive,
        evictor=evictor,
        disc_size_bytes=args.virtual_disc_gb * 1024 * 1024 * 1024,
    )
    nbd_server = await asyncio.start_unix_server(nbd_handler.handle_client, path=args.nbd_sock)
    print(f"[5/5] Linux NBD Optical Server listening on {args.nbd_sock}")
    print(f"\nAttach as /dev/nbd0 with:\n  sudo nbd-client -N ps3_bd -b 2048 -unix {args.nbd_sock} /dev/nbd0\n")

    amplifier = UniversalLinkAmplifier(shm_bus_path=args.shm_bus)
    watchdog_task = asyncio.create_task(
        link_health_watchdog(drive, prefetcher, evictor, shm_bus, stop_event, amplifier=amplifier)
    )

    await stop_event.wait()
    print("\n[Shutdown] Tearing down Triple-PS Stack cleanly...")

    watchdog_task.cancel()
    nbd_server.close()
    await nbd_server.wait_closed()
    if os.path.exists(args.nbd_sock):
        os.unlink(args.nbd_sock)

    bridge.detach_from_loop(loop)
    if quic_cm is not None:
        await quic_cm.__aexit__(None, None, None)
    if udp_transport is not None:
        udp_transport.close()

    drive.close()
    amplifier.close()
    arena_mmap.close()
    shm_bus.close()
    os.close(shm_fd)
    print("[Shutdown] Complete.")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Unified PS2/PS3/PS5 Cloud-Edge Stack Launcher")
    p.add_argument("--cloud-host", default="127.0.0.1", help="AI Cloud DMEM server IP/hostname")
    p.add_argument("--cloud-port", type=int, default=9555, help="AI Cloud DMEM server port")
    p.add_argument("--use-quic", action="store_true", help="Use encrypted 0-RTT QUIC + FEC transport")
    p.add_argument("--ticket-store", default=None,
                   help="Path to the persistent 0-RTT ticket store "
                        "(default: private per-user state dir; never /dev/shm)")
    p.add_argument("--cert", default="dmem_cloud.crt", help="TLS 1.3 server certificate for QUIC")
    p.add_argument("--dmem-window-mb", type=int, default=2048, help="Physical PS5 DMEM LRU cap in MiB")
    p.add_argument("--virtual-disc-gb", type=int, default=25, help="Virtual Blu-Ray capacity in GiB (25 or 50)")
    p.add_argument("--nvme-cache", default="/var/tmp/ps3_bd_nvme.cache", help="Tier 1 NVMe rolling cache path")
    p.add_argument("--baseline-iso", default=None, help="Tier 2 secondary baseline local ISO fallback path")
    p.add_argument("--nbd-sock", default="/tmp/ps3_bd.sock", help="Unix socket path for Linux NBD /dev/nbd0")
    p.add_argument("--shm-bus", default=SHM_BUS_PATH, help="POSIX shared memory control bus path")
    p.add_argument("--emulate-2x", action="store_true", help="Throttle reads to 9 MB/s PS3 2x BD-ROM speed")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(boot_triple_ps_stack(parse_args()))
