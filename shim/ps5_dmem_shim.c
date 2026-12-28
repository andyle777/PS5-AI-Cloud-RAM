#define _GNU_SOURCE
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <errno.h>
#include <pthread.h>

// Orbis / Prospero Error Codes
#define SCE_OK                          0
#define SCE_KERNEL_ERROR_ENOMEM         0x8002000C
#define SCE_KERNEL_ERROR_EINVAL         0x80020016
#define SCE_KERNEL_ERROR_EACCES         0x8002000D

// Orbis / Prospero Protection Flags
#define SCE_KERNEL_PROT_CPU_READ        0x01
#define SCE_KERNEL_PROT_CPU_WRITE       0x02
#define SCE_KERNEL_PROT_CPU_EXEC        0x04
#define SCE_KERNEL_PROT_GPU_READ        0x10
#define SCE_KERNEL_PROT_GPU_WRITE       0x20

// Orbis / Prospero Map Flags
#define SCE_KERNEL_MAP_FIXED            0x0010
#define SCE_KERNEL_MAP_NO_OVERWRITE     0x0080

#define PS5_BASE_DMEM_SIZE              (12480ULL * 1024ULL * 1024ULL) // 12.1875 GiB
#define PS5_PRO_DMEM_SIZE               (13696ULL * 1024ULL * 1024ULL) // 13.375 GiB
#define PS5_MIN_PAGE_SIZE               (16ULL * 1024ULL)              // 16 KiB
#define PS5_SUPERPAGE_SIZE              (2ULL * 1024ULL * 1024ULL)     // 2 MiB
#define MAX_DMEM_BLOCKS                 2048

typedef struct {
    bool     in_use;
    int64_t  phys_start;
    size_t   len;
    int      memory_type; // 0=WC_GARLIC, 3=WB_ONION
} dmem_block_t;

static struct {
    pthread_mutex_t lock;
    int             memfd;
    size_t          total_size;
    dmem_block_t    blocks[MAX_DMEM_BLOCKS];
    bool            initialized;
} g_dmem = {
    .lock = PTHREAD_MUTEX_INITIALIZER,
    .memfd = -1,
    .total_size = PS5_BASE_DMEM_SIZE,
    .initialized = false
};

static inline bool is_pow2(size_t x) {
    return x != 0 && (x & (x - 1)) == 0;
}

static inline size_t align_up(size_t val, size_t align) {
    return (val + (align - 1)) & ~(align - 1);
}

int ps5_shim_init_dmem(bool pro_memory_mode) {
    pthread_mutex_lock(&g_dmem.lock);
    if (!g_dmem.initialized) {
        g_dmem.total_size = pro_memory_mode ? PS5_PRO_DMEM_SIZE : PS5_BASE_DMEM_SIZE;
        g_dmem.memfd = memfd_create("ps5_direct_memory", MFD_CLOEXEC);
        if (g_dmem.memfd < 0 || ftruncate(g_dmem.memfd, (off_t)g_dmem.total_size) < 0) {
            pthread_mutex_unlock(&g_dmem.lock);
            return -1;
        }
        g_dmem.initialized = true;
    }
    pthread_mutex_unlock(&g_dmem.lock);
    return 0;
}

size_t sceKernelGetDirectMemorySize(void) {
    if (!g_dmem.initialized) ps5_shim_init_dmem(false);
    return g_dmem.total_size;
}

int sceKernelAllocateDirectMemory(
    int64_t searchStart,
    int64_t searchEnd,
    size_t  len,
    size_t  alignment,
    int     memoryType,
    int64_t *physAddrOut
) {
    if (!g_dmem.initialized) ps5_shim_init_dmem(false);
    if (!physAddrOut || len == 0 || (len & (PS5_MIN_PAGE_SIZE - 1)) != 0) {
        return SCE_KERNEL_ERROR_EINVAL;
    }

    size_t align = (alignment < PS5_MIN_PAGE_SIZE) ? PS5_MIN_PAGE_SIZE : alignment;
    if (!is_pow2(align)) return SCE_KERNEL_ERROR_EINVAL;

    if (searchStart < 0) searchStart = 0;
    if (searchEnd <= 0 || (size_t)searchEnd > g_dmem.total_size) {
        searchEnd = (int64_t)g_dmem.total_size;
    }

    pthread_mutex_lock(&g_dmem.lock);

    // First-fit scan across [searchStart, searchEnd) avoiding existing intervals
    int64_t candidate = (int64_t)align_up((size_t)searchStart, align);
    bool found = false;

    while (candidate + (int64_t)len <= searchEnd) {
        bool overlap = false;
        for (int i = 0; i < MAX_DMEM_BLOCKS; i++) {
            if (!g_dmem.blocks[i].in_use) continue;
            int64_t b_start = g_dmem.blocks[i].phys_start;
            int64_t b_end   = b_start + (int64_t)g_dmem.blocks[i].len;

            if (candidate < b_end && (candidate + (int64_t)len) > b_start) {
                // Jump past colliding block and re-align
                candidate = (int64_t)align_up((size_t)b_end, align);
                overlap = true;
                break;
            }
        }
        if (!overlap) {
            found = true;
            break;
        }
    }

    if (!found) {
        pthread_mutex_unlock(&g_dmem.lock);
        return SCE_KERNEL_ERROR_ENOMEM;
    }

    // Record physical reservation
    int slot = -1;
    for (int i = 0; i < MAX_DMEM_BLOCKS; i++) {
        if (!g_dmem.blocks[i].in_use) {
            slot = i;
            break;
        }
    }
    if (slot < 0) {
        pthread_mutex_unlock(&g_dmem.lock);
        return SCE_KERNEL_ERROR_ENOMEM;
    }

    g_dmem.blocks[slot] = (dmem_block_t){
        .in_use      = true,
        .phys_start  = candidate,
        .len         = len,
        .memory_type = memoryType
    };
    *physAddrOut = candidate;

    pthread_mutex_unlock(&g_dmem.lock);
    return SCE_OK;
}

static int translate_ps5_prot(int ps5_prot) {
    int prot = PROT_NONE;
    // Both CPU and GPU read/write map to host R/W so host Vulkan/CUDA & CPU share coherently
    if (ps5_prot & (SCE_KERNEL_PROT_CPU_READ | SCE_KERNEL_PROT_GPU_READ))   prot |= PROT_READ;
    if (ps5_prot & (SCE_KERNEL_PROT_CPU_WRITE | SCE_KERNEL_PROT_GPU_WRITE)) prot |= PROT_WRITE;
    if (ps5_prot & SCE_KERNEL_PROT_CPU_EXEC)                                prot |= PROT_EXEC;
    return prot;
}

int sceKernelMapNamedDirectMemory(
    void        **addr,
    size_t      len,
    int         protection,
    int         flags,
    int64_t     directMemoryStart,
    size_t      alignment,
    const char  *name
) {
    (void)name;
    if (!g_dmem.initialized) ps5_shim_init_dmem(false);
    if (!addr || len == 0 || directMemoryStart < 0 ||
        (size_t)directMemoryStart + len > g_dmem.total_size) {
        return SCE_KERNEL_ERROR_EINVAL;
    }

    size_t align = (alignment < PS5_MIN_PAGE_SIZE) ? PS5_MIN_PAGE_SIZE : alignment;
    if (!is_pow2(align)) return SCE_KERNEL_ERROR_EINVAL;

    int host_prot = translate_ps5_prot(protection);
    void *mapped = MAP_FAILED;

    if ((flags & SCE_KERNEL_MAP_FIXED) && *addr != NULL) {
        int mmap_flags = MAP_SHARED | MAP_FIXED;
#ifdef MAP_FIXED_NOREPLACE
        if (flags & SCE_KERNEL_MAP_NO_OVERWRITE) {
            mmap_flags = MAP_SHARED | MAP_FIXED_NOREPLACE;
        }
#endif
        mapped = mmap(*addr, len, host_prot, mmap_flags, g_dmem.memfd, (off_t)directMemoryStart);
    } else {
        // Reserve over-aligned virtual address window on Linux to guarantee PS5 alignment
        size_t reserve_len = len + align;
        void *raw = mmap(NULL, reserve_len, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (raw == MAP_FAILED) return SCE_KERNEL_ERROR_ENOMEM;

        uintptr_t raw_addr     = (uintptr_t)raw;
        uintptr_t aligned_addr = align_up(raw_addr, align);
        size_t    prefix_trim  = aligned_addr - raw_addr;
        size_t    suffix_trim  = reserve_len - prefix_trim - len;

        if (prefix_trim > 0) munmap(raw, prefix_trim);
        if (suffix_trim > 0) munmap((void *)(aligned_addr + len), suffix_trim);

        mapped = mmap((void *)aligned_addr, len, host_prot, MAP_SHARED | MAP_FIXED, g_dmem.memfd, (off_t)directMemoryStart);
    }

    if (mapped == MAP_FAILED) {
        return (errno == EEXIST) ? SCE_KERNEL_ERROR_EACCES : SCE_KERNEL_ERROR_ENOMEM;
    }

    // Hint Linux Transparent Huge Pages when PS5 title requests 2 MiB superpages
    if (align >= PS5_SUPERPAGE_SIZE) {
        madvise(mapped, len, MADV_HUGEPAGE);
    }

    *addr = mapped;
    return SCE_OK;
}

int sceKernelMapDirectMemory(
    void    **addr,
    size_t  len,
    int     protection,
    int     flags,
    int64_t directMemoryStart,
    size_t  alignment
) {
    return sceKernelMapNamedDirectMemory(addr, len, protection, flags, directMemoryStart, alignment, NULL);
}

int sceKernelReleaseDirectMemory(int64_t start, size_t len) {
    pthread_mutex_lock(&g_dmem.lock);
    for (int i = 0; i < MAX_DMEM_BLOCKS; i++) {
        if (g_dmem.blocks[i].in_use &&
            g_dmem.blocks[i].phys_start == start &&
            g_dmem.blocks[i].len == len) {
            g_dmem.blocks[i].in_use = false;
            // Punch hole in memfd to immediately return physical pages to Linux host
            fallocate(g_dmem.memfd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, (off_t)start, (off_t)len);
            pthread_mutex_unlock(&g_dmem.lock);
            return SCE_OK;
        }
    }
    pthread_mutex_unlock(&g_dmem.lock);
    return SCE_KERNEL_ERROR_EINVAL;
}

// ============================================================================
// Quick Verification: 2 MiB Superpage Allocation + Dual Virtual Aliasing
// ============================================================================
int main(void) {
    ps5_shim_init_dmem(true); // Enable PS5 Pro 13.375 GiB mode
    printf("Simulated PS5 Pro DMEM Pool: %.3f GiB\n",
           (double)sceKernelGetDirectMemorySize() / (1024.0 * 1024.0 * 1024.0));

    int64_t phys = 0;
    size_t size = 4 * 1024 * 1024; // 4 MiB
    if (sceKernelAllocateDirectMemory(0, 0, size, PS5_SUPERPAGE_SIZE, 3, &phys) != SCE_OK) {
        fprintf(stderr, "Allocation failed\n");
        return 1;
    }

    // Map the same physical offset twice (simulating GARLIC + ONION virtual aliases)
    uint32_t *alias_cpu = NULL;
    uint32_t *alias_gpu = NULL;
    sceKernelMapNamedDirectMemory((void **)&alias_cpu, size, 0x03, 0, phys, PS5_SUPERPAGE_SIZE, "onion_cpu");
    sceKernelMapNamedDirectMemory((void **)&alias_gpu, size, 0x30, 0, phys, PS5_SUPERPAGE_SIZE, "garlic_gpu");

    alias_cpu[0] = 0xDEADBEEF;
    printf("Phys=0x%llx | CPU Alias=%p (0x%X) | GPU Alias=%p (0x%X)\n",
           (unsigned long long)phys, (void *)alias_cpu, alias_cpu[0], (void *)alias_gpu, alias_gpu[0]);

    sceKernelReleaseDirectMemory(phys, size);
    return 0;
}
