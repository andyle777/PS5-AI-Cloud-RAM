# DMEM.md — Direct Memory vs Flexible Memory on Prospero/Orbis

The pool mechanics underneath SPEC.md. Source: Andy's brief,
28 Dec 2026, drawn from the EVO-PLAYER-PS5 memory-budget doc and
the PS5LM console doc (community reverse engineering; the official
Prospero SDK is under NDA, so every figure here is community-grade
and marked as such).

## The two pools

Physical RAM is partitioned by libkernel into two kernel pools:

- **Direct Memory (dmem)** — the primary contiguous physical GDDR6
  pool, shared coherently by the Zen 2 CPU and the RDNA GPU. Titles
  allocate it explicitly through the two-step API below.
- **Flexible Memory** — backs ordinary malloc/mmap heap allocations.
  It is carved *out of* the same physical RAM: every MiB of Flexible
  Memory is a MiB the dmem pool does not have.

## Budgets (sce_sys/param.json)

| Configuration | Direct Memory (`sceKernelGetDirectMemorySize`) | Flexible Memory (`kernel.flexibleMemorySize`) |
|---|---|---|
| Base PS5, default flex | 12.1875 GiB | 448 MiB (default) |
| Base PS5, max flex override | ~11.4375 GiB (11,712 MiB) | 1 GiB (the accepted range is 2 MiB–1 GiB) |
| PS5 Pro, Memory Mode (attribute3 bit 22 = `0x400000`) | 13.375 GiB | 448 MiB – 1 GiB |

Pro Memory Mode unlocks **+1,216 MiB (+1.1875 GiB)** of dmem on Pro
hardware and is backwards-compatible on base PS5 (the bit is ignored
there). 12.1875 + 1.1875 = 13.375 GiB — the Pro figure is exact.

**Two figures in the source table do not reconcile, recorded rather
than laundered:** (1) the source pairs the Pro's 13.375 GiB with
"12,928 MB", but 13.375 GiB is 13,696 MiB — the shim in this repo
(shim/ps5_dmem_shim.c) uses 13,696 MiB, agreeing with the GiB
figure; (2) raising flex from 448 MiB to 1 GiB is +576 MiB, yet the
table's dmem falls by 768 MiB (12.1875 → 11.4375 GiB) — 192 MiB of
the deduction is unexplained by the flex delta alone (page-table
backing is the plausible candidate; the source does not say).

## The two-step API

Unlike malloc, dmem is **reserve the physical offset first, map it
second** — the split the host shim in this repo is built around:

- `size_t sceKernelGetDirectMemorySize(void)` — total dmem pool size
  for this title/configuration. Query it; never hardcode 12 GiB.
- `int sceKernelAllocateDirectMemory(searchStart, searchEnd, len, alignment, memoryType, *physAddrOut)`
  — carves a physically contiguous block inside the search range.
  Memory types: `SCE_KERNEL_WC_GARLIC` (0) — write-combining,
  GPU-coherent, uncached on CPU, for streaming GPU buffers;
  `SCE_KERNEL_WB_ONION` (3) — write-back, CPU-cached, snooped by the
  GPU cache scrubbers, for fast CPU+GPU sharing. (Garlic and Onion
  are the two bus fabrics inherited from the PS4.)
- `int sceKernelMapDirectMemory(**addr, len, protection, flags, directMemoryStart, alignment)`
  — maps a physical offset into virtual space with separate CPU/GPU
  protection bits (`PROT_CPU_READ/WRITE`, `PROT_GPU_READ/WRITE`).
  **Aliasing is a first-class feature:** the same physical offset
  can be mapped at several virtual addresses at once with different
  protections and cache attributes — one buffer, a Garlic view and
  an Onion view.
- `int sceKernelMapNamedDirectMemory(...)` — the same, plus a
  human-readable name tag visible in kernel memory profilers
  (PS5_DevTools' dashboard reads these) and crash dumps.
- `sceKernelReleaseDirectMemory` / `sceKernelCheckedReleaseDirectMemory`
  — return a physical range to the pool; the Checked variant fails
  safely if any virtual alias is still mapped.

## Page sizes and page tables

- **16 KiB** (0x4000) — minimum page granularity; dmem alignment
  floor.
- **64 KiB** (0x10000) — standard large-page alignment for ELF
  PT_LOAD segments and medium GPU buffers.
- **2 MiB** (0x200000) — superpages for multi-GiB arenas (Vulkan/RADV
  unified heaps, LLM weight buffers). Arithmetic checks: a 12 GiB
  mapping needs 12×1024/2 = **6,144** superpage entries vs
  12×1024×1024/16 = **786,432** base-page entries.
- By default the kernel backs page tables sufficiently to map the
  whole dmem pool contiguously. Titles using AMM or custom
  `pagetableMemorySizeInMib` overrides trade ~512 MiB of dmem
  capacity for expanded (512 GiB) virtual ranges.

## The allocation pattern

Query the pool, align length *and* alignment to 2 MiB, allocate
WB_ONION for shared arenas, map named. The reference C pattern from
the brief is embodied — and executed — by the host shim: see
SHIM.md.
