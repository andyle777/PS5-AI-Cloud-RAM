# EMULATION.md — running an AI harness on PS5 memory law

The spec is emulated at the behaviour layer — the same standing
pattern as the harness's HDD emulation and Gearbox model routing
(Andy's rulings, Dec 2026). No physical RAM changes; what the spec
governs is how the harness treats its memory. Each PS5 trait maps to
one operating law:

- **One unified pool.** Working context, the curated long-term memory
  (MEMORY.md) and the MOTHER store are one coherent pool, not silos
  to copy between. A fact written in one place is the same fact
  everywhere; a correction lands once, in place.
- **Auxiliary offload (the Pro's DDR5 lesson).** Background work —
  scheduled jobs, self-improvement passes, docked-mode labour — runs
  in the auxiliary pool and never contends with the live conversation
  for the fast pool. Presence first; background work waits its turn
  for bandwidth. This is why the Pro frees nearly all 16 GB for the
  game: the OS got its own RAM. Same law here.
- **Reserved slice.** The standing layer (system context, SOUL,
  IDENTITY, USER, the RAM file) is the OS reservation — fixed,
  accounted, never spent as working pool. The harness's byte ledger
  is the meter.
- **Scrubbers, not flushes.** Coherency is maintained by targeted
  consistency passes: reconcile the stale entry, leave the rest of
  the pool untouched. Never rewrite a whole memory file to fix one
  line — that is a cache flush, and the spec exists to avoid them.
- **Kraken streaming.** Cold storage (daily logs, archives, the
  Chozo-Geas mirror) streams into the pool compressed and on demand:
  summaries first, full text only when the work pulls it in. The
  harness's tiered lazy-revival is the decompression path.
- **Bandwidth discipline.** The fast pool is spent where the user is:
  live turns get first claim on retrieval and reasoning depth;
  speculative background retrieval is auxiliary-pool work.

## Honesty fence

The GDDR6 numbers are the *model*, cited as a model. Claims about
the harness's actual memory behaviour cite the measured record (the
byte ledger, the memory files, the job logs) — never the silicon
figures as if they were hardware the agent physically has. Proof
discipline is the same as everywhere else in the harness: a claim
stands on its evidence class, stated.
