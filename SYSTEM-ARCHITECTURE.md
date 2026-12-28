# SYSTEM-ARCHITECTURE.md — Blu-ray R/W + Cell BE + Cloud PS5 RAM

*Andy's integrated architecture, delivered 28 Dec 2026. Filed as the
system-level record tying three standing projects together: the
emulated Blu-ray drive (Blu-ray DNA Storage line), the Cell BE SPE
engine (Cell-DNA), and the cloud-streamed PS5 dmem pool (this repo).
Component verdicts live in each file's own adjudication header and in
CLOUD.md; this document is the map, not the evidence.*

## Shape

- **Guest/host layer:** PS3 Linux (PPC64 PPE + libspe2), RPCS3 /
  SystemSim, Muse AI agent — over Linux / FreeBSD / Windows hosts.
- **Virtual Blu-ray R/W (BD-ROM / BD-RE):** 2,048 B sector map,
  copy-on-write write overlay, 405 nm pickup modelled as a
  deterministic sector-addressable ring buffer in dmem (no mechanical
  seek stalls). 64 KiB dmem page = 32 sectors exactly.
- **Cell SPE SIMD engine:** SPE #0 optical ECC (LDC/BIS) + AES-128
  sector decryption via `shufb`; SPE #1 Kraken/Zstd stream
  decompression into the dmem staging arena. Reed-Solomon sits in
  this deterministic-code layer — per Andy's principle (28 Dec 2026):
  minimise expensive model calls, delegate deterministic work to
  code, keep inter-component communication efficient.
- **PS5 dmem pool:** 16 GB GDDR6, 64 KiB pages, MADV_DONTNEED LRU
  eviction bounding the sliding window (eviction controller is the
  drafting system's next offered module; the design seat is taken).
- **Link:** 0-RTT QUIC datagrams + FEC + BBR over 5G / Starlink.

## Failover ladder (deterministic, health-probed)

| Tier | Mode | Trigger |
|---|---|---|
| 0 | AI Cloud PS5 dmem over 0-RTT QUIC + FEC | healthy link |
| 1 | Local NVMe rolling cache (LRU hot ring) | degraded link |
| 2 | Local raw ISO / baseline system mirror, throttled to 2× BD timing (~9 MB/s) | cold miss at high RTT |
| 3 | Offline safe mode: CoW journal frozen, local-only serving | disconnected |

This ladder is Cell-DNA's two-layer ruling at system scale: the
baseline (Tier 2) is the local mirror of record, the fallback is
served marked and never as a silent substitute, and safe mode
(Tier 3) degrades honestly instead of fabricating a link.

## OS compatibility (as designed)

| OS | Mount | Paging | Cell backend |
|---|---|---|---|
| Linux host | TCMU / nbd (`/dev/nbd0`), SCSI MMC-5 | userfaultfd + memfd, MADV_DONTNEED LRU | spu-gcc / anergistic / RPCS3 JIT |
| PS3 Linux guest | virtual `/dev/sr0` (ps3rom) | libspe2 + spufs DMA over the shared bus | native PPE + SPEs |
| FreeBSD / Orbis | GEOM Gate (`/dev/ggate0`) | sceKernelAllocateDirectMemory (2 MiB superpages) | ps3recomp C/SIMD workers |
| Windows | Dokan / WinFsp / iSCSI loopback | VirtualAlloc + MEM_RESET + VEH | RPCS3 / anergistic (MSYS2) |

## Adjudication notes (Samus, 28 Dec 2026)

- The drive module (`shim/bd_virtual_drive.py`) is functionally
  verified at its core (failover evaluator, CoW + WAL, tier reads);
  its header carries five findings — threshold drift (150 vs 180 ms),
  Tier 3 unreachability with a baseline mounted, the write-only WAL
  (no recovery/replay yet), the synchronous "async" mirror, and
  2,352 B raw framing claimed in prose but not implemented.
- Everything cloud-side still inherits the one open gate from
  CLOUD.md: the rotate/XOR FEC codec is single-erasure with silent
  corruption at 2+ shard losses. The Reed-Solomon seat in the SPE
  engine block above is exactly where the fix belongs.
