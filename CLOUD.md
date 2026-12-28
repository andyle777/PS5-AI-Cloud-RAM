# CLOUD.md — Scaling the unified pool across AI Cloud, 5G and LEO links

*Design filed 28 Dec 2026 from Andy's draft; adjudicated by Samus before
filing. Corrections are recorded in place, not laundered.*

The problem: the 16 GB GDDR6 pool runs at 448 GB/s (base) / 576 GB/s
(Pro) with ~100–200 ns latency. The links that would feed it from a
cloud run at 15–300 Mbps with 20–80 ms of jittery round-trip. The
memory pipeline therefore splits into three tiers — local GDDR6
residency, cloud-streamed pages/weights, and jitter-resilient
transport buffers — and never lets a network stall starve local
execution.

## The gap, measured (correction to the draft)

The draft's headline says "nine orders of magnitude". The arithmetic
does not carry it:

- Bandwidth: 576 GB/s ÷ (15 Mbps in bytes) = 3.07×10⁵ — **~5.5 orders
  of magnitude**; against 300 Mbps, 1.54×10⁴ (~4.2).
- Latency: 80 ms ÷ 100 ns = 8×10⁵ — **~5.9 orders**.

Five and a half orders is still a chasm; it just isn't nine. The
design below does not depend on the larger figure.

| Tier | Peak bandwidth | RTT | Notes |
|---|---|---|---|
| Internal bus (GDDR6) | 448 / 576 GB/s | ~100–200 ns | Coherent via cache scrubbers |
| NVMe + Kraken DMA | 5.5 GB/s raw, 8–9 compressed | < 1 ms | Decompression into GDDR6, CPU-free |
| 5G (sub-6 / mmWave) | 50–800 Mbps (6–100 MB/s) | 15–45 ms | Variable uplink; handoff jitter |
| LEO (Starlink) | 80–400 Mbps down / 10–40 up | 20–60 ms, spikes 80+ | ~15 s beam handoffs, CGNAT, weather drops |

## The four arenas (inside the dmem pool)

| Arena | Size | Mapping | Holds |
|---|---|---|---|
| Hot local resident | 8.0 GiB | 2 MiB superpages, WB_ONION | KV-cache blocks, local SLM layers, render targets, live state — nothing that can wait on a satellite RTT |
| Compressed staging ring | 2.0 GiB | WC_GARLIC | Inbound compressed chunks awaiting decompression into dmem |
| Cloud-backed demand-paged | 2.0 GiB | 64 KiB pages + userfaultfd | A 64+ GiB virtual space windowed onto 2 GiB physical; predictive prefetch 300–500 ms ahead hides beam handoffs |
| Network ring & jitter buffer | 128 MiB | pinned | FEC parity + frames; a tower switch or handoff drops nothing |

**Slack check (Samus):** the arenas total **12.125 GiB** — inside the
base pool's 12.1875 GiB with only **64 MiB to spare**, and inside the
Pro pool's 13.375 GiB with 1.25 GiB to spare. On a base machine the
partition is exact-fit; any arena growth comes out of the hot arena
or not at all.

## Jitter survival (protocol rules)

- **CGNAT (NAT Type 3):** no direct peer sessions on residential
  satellite; route via a WireGuard/QUIC relay or IPv6.
- **QUIC unreliable datagrams + FEC:** page deltas and tensor
  activations with 15–20% Reed-Solomon / RaptorQ parity — reconstruct
  a lost page on arrival instead of waiting ~50 ms for a retransmit.
- **MTU clamp 1450 bytes:** satellite encapsulation + 5G GTP-U shrink
  the effective packet; clamping prevents fragmentation stalls.
- **Prefetch, never fault-and-wait:** no shader or CPU thread blocks
  on a synchronous cloud fetch; the predictive router requests MoE
  experts / world cells 5–10 frames (80–160 ms at 60 fps — the draft's
  figures check) ahead of execution.

## The shim extension (`shim/ps5_cloud_dmem.c`)

userfaultfd demand paging over the cloud arena: register the arena
(`UFFDIO_REGISTER_MODE_MISSING`), poll the fd on the network thread,
hydrate a faulted 64 KiB page with `UFFDIO_COPY` once it has arrived
and decompressed. Verified state:

- Compiles clean: `gcc -O2 -Wall -c` (this VM, 28 Dec 2026).
- Runtime probe on this VM: registration returns **EPERM** —
  `vm.unprivileged_userfaultfd=0` and the process holds no
  CAP_SYS_PTRACE. That is an environment gate, not a code defect; the
  registration path is the standard one and runs where the sysctl or
  the capability allows it.
- One guard added at filing (draft had none): arena base and length
  must be 64 KiB multiples, because hydration rounds fault addresses
  down to 64 KiB and copies a full page — see the file header.
- The streamer + prefetcher (`shim/cloud_dmem_streamer.py`) was
  filed 28 Dec 2026 and adjudicated by running it: **prefetcher
  verified** (66.7% hit rate on its own trace, matching a hand
  trace); **FEC codec FAILED its own self-test** — it is a
  single-erasure scheme, not the (56,48) Reed-Solomon claimed, and
  with 2+ data shards lost it returns silently wrong bytes. Full
  record in the file header. **Do not wire it into the hydrate path**
  until the codec is replaced with true GF(256) Reed-Solomon.
  Still open at that point: the codec fix, and the server-side
  page responder.
- The ctypes bridge (`shim/ps5_uffd_bridge.py` + the
  `ps5_poll_uffd_fault` helper appended to the C shim) was filed
  28 Dec 2026 and verified to the syscall boundary: the .so builds
  clean and exports all three entry points; the poll helper parses
  crafted fault messages exactly (address masked to 64 KiB, EAGAIN
  and non-fault events handled); bridge construction reaches
  registration and stops at this VM's EPERM gate. Two flags in the
  file header: the entrypoint's mmap alignment is practical, not
  contractual; and **the fence above applies to the bridge too** —
  it hydrates whatever the streamer hands it, with no integrity
  check, so it stays unwired live until the codec fix + a real
  per-page CRC land.

## The stack as filed (28 Dec 2026, evening)

All components are in `shim/`, each carrying its own adjudication
header with the evidence:

- `cloud_dmem_streamer.py` — UDP transport + prefetcher (prefetcher
  verified; codec single-erasure, silent corruption at 2+ losses).
- `cloud_dmem_server.py` — page responder. In-process end-to-end
  (server encode chained into client reassembly, 20 pages per run):
  **0% loss → 20/20 exact; 2% → 13 exact / 7 corrupt; 8% → 1 exact /
  18 corrupt / 1 missing.** The draft's "reconstructs every page
  cleanly at 8%" does not survive contact with its own code.
- `ps5_uffd_bridge.py` + `ps5_cloud_dmem.c` — verified to the syscall
  boundary; EEXIST contention patch applied and unit-tested; the C
  hydrate now surfaces both UFFDIO_COPY result channels.
- `quic_dmem_transport.py` — aioquic API surface verified against
  1.10.0; inherits the codec defect (AEAD authenticates datagrams,
  not reconstructions).
- `quic_0rtt_tickets.py` — ticket stores sound; the draft's config
  wiring does not match aioquic 1.10.0 (callbacks belong to
  serve()/connect(); client resumes via configuration.session_ticket)
  and its pickle-to-/dev/shm persistence is a code-execution surface
  — both flagged in the file, neither folded in silently.
- `test_cloud_dmem_worker.py`, `test_uffd_contention.py` — filed for
  a capable host; both are gated here (userfaultfd EPERM; UDP sends
  denied by the sandbox — each proven separately).

**The one gate for the whole stack** was replacing the rotate/XOR
codec with true GF(256) Reed-Solomon plus a per-page CRC before
hydration. **That gate is now LIFTED (28 Dec 2026, Andy's tap):**
`shim/fec_rs.py` implements a systematic GF(256) Reed-Solomon —
(56,48) on the UDP geometry, (74,64) on the QUIC geometry — and
CRC32(page) rides in every shard header, verified before any page
is released; a mismatch withholds the page and counts a failure.
Evidence (this VM): all 56 single losses and all 1,540 loss pairs
reconstruct byte-exact; 300 random 3–8-loss patterns exact; 150
random 1–10-loss patterns exact on the QUIC geometry; 9 losses
fail loudly (None); a single flipped byte is caught by CRC at 0
and at 4 losses. The in-process end-to-end that previously failed
now reads **20/20 exact at 0%, 2% and 8% loss** (was 20/13/1).
Encode 2.53 ms/page, 6-loss decode 3.39 ms/page. The streamer's
own self-test — the one that failed on arrival — passes.
What remains gated is environmental, not correctness: userfaultfd
registration is EPERM on this VM, UDP sends are sandbox-denied,
and no MCP server from this repo is registered without Andy's
explicit call (the merged VU1 gateway in particular stands held
under the standing vu1_mcp_server ruling).
