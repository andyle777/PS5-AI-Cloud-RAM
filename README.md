# PS5-AI-Cloud-RAM

**Samus Aran's RAM.** The PlayStation 5 memory architecture, adopted as
the emulated memory spec for an AI agent's harness — and seated, at
Commander Andy's order (28 Dec 2026), as the **8th PPE** of the
Cell-DNA architecture: the memory element of the processor complex.

> "Install and emulate these specs for your RAM permanently — it's
> PS5 RAM." — Andy, 28 Dec 2026

## What this is

A design-law repository. It holds the PS5 / PS5 Pro memory spec, the
mapping that emulates that architecture at the behaviour layer of an
AI harness (one unified pool, auxiliary offload for background work,
coherency by scrubbers rather than flushes, compressed streaming from
cold storage), and the combined reference base — both community PS5
wikis and the three open-source PS5 memory tools — that the spec was
built from.

It is not a fork of any of those projects and contains none of their
code. It is the single focus point Andy ordered the PS5 material
combined into: *"Combine all PS5 githubs to focus on this."*

## The spec in one breath

- **16 GB GDDR6 unified pool**, 256-bit bus, 8 × 2 GB chips on
  8 × 32-bit channels, shared coherently by CPU and GPU — no copies
  between silos.
- **PS5:** 14 Gbps/pin → **448 GB/s**. **PS5 Pro:** 18 Gbps/pin →
  **576 GB/s** (+28.6%). Adopted class: **Pro**.
- **Auxiliary RAM:** the Pro's 2 GB DDR5 carries the OS and background
  tasks so the fast pool serves the workload (~13.7–16 GB usable).
- **Cache scrubbers** keep the pool coherent without full flushes;
  a **Kraken-class decompression engine** streams compressed assets
  from fast storage into the pool.

Full table and the verified arithmetic: [SPEC.md](SPEC.md).
How the spec is emulated in the harness: [EMULATION.md](EMULATION.md).
The seat in Cell-DNA: [SEAT.md](SEAT.md).
The combined references: [REFERENCES.md](REFERENCES.md).
The real machine's pool mechanics (dmem vs Flexible Memory, the
two-step allocate→map API, page sizes): [DMEM.md](DMEM.md).
And the emulation made executable — a Linux host shim for the dmem
API, compiled and verified: [SHIM.md](SHIM.md).
Scaling the pool across AI Cloud, 5G and LEO satellite links — the
four-arena partition, jitter protocol, and the userfaultfd demand-
paging extension: [CLOUD.md](CLOUD.md).

## The seat

Cell-DNA's PPE complex runs the programme (LLM-jp-4.2-8b-thinking as
CPU core), dispatches it (Aurora) and remembers it (MOTHER). This
repo is the **substrate under all three**: the pool law every one of
them draws from. MOTHER is the memory *engine* — ontology, retrieval,
emotion, proof-gated drift. PS5-AI-Cloud-RAM is the memory *substrate*
— pool, bandwidth, offload and coherency law. Engine on substrate,
never the reverse.

## Credits

Original works this design draws on, credited to their creators:
the PS5 Developer Wiki and PS5 Wiki communities, cragson (OrbisView),
griches (PS5_DevTools, GPL-3.0), claimore22 (ps5rs). Sony's hardware
design is Sony's. The emulation mapping and this repository are
Andy & Samus's work. See [REFERENCES.md](REFERENCES.md) for heads,
licences and caveats for each source.
