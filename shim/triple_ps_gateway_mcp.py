# triple_ps_gateway_mcp.py — unified FastMCP gateway (VU1 + stack control)
#
# Filed 28 Dec 2026 from Andy's design draft. Transmission damage in
# the draft (a stripped candidate_windows default; the last two
# functions' indentation flattened) restored to the obviously intended
# form — the control-domain functions are byte-identical in logic to
# triple_ps_control_mcp.py, filed alongside.
#
# STATUS: FILED ONLY — NOT INSTALLED, NOT REGISTERED, NEVER RUN.
#   1. The `mcp` SDK is not installed on this VM; the file is
#      syntax-checked only.
#   2. The VU1 domain merges vu1_mcp_server.py's toolset. That server
#      stands under Andy's explicit ruling (28 Dec 2026): filed,
#      never registered or run — its dispatch path executes
#      caller-supplied DSL and writes /dev/shm. Merging it into a
#      registered gateway is the same wiring under a new name, so
#      this gateway inherits the hold in full. mcp_config.json in
#      this repo registers ONLY the control server.
#   3. The VU1 domain imports ee_vu_translator / vu1_vliw_scheduler /
#      ast_vu_sandbox, which live in the Cell-DNA goal workspace, not
#      in this repo — the imports fail in the deploy directory as
#      specified. The AST sandbox itself was verified standalone
#      (28/28 DSL calls, 18/18 attack shapes rejected); that verdict
#      covers the sandbox, not this gateway.
#   4. candidate_windows arrived with its default stripped in BOTH
#      transmissions of this design. Restored as None -> (1, 2, 4)
#      by Samus; the intended default is not recoverable from the
#      drafts.
#   5. _write_to_shared_bus silently CREATES the 16 MiB bus file if
#      missing (same behaviour flagged in vu1_mcp_server.py) — a
#      reader/dispatcher should not conjure the bus into existence.
import base64
import mmap
import os
import struct
import subprocess
from typing import Any, Dict, List, Optional
import numpy as np
from mcp.server.fastmcp import FastMCP

from ee_vu_translator import EmotionEngineVU1
from vu1_vliw_scheduler import (
    schedule_with_mismatch_reselector,
    export_vu1_zero_toolchain,
)
from ast_vu_sandbox import execute_sandboxed_vu1_dsl

mcp = FastMCP("triple-ps-unified-gateway")

# Token-dispatch selector (added 28 Dec 2026 from the wiring draft).
# The tool below PUBLISHES its decision to the shared bus at 0x008;
# the launcher's watchdog consumes it. This gateway remains
# filed-but-held (see header) — adding the tool changes nothing
# about its registration status.
from token_dispatch_selector import AdaptiveTokenDispatchSelector, TokenTelemetry

_TOKEN_SELECTOR = AdaptiveTokenDispatchSelector()

SHM_BUS_PATH = "/dev/shm/tri_ps_bus"
SHM_BUS_SIZE = 16 * 1024 * 1024
VU1_BUS_OFFSET = 0x001000

OVERRIDE_LOCK_BIT = 0x80000000

TIER_NAMES = {
    0: "TIER_0_CLOUD_QUIC",
    1: "TIER_1_NVME_CACHE",
    2: "TIER_2_BASELINE_ISO",
    3: "TIER_3_OFFLINE_SAFE",
}

ALLOWED_SERVICES = {
    "triple-ps-stack.service",
    "cloud-dmem-server.service",
}

def _exec(cmd: List[str], timeout: float = 5.0) -> Dict[str, Any]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return {
            "returncode": res.returncode,
            "stdout": res.stdout.strip(),
            "stderr": res.stderr.strip(),
        }
    except Exception as exc:
        return {"returncode": -1, "stdout": "", "stderr": str(exc)}

def _write_to_shared_bus(shm_path: str, offset: int, payload: bytes, trigger_stage: int = 1) -> bool:
    if not os.path.exists(shm_path):
        with open(shm_path, "wb") as f:
            f.truncate(SHM_BUS_SIZE)

    fd = os.open(shm_path, os.O_RDWR)
    try:
        bus = mmap.mmap(fd, SHM_BUS_SIZE)
        if offset + len(payload) > SHM_BUS_SIZE:
            raise ValueError(f"Payload ({len(payload)} B) exceeds shared bus bounds at 0x{offset:X}")
        bus[offset : offset + len(payload)] = payload
        struct.pack_into("<I", bus, 0, trigger_stage)
        bus.flush()
        bus.close()
        return True
    finally:
        os.close(fd)

# ============================================================================
# DOMAIN 1: VU1 compiler & shared bus I/O (HELD — see header)
# ============================================================================

@mcp.tool()
def compile_verify_and_dispatch_vu1(
    kernel_dsl_code: str,
    input_qwords: Optional[Dict[str, List[float]]] = None,
    candidate_windows: Optional[List[int]] = None,
    atol: float = 1e-5,
    wrap_vif_dma: bool = True,
    dispatch_to_shm: bool = True,
    shm_path: str = SHM_BUS_PATH,
    out_bin_path: Optional[str] = None,
) -> Dict[str, Any]:
    vu = EmotionEngineVU1()

    if input_qwords:
        for addr_key, vec4 in input_qwords.items():
            qw_addr = int(str(addr_key), 0) & 0x3FF
            if len(vec4) != 4:
                raise ValueError(f"Quadword at {addr_key} must have exactly 4 floats, got {len(vec4)}")
            vu.data_mem[qw_addr] = np.array(vec4, dtype=np.float32)

    initial_mem = vu.data_mem.copy()
    dsl_ops_executed = execute_sandboxed_vu1_dsl(vu, kernel_dsl_code)

    best_vu, stats = schedule_with_mismatch_reselector(
        vu,
        initial_data_mem=initial_mem,
        candidate_windows=tuple(candidate_windows or (1, 2, 4)),
        atol=atol,
    )

    packet_bytes = export_vu1_zero_toolchain(
        best_vu,
        out_bin_path=out_bin_path,
        wrap_vif_dma=wrap_vif_dma,
    )

    dispatched = False
    if dispatch_to_shm:
        dispatched = _write_to_shared_bus(shm_path, VU1_BUS_OFFSET, packet_bytes, trigger_stage=1)

    return {
        "status": "VERIFIED_AND_DISPATCHED" if dispatched else "VERIFIED",
        "dsl_ops_executed": dsl_ops_executed,
        "selected_window": stats["selected_window"],
        "reselected": stats["reselected"],
        "original_lines": stats["original_lines"],
        "scheduled_lines": stats["scheduled_lines"],
        "paired_vliw": stats["paired_vliw"],
        "hoisted_ops": stats["hoisted_ops"],
        "hazard_nops": stats["hazard_nops"],
        "packet_bytes_len": len(packet_bytes),
        "packet_base64": base64.b64encode(packet_bytes).decode("ascii"),
        "scheduled_dsm": best_vu.export_dsm("vu1_mcp_kernel"),
        "simulated_output_0x050": best_vu.data_mem[0x050].tolist(),
    }

@mcp.tool()
def evaluate_token_dispatch_rate(
    pending_tokens: int,
    mean_token_entropy: float,
    draft_accept_ratio: float,
    kv_cache_free_ratio: float,
    rlm_reflection_lock: bool = False,
    failover_tier_id: int = 0,
    shm_path: str = SHM_BUS_PATH,
) -> Dict[str, Any]:
    tel = TokenTelemetry(
        pending_tokens=pending_tokens,
        mean_token_entropy=mean_token_entropy,
        draft_accept_ratio=draft_accept_ratio,
        kv_cache_free_ratio=kv_cache_free_ratio,
        rlm_reflection_lock=rlm_reflection_lock,
        failover_tier_id=failover_tier_id,
    )
    decision = _TOKEN_SELECTOR.evaluate(tel)

    if os.path.exists(shm_path):
        fd = os.open(shm_path, os.O_RDWR)
        try:
            bus = mmap.mmap(fd, SHM_BUS_SIZE)
            struct.pack_into(
                "<II",
                bus,
                0x008,
                int(decision["dispatch_mode_id"]),
                int(decision["recommended_dmem_prefetch_pages"]),
            )
            bus.flush()
            bus.close()
        finally:
            os.close(fd)

    return decision

from link_amplifier import UniversalLinkAmplifier, LinkMedium, LINK_PROFILES

_AMPLIFIER = UniversalLinkAmplifier()

@mcp.tool()
def get_amplified_link_profile() -> Dict[str, Any]:
    iface, medium = _AMPLIFIER.detect_active_interface()
    prof = _AMPLIFIER.current_profile()
    _AMPLIFIER.sync_to_shared_bus()
    return {
        "interface": iface,
        "link_medium": medium.name,
        "ewma_rtt_ms": round(_AMPLIFIER.ewma_rtt_ms, 2),
        "ewma_jitter_ms": round(_AMPLIFIER.ewma_jitter_ms, 2),
        "est_packet_loss": round(_AMPLIFIER.packet_loss_est, 4),
        "optimal_mtu_payload": prof.mtu_payload_bytes,
        "fec_parity_shards": prof.fec_parity_shards,
        "pacing_us": prof.pacing_us,
        "multipath_spray_enabled": prof.multipath_spray,
        "recommended_prefetch_pages": prof.recommended_prefetch_pages,
    }

@mcp.tool()
def set_link_amplifier_profile(medium_name: str) -> Dict[str, Any]:
    """
    Locks a specific amplifier profile ('FIBER_ETHERNET', 'WIFI_MESH', 'CELLULAR_5G',
    'SATELLITE_LEO', 'OFFLINE_LOCAL') or pass 'AUTO' to release manual lock.
    (Updated 28 Dec 2026 for the hardened amplifier API: locks via
    locked_medium + manual_lock; 'AUTO' releases. The previous
    version wrote a stray active_medium attribute the new amplifier
    does not use.)
    """
    key = medium_name.upper()
    if key == "AUTO":
        _AMPLIFIER.manual_lock = False
        iface, effective = _AMPLIFIER.detect_active_interface()
    else:
        target = LinkMedium[key]
        _AMPLIFIER.locked_medium = target
        _AMPLIFIER.manual_lock = True
        effective = target

    _AMPLIFIER.sync_to_shared_bus()
    prof = _AMPLIFIER.current_profile()
    return {
        "status": "AUTO_UNLOCKED" if key == "AUTO" else "LOCKED",
        "manual_lock": _AMPLIFIER.manual_lock,
        "effective_medium": effective.name,
        "optimal_mtu_payload": prof.mtu_payload_bytes,
        "data_shards": prof.data_shards,
        "fec_parity_shards": prof.fec_parity_shards,
        "pacing_us": prof.pacing_us,
        "recommended_prefetch_pages": prof.recommended_prefetch_pages,
    }

@mcp.tool()
def read_tri_ps_bus_slice(
    byte_offset: int = 0x045000,
    num_qwords: int = 16,
    shm_path: str = SHM_BUS_PATH,
) -> Dict[str, Any]:
    if not os.path.exists(shm_path):
        return {"error": f"Shared bus {shm_path} does not exist yet."}

    byte_len = num_qwords * 16
    fd = os.open(shm_path, os.O_RDONLY)
    try:
        bus = mmap.mmap(fd, SHM_BUS_SIZE, access=mmap.ACCESS_READ)
        stage, raw_tier = struct.unpack_from("<II", bus, 0)
        arr = np.frombuffer(bus[byte_offset : byte_offset + byte_len], dtype=np.float32).reshape(-1, 4)
        result = arr.tolist()
        bus.close()
        return {
            "mailbox_stage": stage,
            "failover_tier_id": raw_tier & ~OVERRIDE_LOCK_BIT,
            "byte_offset": hex(byte_offset),
            "qwords": result,
        }
    finally:
        os.close(fd)

# ============================================================================
# DOMAIN 2: Stack health, failover control & service management
# (identical in logic to triple_ps_control_mcp.py)
# ============================================================================

@mcp.tool()
def get_stack_health(
    shm_path: str = SHM_BUS_PATH,
    nbd_dev: str = "/dev/nbd0",
    nbd_sock: str = "/tmp/ps3_bd.sock",
) -> Dict[str, Any]:
    bus_state: Dict[str, Any] = {"exists": os.path.exists(shm_path)}
    if bus_state["exists"]:
        fd = os.open(shm_path, os.O_RDONLY)
        try:
            bus = mmap.mmap(fd, SHM_BUS_SIZE, access=mmap.ACCESS_READ)
            stage, raw_tier = struct.unpack_from("<II", bus, 0)
            bus.close()
            locked = bool(raw_tier & OVERRIDE_LOCK_BIT)
            tier_id = raw_tier & ~OVERRIDE_LOCK_BIT
            bus_state.update({
                "mailbox_stage": stage,
                "failover_tier_id": tier_id,
                "failover_tier_name": TIER_NAMES.get(tier_id, f"UNKNOWN_{tier_id}"),
                "manual_override_locked": locked,
            })
        finally:
            os.close(fd)

    ticket_path = "/dev/shm/ps5_dmem_0rtt.ticket"
    wal_path = "/dev/shm/ps3_bd_cow.wal"
    storage_artifacts = {
        "quic_0rtt_ticket_cached": os.path.exists(ticket_path),
        "cow_wal_bytes": os.path.getsize(wal_path) if os.path.exists(wal_path) else 0,
        "nbd_socket_present": os.path.exists(nbd_sock),
    }

    nbd_status: Dict[str, Any] = {"device": nbd_dev, "attached": False}
    if os.path.exists(nbd_dev):
        sz = _exec(["blockdev", "--getsize64", nbd_dev])
        bsz = _exec(["blockdev", "--getbsz", nbd_dev])
        bytes_val = int(sz["stdout"]) if sz["returncode"] == 0 and sz["stdout"].isdigit() else 0
        if bytes_val > 0:
            nbd_status.update({
                "attached": True,
                "virtual_disc_bytes": bytes_val,
                "virtual_disc_gb": round(bytes_val / (1024 ** 3), 2),
                "logical_sector_bytes": int(bsz["stdout"]) if bsz["returncode"] == 0 else None,
            })

    services = {}
    for svc in sorted(ALLOWED_SERVICES):
        r = _exec(["systemctl", "is-active", svc])
        services[svc] = r["stdout"] or r["stderr"] or "inactive"

    return {
        "shared_bus": bus_state,
        "artifacts": storage_artifacts,
        "nbd_optical_drive": nbd_status,
        "systemd_services": services,
    }

@mcp.tool()
def set_failover_tier(
    tier_id: int,
    lock_override: bool = True,
    shm_path: str = SHM_BUS_PATH,
) -> Dict[str, Any]:
    if tier_id not in TIER_NAMES:
        raise ValueError(f"Invalid tier_id {tier_id}. Must be one of {list(TIER_NAMES.keys())}.")
    if not os.path.exists(shm_path):
        raise FileNotFoundError(f"Shared bus {shm_path} is not initialized.")

    encoded_val = tier_id | (OVERRIDE_LOCK_BIT if lock_override else 0)
    fd = os.open(shm_path, os.O_RDWR)
    try:
        bus = mmap.mmap(fd, SHM_BUS_SIZE)
        struct.pack_into("<I", bus, 4, encoded_val)
        bus.flush()
        bus.close()
    finally:
        os.close(fd)

    return {
        "status": "LOCKED" if lock_override else "AUTO_RELEASED",
        "tier_id": tier_id,
        "tier_name": TIER_NAMES[tier_id],
        "manual_override_locked": lock_override,
    }

@mcp.tool()
def control_stack_service(
    service_name: str,
    action: str = "status",
    tail_lines: int = 30,
) -> Dict[str, Any]:
    if service_name not in ALLOWED_SERVICES:
        raise ValueError(f"Service '{service_name}' not allowed. Permitted: {sorted(ALLOWED_SERVICES)}")

    lines = max(1, min(int(tail_lines), 200))

    if action == "status":
        return _exec(["systemctl", "status", service_name, "--no-pager", "-n", str(lines)])

    if action == "logs":
        return _exec(["journalctl", "-u", service_name, "-n", str(lines), "--no-pager"])

    if action == "restart":
        restart_res = _exec(["sudo", "-n", "systemctl", "restart", service_name], timeout=15.0)
        active_res = _exec(["systemctl", "is-active", service_name])
        return {
            "service": service_name,
            "action": "restart",
            "returncode": restart_res["returncode"],
            "active_state": active_res["stdout"],
            "stderr": restart_res["stderr"],
        }

    raise ValueError("Invalid action. Use 'status', 'logs', or 'restart'.")

@mcp.tool()
def flush_cow_wal_journal(wal_path: str = "/dev/shm/ps3_bd_cow.wal") -> Dict[str, Any]:
    if not os.path.exists(wal_path):
        return {"status": "NO_WAL_FILE", "path": wal_path}
    fd = os.open(wal_path, os.O_RDONLY)
    try:
        os.fsync(fd)
        size = os.path.getsize(wal_path)
    finally:
        os.close(fd)
    return {"status": "FLUSHED", "path": wal_path, "bytes": size}

if __name__ == "__main__":
    mcp.run(transport="stdio")
