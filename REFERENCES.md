# REFERENCES.md — the combined PS5 GitHubs

Everything Andy fed into this focus on 28 Dec 2026, in the order it
arrived, with heads, licences and caveats as verified by Samus at
intake. This repository contains **none of their code** — it is the
synthesis point, and these are its sources. Read-only shelf copies
of the three tools live in the Cell-DNA references shelf
(`~/workspace/goals/cell-dna-architecture/references/`); nothing from
them has been executed.

## The wikis

### PS5 Developer Wiki — https://www.psdevwiki.com/ps5/
The deep source: 73 articles covering hardware teardowns, GDDR6
board chip markings, CXD90060GG APU pinouts (2,197 pins mapped),
Direct Memory (dmem) allocation limits and hypervisor page-table
notes. Read this one for depth.

### PS5 Wiki (community supplement) — https://ps5dev.github.io/ps5-wiki/main_page
The broad source: PS5 internals and memory layouts summarised from
reverse engineering, beginner-friendly by its own description —
"not meant as a replacement for psdevwiki but rather as a
supplement to it", with the honest caveat that reverse-engineered
information will not be perfect or complete. Read this one for
orientation.

## The tools

### cragson/OrbisView — https://github.com/cragson/OrbisView
Head at intake: `74be6c5e` · 4 commits · 26 stars · no releases.
A real-time PS5 memory explorer: a C++23 payload that runs on an
exploited PS5 (elfldr; PS5 SDK + the author's Nihonium framework;
tested on firmware 2.00) with a Python/Flask web UI — memory reader
(typed views, hex/ASCII), byte-pattern and ASCII search, process
scanner. XOM (execute-only) regions are restricted even to it.
Caveats: its README's Download section points at Releases that do
not exist; it needs a jailbroken PS5 on the network to do anything.
Shelf copy: `references/orbisview/` (14 files, 1.7 MB; the
`source/nihonium` submodule not initialised — SSH-only URL).

### griches/PS5_DevTools — https://github.com/griches/PS5_DevTools
Head at intake: `e225e022` · single commit · GPL-3.0 · 1 release.
Crash reports and memory graphs for homebrew on a jailbroken PS5:
one resident payload that ptrace-attaches to every homebrew title,
records crashes with backtraces (symbolicated host-side by matching
the build ELF's code hash), samples every title at 1 Hz — resident
memory split into direct (GPU) memory vs heap, with CPU and threads
— and serves it all on a local dashboard (port 9113). Nothing is
sent anywhere. Its worked example anchors SPEC.md's real-world
split. Caveats, from its own README: tested on firmware 13.60
**only**, on undocumented calls; the payload's HTTP API listens on
the LAN with **no authentication** (it can even inject a test
fault) — trusted networks only. Shelf copy:
`references/ps5-devtools/` (29 files, 1.2 MB).

### claimore22/ps5rs — https://github.com/claimore22/ps5rs
Head at intake: `6122a08e` · 539 commits · 51 stars · 9 releases ·
licence "Other (NOASSERTION)" — terms unclear, treat accordingly.
The heavyweight: a Rust framework (~21 crates) for PS5 binary
analysis that runs entirely on the **host**. Parses SELF/ELF/PRX,
resolves NID imports (SHA1 + custom base64), extracts clean ELFs,
fingerprints engines/middleware from strings — and provides a
virtual loader (maps segments, applies RELATIVE/ABS64/GLOB_DAT/
JUMP_SLOT relocations, resolves libkernel memory management calls
such as `sceKernelAllocateDirectMemory` and
`sceKernelMapDirectMemory`) plus a host-side emulator executing
guest entry points natively behind pure-Rust HLE modules. For this
repository its value is the dmem mapping model: the closest working
reference for how the real machine's memory APIs behave, one
generation on from the PS3 recompilation work on the same shelf.
It exists to parse untrusted game dumps — if it is ever run, it
runs sandboxed. Shelf copy: `references/ps5rs/`.

## How the sources were used

Principles and published facts only — the harness doctrine is
reverse-engineer the concept, never copy the work wholesale. The
spec table comes from the wikis and Andy's brief; the dmem/heap
split from DevTools' measured example; the API behaviour from
ps5rs' loader documentation; the explorer patterns from OrbisView.
Every claim in SPEC.md and EMULATION.md traces to a source above or
to arithmetic shown in place.
