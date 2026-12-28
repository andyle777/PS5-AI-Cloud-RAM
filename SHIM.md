# SHIM.md — the Linux host dmem shim

`shim/ps5_dmem_shim.c` — a working Linux emulation of the PS5
Direct Memory API (DMEM.md), in the pattern of the compatibility
shims and HLE emulators (shadPS4, kyty, ps5rs, AnyPS5). Draft
supplied via Andy, 28 Dec 2026; compiled, run and verified by Samus
the same evening.

## Design

The whole simulated dmem pool is backed by **one `memfd_create`
anonymous file** (12.1875 GiB base / 13.375 GiB Pro mode; pages are
lazy, so the reservation costs no host RAM until touched). That
single backing store is what makes true PS5-style aliasing possible
on Linux:

- **Physical side** — `sceKernelAllocateDirectMemory` is a
  first-fit interval allocator over physical *offsets* in the
  memfd, with exact power-of-two alignment enforcement (16 KiB floor,
  64 KiB, 2 MiB).
- **Virtual side** — `sceKernelMapDirectMemory` /
  `sceKernelMapNamedDirectMemory` are `mmap(..., MAP_SHARED,
  dmem_fd, phys_offset)`. Two virtual addresses at the same physical
  offset share the same pages, so a write through the "Onion" CPU
  alias is immediately visible through the "Garlic" GPU alias —
  the unified GDDR6 bus, reproduced with page tables.
- **Over-aligned mappings** reserve an oversized window
  (len + alignment), trim prefix/suffix with munmap, and MAP_FIXED
  the memfd at the aligned base. `MADV_HUGEPAGE` is hinted when the
  alignment is 2 MiB, matching the PS5 superpage behaviour.
- **Release** punches the range out of the memfd
  (`FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE`), returning host
  pages immediately without shrinking the pool file.

Build: `gcc -O2 -Wall -pthread shim/ps5_dmem_shim.c -o ps5_dmem_test`
(any Linux ≥ 3.17 for memfd_create).

## Verified run (Samus, 28 Dec 2026, this VM)

The draft as supplied did not compile: it calls `fallocate` and
uses the `FALLOC_FL_*` constants without including `<fcntl.h>`.
One-line fix applied (`#include <fcntl.h>`); after the fix it
builds warning-free under `-Wall`. Actual output of the built demo:

```
Simulated PS5 Pro DMEM Pool: 13.375 GiB
Phys=0x0 | CPU Alias=0x73fef2e00000 (0xDEADBEEF) | GPU Alias=0x73fef2800000 (0xDEADBEEF)
```

Both aliases are 2 MiB-aligned, and the value written through the
CPU alias reads back identically through the GPU alias. Pool size,
superpage allocation and dual aliasing all behave as designed.

## Honest limits

- `sceKernelCheckedReleaseDirectMemory` is **not implemented** —
  the shim keeps no mapping registry, so plain Release cannot check
  for live aliases. Release also requires an exact (start, len)
  match with a live reservation.
- `memoryType` (Garlic/Onion) is recorded on the block but does not
  change host behaviour — Linux mmap offers no per-mapping cache
  attribute control equivalent to the PS5's two fabrics; CPU and GPU
  protection bits are likewise merged into host PROT_* bits.
- The over-aligned map path has the classic trim-then-MAP_FIXED
  race if another thread is mapping concurrently; acceptable for a
  shim of this scope, stated rather than hidden.
- GPU interop (passing an alias to Vulkan via
  VK_EXT_external_memory_host, or CUDA via cuMemHostRegister) is a
  property of the design — the aliases are ordinary 2 MiB-aligned
  host pointers — but was **not** exercised here: this VM has no GPU.
