#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2024-2026 LATS Project Authors
#
# SPDX-License-Identifier: GPL-2.0-only

"""Exercise production protection and TLB constructors with an MMU fixture.

The fixture replaces memory-region lookup, locking and address comparison.
The production functions choose when to scan and which write flags to publish.
Usage: python3 tests/latx/test-smc-protect.py [source-root]
"""
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile

root = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[2]
source = (root / 'accel/tcg/cputlb.c').read_text()

def function(name):
    match = re.search(r'(?:static )?void ' + name + r'\([^;]*?\)\s*\{', source)
    if not match:
        raise RuntimeError('missing production function: ' + name)
    start, end, depth = match.start(), match.end(), 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]

support = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <pthread.h>
#define CONFIG_LATX_HACK_MEM 1
#define CONFIG_VICTIM_TLB 1
#define TARGET_PAGE_BITS 12
#define TARGET_PAGE_SIZE 4096
#define TARGET_PAGE_MASK (~(uint64_t)4095)
#define HACK_RAMBASE 0x100000000ULL
#define PAGE_READ 1
#define PAGE_WRITE 2
#define PAGE_EXEC 4
#define PAGE_WRITE_INV 8
#define TLB_NOTDIRTY 16
#define TLB_DISCARD_WRITE 32
#define TLB_MMIO 64
#define TLB_INVALID_MASK 128
#define TLB_BSWAP 256
#define TLB_WATCHPOINT 512
#define BP_MEM_READ 1
#define BP_MEM_WRITE 2
#define MMU_INST_FETCH 0
#define MMU_DATA_LOAD 1
#define MMU_DATA_STORE 2
#define CPU_VTLB_SIZE 4
#define DIRTY_MEMORY_CODE 1
#define tlb_debug(...) ((void)0)
typedef uint64_t ram_addr_t, vaddr, hwaddr;
typedef struct { bool byte_swap; } MemTxAttrs;
typedef struct {
    hwaddr phys_addr, xlat_section;
    MemTxAttrs attrs;
    int prot, lg_page_size;
} CPUTLBEntryFull;
typedef struct { uintptr_t addend; uint64_t addr[3]; } CPUTLBEntry;
typedef struct {
    CPUTLBEntryFull fulltlb[4], vfulltlb[4];
    CPUTLBEntry vtable[4];
    unsigned vindex;
} CPUTLBDesc;
typedef struct {
    CPUTLBDesc d[2];
    struct { unsigned dirty; int lock; } c;
    CPUTLBEntry table[2][4];
} CPUTLB;
typedef struct { CPUTLB tlb; } CPUArchState;
typedef struct { CPUArchState *env_ptr; } CPUState;
static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static bool pause_scan, scan_started, release_scan, second_attempt, second_done;
static bool unprotect_done;
static _Thread_local bool second_thread;
enum { CPUTLB_PAGE_UNPROTECTED, CPUTLB_PAGE_BUSY, CPUTLB_PAGE_PROTECTED };
static uint64_t code_protect_scans, code_protect_skips, code_protect_waits;
static uint8_t cputlbdata[2048];
#define qatomic_inc(p) __atomic_add_fetch(p, 1, __ATOMIC_SEQ_CST)
#define qatomic_load_acquire(p) __atomic_load_n(p, __ATOMIC_ACQUIRE)
#define qatomic_store_release(p, v) __atomic_store_n(p, v, __ATOMIC_RELEASE)
#define qatomic_cmpxchg(p, old, newval) ({ __typeof__(*(p)) o = (old); __atomic_compare_exchange_n(p, &o, (newval), false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); o; })
static bool stub;
static uint8_t *hamt_get_cputlbdata_page(uint64_t p) { return stub ? NULL : &cputlbdata[p >> 12]; }
static bool code_protect_stats_enabled(void) { return true; }
static void cpu_relax(void) {
    if (second_thread) {
        pthread_mutex_lock(&gate); second_attempt=true;
        pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate);
    }
}
typedef struct { bool ram, romd; } MemoryRegion;
typedef struct { MemoryRegion *mr; bool readonly; } MemoryRegionSection;
static MemoryRegion mr = { .ram = true };
static MemoryRegionSection section = { .mr = &mr };
static uint8_t page_state;
static bool clean, inject_protection;
static unsigned scans, flushes, clears, large_pages;
static int locked;
static bool latx_hack_gpa_in_ram(uint64_t p) { return p >= 0x100000 && p < 0x80000000; }
static bool hamt_ptwdata_smc_page_is_protected(uint64_t p) { (void)p; return __atomic_load_n(&page_state, __ATOMIC_SEQ_CST)==2; }
static uint8_t hamt_ptwdata_get_page(uint64_t p) { (void)p; return page_state; }
static uint64_t qemu_ram_addr_to_gpa(uint64_t p) { return p; }
static void hamt_protect_code(uint64_t p,int full) { (void)p;(void)full; __atomic_add_fetch(&flushes, 1, __ATOMIC_SEQ_CST); }
static void hamt_ptwdata_smc_protect_page(uint64_t p) { (void)p; if (!stub) __atomic_store_n(&page_state, 2, __ATOMIC_SEQ_CST); }
static void hamt_ptwdata_smc_unprotect_page(uint64_t p) { (void)p; __atomic_store_n(&page_state, 0, __ATOMIC_SEQ_CST); }
static void tlb_reset_dirty_range_all(uint64_t p,uint64_t n) {
    assert(!(p&4095)&&n==4096);__atomic_add_fetch(&scans, 1, __ATOMIC_SEQ_CST);
    pthread_mutex_lock(&gate);
    if (pause_scan && p == 0x200000) {
        scan_started=true; pthread_cond_broadcast(&changed);
        while (!release_scan) pthread_cond_wait(&changed,&gate);
    }
    pthread_mutex_unlock(&gate);
}
static bool cpu_physical_memory_test_and_clear_dirty(uint64_t p,uint64_t n,int b) { (void)p;(void)n;(void)b;clears++;return true; }
static void cpu_physical_memory_set_dirty_flag(uint64_t p,int b) { (void)p;(void)b; }
static bool cpu_physical_memory_is_clean(uint64_t p) { (void)p;return clean; }
static CPUTLB *env_tlb(CPUArchState *e) { return &e->tlb; }
static void assert_cpu_is_self(CPUState *c) { assert(c); }
static void tlb_add_large_page(CPUArchState *e,int i,uint64_t a,uint64_t s) { (void)e;(void)i;(void)a;(void)s;large_pages++; }
static int cpu_asidx_from_attrs(CPUState *c,MemTxAttrs a) { (void)c;(void)a;return 0; }
static MemoryRegionSection *address_space_translate_for_iotlb(CPUState *c,int i,hwaddr p,hwaddr *x,hwaddr *s,MemTxAttrs a,int *prot) { (void)c;(void)i;(void)s;(void)a;(void)prot;*x=p;return &section; }
static bool memory_region_is_ram(MemoryRegion *r) { return r->ram; }
static bool memory_region_is_romd(MemoryRegion *r) { return r->romd; }
static void *memory_region_get_ram_ptr(MemoryRegion *r) { (void)r; return (void *)(uintptr_t)HACK_RAMBASE; }
static hwaddr memory_region_get_ram_addr(MemoryRegion *r) { (void)r;return 0; }
static hwaddr memory_region_section_get_iotlb(CPUState *c,MemoryRegionSection *s) { (void)c;(void)s;return 0; }
static int cpu_watchpoint_address_matches(CPUState *c,vaddr a,uint64_t s) { (void)c;(void)a;(void)s;return 0; }
static unsigned tlb_index(CPUArchState *e,int i,vaddr a) { (void)e;(void)i;return (a>>12)&3; }
static CPUTLBEntry *tlb_entry(CPUArchState *e,int i,vaddr a) { return &e->tlb.table[i][tlb_index(e,i,a)]; }
static void qemu_spin_lock(int *p) {
    (void)p; assert(!locked); locked=1;
    /* Model protection completing after a constructor starts, before lock. */
    if (inject_protection) page_state=2;
}
static void qemu_spin_unlock(int *p) { (void)p;assert(locked);locked=0; }
static void tlb_flush_vtlb_page_locked(CPUArchState *e,int i,vaddr a) { (void)e;(void)i;(void)a;assert(locked); }
static bool tlb_hit_page_anyprot(CPUTLBEntry *e,vaddr a) { return e->addr[0]==a; }
static bool tlb_entry_is_empty(CPUTLBEntry *e) { return !e->addend; }
static void copy_tlb_helper_locked(CPUTLBEntry *d,const CPUTLBEntry *s) { assert(locked);*d=*s; }
static void tlb_n_used_entries_dec(CPUArchState *e,int i) { (void)e;(void)i; }
static void tlb_n_used_entries_inc(CPUArchState *e,int i) { (void)e;(void)i; }
static void tlb_set_compare(CPUTLBEntryFull *f,CPUTLBEntry *e,vaddr a,unsigned flags,int type,bool present) { (void)f;assert(locked);e->addr[type]=present ? a|flags : UINT64_MAX; }
static unsigned ctz64(uint64_t n) { return __builtin_ctzll(n); }
'''

checks = r'''
static void *first_protector(void *arg) { (void)arg; tlb_protect_code(0x200001); return NULL; }
static void *second_protector(void *arg) {
    (void)arg; second_thread=true; tlb_protect_code(0x200001);
    pthread_mutex_lock(&gate); second_done=true;
    pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate); return NULL;
}
static void *other_protector(void *arg) { (void)arg; tlb_protect_code(0x300001); return NULL; }
static void *unprotector(void *arg) {
    (void)arg; second_thread=true; tlb_unprotect_code(0x200001);
    pthread_mutex_lock(&gate); unprotect_done=true;
    pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate); return NULL;
}
int main(void) {
    for (unsigned round=0;round<100;round++) {
        tlb_protect_code(0x200001);
    }
    assert(scans==1 && flushes==1);
    assert(code_protect_scans==1 && code_protect_skips==99);
    tlb_unprotect_code(0x200001);
    tlb_protect_code(0x200001);
    assert(scans==2 && flushes==2);
    for (unsigned round=0;round<100;round++) tlb_protect_code(0x200001);
    assert(scans==2 && flushes==2);
    assert(code_protect_scans==2 && code_protect_skips==199);
    tlb_unprotect_code(0x200001); stub=true;
    for (unsigned round=0;round<3;round++) tlb_protect_code(0x200001);
    assert(scans==5 && flushes==5);
    stub=false;
    tlb_protect_code(0x1000);
    assert(clears==1 && flushes==6 && scans==5);
    CPUArchState env={0}; CPUState cpu={.env_ptr=&env};
    unsigned cases=0;
    for (int fast=0;fast<2;fast++)
    for (int protect=0;protect<2;protect++)
    for (int inject=0;inject<2;inject++)
    for (int writable=0;writable<2;writable++)
    for (int big=0;big<2;big++) {
        page_state=protect ? 2 : 0;
        inject_protection=inject;
        int prot=PAGE_READ|PAGE_EXEC|(writable ? PAGE_WRITE : 0);
        CPUTLBEntryFull full={.phys_addr=0x200000,.prot=prot,.lg_page_size=big ? 21 : 12};
        if (fast) tlb_set_page_full_fast(&cpu,0,0x400000,full.phys_addr,full.attrs,prot,1ULL<<full.lg_page_size);
        else tlb_set_page_full(&cpu,0,0x400000,&full);
        uint64_t write=env.tlb.table[0][0].addr[MMU_DATA_STORE];
        if (!writable) assert(write==UINT64_MAX);
        else assert(!!(write&TLB_NOTDIRTY)==(protect||inject));
        cases++;
    }
    inject_protection=false; page_state=2;
    section.readonly=true;
    CPUTLBEntryFull full={.phys_addr=0x200000,.prot=PAGE_READ|PAGE_WRITE,.lg_page_size=12};
    tlb_set_page_full(&cpu,0,0x400000,&full);
    assert(env.tlb.table[0][0].addr[MMU_DATA_STORE]&TLB_DISCARD_WRITE);
    assert(!(env.tlb.table[0][0].addr[MMU_DATA_STORE]&TLB_NOTDIRTY));
    section.readonly=false; page_state=0; clean=true;
    tlb_set_page_full(&cpu,0,0x400000,&full);
    assert(env.tlb.table[0][0].addr[MMU_DATA_STORE]&TLB_NOTDIRTY);
    assert(large_pages);
    tlb_unprotect_code(0x200001);
    pause_scan=true; scans=0;
    pthread_t a,b;
    assert(!pthread_create(&a,NULL,first_protector,NULL));
    pthread_mutex_lock(&gate);
    while (!scan_started) pthread_cond_wait(&changed,&gate);
    pthread_mutex_unlock(&gate);
    /* Simulate ptwdata becoming unprotected while the software scan waits. */
    __atomic_store_n(&page_state, 0, __ATOMIC_SEQ_CST);
    unsigned previous_flushes = __atomic_load_n(&flushes, __ATOMIC_SEQ_CST);
    assert(!pthread_create(&b,NULL,second_protector,NULL));
    pthread_mutex_lock(&gate);
    while (!second_attempt) pthread_cond_wait(&changed,&gate);
    assert(!second_done);
    assert(__atomic_load_n(&flushes, __ATOMIC_SEQ_CST)==previous_flushes+1);
    release_scan=true; pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&gate);
    assert(!pthread_join(a,NULL)); assert(!pthread_join(b,NULL));
    assert(second_done && scans==1);
    tlb_unprotect_code(0x200001); pause_scan=false;
    tlb_protect_code(0x200001); assert(scans==2);
    tlb_protect_code(0x200001); assert(scans==2);
    tlb_unprotect_code(0x200001);
    tlb_protect_code(0x200001); assert(scans==3);
    assert(code_protect_waits >= 1);

    /* A separate page must complete while the first scan is stopped. */
    tlb_unprotect_code(0x200001);
    scans=0; pause_scan=true; scan_started=false; release_scan=false;
    assert(!pthread_create(&a,NULL,first_protector,NULL));
    pthread_mutex_lock(&gate);
    while (!scan_started) pthread_cond_wait(&changed,&gate);
    pthread_mutex_unlock(&gate);
    assert(!pthread_create(&b,NULL,other_protector,NULL));
    assert(!pthread_join(b,NULL));
    assert(__atomic_load_n(&scans, __ATOMIC_SEQ_CST)==2);
    pthread_mutex_lock(&gate); release_scan=true; pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate);
    assert(!pthread_join(a,NULL));

    /* Unprotect must not finish until the outstanding scan has published. */
    tlb_unprotect_code(0x200001);
    scans=0; scan_started=false; release_scan=false; second_attempt=false;
    assert(!pthread_create(&a,NULL,first_protector,NULL));
    pthread_mutex_lock(&gate);
    while (!scan_started) pthread_cond_wait(&changed,&gate);
    pthread_mutex_unlock(&gate);
    assert(!pthread_create(&b,NULL,unprotector,NULL));
    pthread_mutex_lock(&gate);
    while (!second_attempt) pthread_cond_wait(&changed,&gate);
    assert(!unprotect_done);
    release_scan=true; pthread_cond_broadcast(&changed); pthread_mutex_unlock(&gate);
    assert(!pthread_join(a,NULL)); assert(!pthread_join(b,NULL));
    assert(unprotect_done && cputlbdata[0x200]==CPUTLB_PAGE_UNPROTECTED);
    pause_scan=false; tlb_protect_code(0x200001);
    assert(scans==2 && cputlbdata[0x200]==CPUTLB_PAGE_PROTECTED);
    printf("PASS: protection cycles, hardware independence, same/different-page concurrency, unprotect ordering, %u TLB construction cases\n",cases);
}
'''

with tempfile.TemporaryDirectory(prefix='smc-protect-test-') as temp:
    path = pathlib.Path(temp)
    c = path / 'test.c'
    c.write_text(support + '\n'.join(function(n) for n in ['tlb_protect_code','tlb_unprotect_code','tlb_set_page_full','tlb_set_page_full_fast']) + checks)
    command = shlex.split(os.environ.get('CC', 'cc'))
    subprocess.run(command + ['-pthread','-std=gnu11','-O2','-Wall','-Wextra','-Werror',str(c),'-o',str(path/'test')],check=True)
    subprocess.run([str(path/'test')],check=True)
