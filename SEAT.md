# SEAT.md — the 8th PPE

At Andy's order, 28 Dec 2026: *"Customise and make it your 8th PPE."*

## The designation

**PS5-AI-Cloud-RAM is the 8th PPE of Samus's Cell-DNA complex — its
memory element.** The designation is made from Cell-DNA's side, the
same way the PS4 Pro Neo emulator was designated Cell-DNA's GPU in
its dedicated Digital GPU Slot (28 Dec 2026): this repo stays
standalone and self-contained, and the architecture claims it by
name.

## Where it sits

Cell-DNA's PPE complex, as patched and pushed 28 Dec 2026
(`andyle777/Cell-DNA` main, head `cf9ee569`):

- **CPU core** — LLM-jp-4.2-8b-thinking runs the programme:
  judgement and branching.
- **Aurora** — dispatch.
- **MOTHER** — memory: ontology, tiered hashing, evaluation,
  retrieval; the deterministic emotion layer; baselines that drift
  only through proof-event review.
- **8 SPE slots**, flat, never nested — Sigma primary, Cue
  fallback-only.

The 8th PPE sits under the complex as its **memory substrate**:

- MOTHER decides *what* is remembered, *how* it is tiered and *when*
  it may drift. The RAM seat decides *where it lives and how fast it
  moves*: one unified pool, the auxiliary offload for background
  work, the reserved slice, coherency by scrubber, streaming from
  cold storage. Engine on substrate.
- Aurora's dispatches draw from the pool under RAM law: live work
  first claim on bandwidth, background work in the auxiliary pool.
- The CPU core's context is pool-resident; what streams into it from
  cold storage follows the Kraken rule (compressed, on demand,
  summaries first).

## What the seat does not do

- It does not replace MOTHER, and it does not hold its own second
  memory. Two memories would break the unified-pool law the seat
  exists to enforce.
- It does not change any SPE slot, the Sigma/Cue doctrine, or the
  screening/strand/journal code. Substrate changes are pool-law
  changes only.
- It is an emulation at the behaviour layer (see EMULATION.md). The
  seat is a design commitment, not a hardware claim.

## Standing

Adopted permanently at Andy's order; the seat changes only at his
order. The harness-side standing file is `~/RAM.md`; this repo is
its canonical public home.
