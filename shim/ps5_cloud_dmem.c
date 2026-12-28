/*
 * ps5_cloud_dmem.c — network-backed dmem demand paging (Linux host)
 *
 * Extends ps5_dmem_shim.c: registers a dmem virtual arena with
 * userfaultfd so a network worker thread can hydrate missing 64 KiB
 * pages fetched (compressed) from the AI cloud over 5G / LEO satellite
 * links and decompressed into the staging ring. See CLOUD.md.
 *
 * Filed 28 Dec 2026 from Andy's design draft, adjudicated by Samus:
 *  - compiles clean (gcc -O2 -Wall -c) on this VM;
 *  - runtime registration is environment-gated here:
 *    vm.unprivileged_userfaultfd=0 and no CAP_SYS_PTRACE, so the
 *    userfaultfd syscall returns EPERM in this VM (probe run, recorded
 *    in CLOUD.md). On a host with the sysctl on or the capability
 *    present, the path below is the standard one.
 *  - ONE GUARD ADDED by Samus (the draft had none): the arena base and
 *    length must be 64 KiB multiples. ps5_hydrate_cloud_dmem_page
 *    rounds fault addresses down to 64 KiB and copies a full 64 KiB;
 *    without the guard, a fault near the arena's tail could round
 *    outside the registered range and the UFFDIO_COPY would fail (or,
 *    for a range that crosses into an adjacent registered arena, land
 *    in the wrong one).
 */
#define _GNU_SOURCE
#include <sys/mman.h>
#include <sys/syscall.h>
#include <linux/userfaultfd.h>
#include <sys/ioctl.h>
#include <fcntl.h>
#include <unistd.h>
#include <stdint.h>
#include <string.h>
#include <stdio.h>
#include <errno.h>

#define PS5_CLOUD_PAGE_SIZE (64ULL * 1024ULL) // 64 KiB network-streamed page granularity

// Registers a 64 KiB-aligned dmem virtual region for asynchronous AI-Cloud page hydration
int ps5_register_cloud_dmem_arena(void *dmem_virt_base, size_t arena_len) {
    // Samus guard: base and length must be 64 KiB multiples (see header).
    if (((uintptr_t)dmem_virt_base & (PS5_CLOUD_PAGE_SIZE - 1)) != 0 ||
        (arena_len & (PS5_CLOUD_PAGE_SIZE - 1)) != 0 || arena_len == 0) {
        errno = EINVAL;
        return -1;
    }
    int uffd = (int)syscall(__NR_userfaultfd, O_CLOEXEC | O_NONBLOCK);
    if (uffd < 0) return -1;

    struct uffdio_api api = { .api = UFFD_API, .features = 0 };
    if (ioctl(uffd, UFFDIO_API, &api) < 0) {
        close(uffd);
        return -1;
    }

    struct uffdio_register reg = {
        .range = { .start = (uintptr_t)dmem_virt_base, .len = arena_len },
        .mode  = UFFDIO_REGISTER_MODE_MISSING
    };
    if (ioctl(uffd, UFFDIO_REGISTER, &reg) < 0) {
        close(uffd);
        return -1;
    }
    return uffd; // Poll this fd on a network thread to hydrate pages from AI Cloud over 5G/Starlink
}

// Hydrates a missing 64 KiB dmem page once received & decompressed from the AI Cloud.
//
// Return contract (hardened 28 Dec 2026, Samus — the contention draft
// exposed this): UFFDIO_COPY reports per-operation results in TWO
// channels — the ioctl return value (-1 + errno) and the struct's
// `copy` field (bytes copied, or a negative -errno such as -EEXIST
// when the page is already mapped). The original draft returned the
// ioctl result alone and discarded the copy field, so a copy-field
// error would have read as success. This version surfaces both:
// returns 0 only when the full 64 KiB landed; -1 with errno set
// otherwise (EEXIST from either channel; EIO on a short copy, which
// is failed loudly rather than silently — a short copy in this design
// means a mid-block race the caller must hear about).
int ps5_hydrate_cloud_dmem_page(int uffd, uintptr_t fault_page_addr, const void *decompressed_64k) {
    struct uffdio_copy copy = {
        .dst  = fault_page_addr & ~(PS5_CLOUD_PAGE_SIZE - 1),
        .src  = (uintptr_t)decompressed_64k,
        .len  = PS5_CLOUD_PAGE_SIZE,
        .mode = 0
    };
    if (ioctl(uffd, UFFDIO_COPY, &copy) < 0) {
        return -1; // errno set by the ioctl itself
    }
    if (copy.copy < 0) {
        errno = (int)-copy.copy;
        return -1;
    }
    if ((uint64_t)copy.copy != PS5_CLOUD_PAGE_SIZE) {
        errno = EIO;
        return -1;
    }
    return 0;
}

/*
 * ps5_poll_uffd_fault — appended 28 Dec 2026 from Andy's bridge draft.
 * Lets the Python ctypes bridge read fault addresses without
 * reconstructing struct uffd_msg offsets itself. The returned address
 * is pre-masked to the 64 KiB cloud page. Compile the shim as a shared
 * library for the bridge:
 *   gcc -O2 -fPIC -shared ps5_cloud_dmem.c -o libps5_cloud_dmem.so
 */
int ps5_poll_uffd_fault(int uffd, uint64_t *fault_addr_out) {
    struct uffd_msg msg;
    ssize_t n = read(uffd, &msg, sizeof(msg));
    if (n < 0) {
        return (errno == EAGAIN || errno == EWOULDBLOCK) ? 0 : -1;
    }
    if (n != sizeof(msg) || msg.event != UFFD_EVENT_PAGEFAULT) {
        return -1;
    }
    *fault_addr_out = (uint64_t)(msg.arg.pagefault.address & ~(PS5_CLOUD_PAGE_SIZE - 1));
    return 1;
}
