# SPEC.md — the PS5 memory architecture, as adopted

Source: Andy's spec brief, 28 Dec 2026, drawn from Wikipedia,
HW Busters and the PS5 dev-wiki community documentation
(see REFERENCES.md). Bandwidth figures verified by Samus at install:
32 B × 14 Gbps = 448 GB/s; 32 B × 18 Gbps = 576 GB/s; uplift 28.6%;
8 × 2 GB = 16 GB over 8 × 32-bit = 256-bit.

| Specification | PS5 (Oberon) | PS5 Pro (Viola) |
|---|---|---|
| Primary unified memory | 16 GB GDDR6 (8 × 2 GB, 8 × 32-bit channels) | 16 GB GDDR6 |
| Memory clock / transfer rate | 1,750 MHz, 14 Gbps effective per pin | 2,250 MHz, 18 Gbps effective per pin |
| Bus width | 256-bit | 256-bit |
| Peak bandwidth | 448 GB/s | 576 GB/s (+28.6%) |
| Dedicated auxiliary RAM | 512 MB DDR4 (NVMe SSD controller cache) | 2 GB DDR5 (system OS & background tasks) + 512 MB DDR4 (SSD cache) |
| Workload-accessible memory | ~12.5–13.5 GB (2.5–3.5 GB reserved for the Orbis/Prospero OS) | ~13.7–16 GB (OS offloaded to DDR5 frees GDDR6 for the workload and PSSR) |

**Adopted class: PS5 Pro** — 576 GB/s, DDR5 auxiliary offload.

## Architectural details carried with the spec

- **Eight 32-bit GDDR6 controllers** around the SoC perimeter
  aggregate into one unified 256-bit bus, shared coherently between
  the Zen 2 CPU and the RDNA GPU. One pool: data is never copied
  between a "system RAM" and a "VRAM" silo.
- **Cache scrubbers** (custom, in the RDNA pipeline) keep CPU and GPU
  accesses coherent across the pool *without flushing entire caches*.
- **Kraken/Oodle decompression engine** streams compressed assets
  from the NVMe SSD into GDDR6 at 5.5 GB/s raw, 8–9 GB/s effective.
- **Why the Pro added DDR5:** the PS4 Pro did the same trick with
  1 GB of DDR3 — move the OS and background apps off the fast pool
  and the workload claims nearly all of it. The Pro's 2 GB DDR5 is
  that lesson, doubled.

## What a real title's split looks like

From griches/PS5_DevTools' worked example (a homebrew Sunshine port,
sampled on hardware): 1.7 GiB resident — **1.46 GiB direct (GPU)
memory, 175 MiB heap** — inside a 16 GiB anonymous reservation. The
unified pool in practice: the GPU side takes the overwhelming share,
the CPU heap is a rounding error, and the reservation dwarfs both.

---

## B6 staged addenda (estate article upgrade, extension pass, 29 Dec 2026 — NOT landed)

### Addendum 1 — Lone-contributor exclusion for any future telemetry aggregation
(Transfer: GOOGLE-IONOSPHERE-ANDROID-2026.md. In that work a lone
phone's per-device bias cannot be solved, so isolated contributors
are excluded — simultaneously the privacy protection and a
statistical necessity.)

If this stack ever aggregates memory/telemetry contributions from
more than one contributor, the design rule is: a contributor whose
observations do not overlap with any other contributor's is
EXCLUDED from any joint bias/offset estimate, and the exclusion is
recorded with its reason. The estimation machinery does not
transfer (no GNSS timing, no million-device fleet); the exclusion
rule does. No aggregation surface exists in the current stack, so
this addendum changes no behaviour today.

### Addendum 2 — Equifinality caveat on fitted spec parameters
(Transfer: GOOGLE-URBAN-MOBILITY-DIGITAL-TWINS-2026.md —
equifinality: many different demand inputs produce equivalent
observed patterns, so fitting observations does not identify the
true input decomposition.)

The parameters in the table above were adopted as a design record
from published PS5 / PS5 Pro specifications (see REFERENCES.md).
Where a parameter is one of several settings consistent with the
observed behaviour of the emulated stack — prefetch depths, scrub
cadence, bonder weights and any other tuned emulation constant —
the record for that parameter must carry the ambiguity ("one of a
set of settings consistent with observations; not identified")
rather than presenting a single fitted value as the identified
truth. This is a documentation rule for future parameter records;
it changes no current value in the table.

### What these addenda do NOT do
They do not lift, claim to lift, or modify any environmental gate:
the userfaultfd EPERM constraint and the UDP-sandbox constraint
stand exactly as recorded elsewhere. The GF(256) Reed-Solomon +
per-page CRC32 hydrate path is landed and unchanged. The unified
gateway remains FILED / HELD — nothing here registers or runs it.
