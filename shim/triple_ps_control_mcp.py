# triple_ps_control_mcp.py — stack health & service-control MCP server
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied.
#
# ADJUDICATION (Samus, 28 Dec 2026): logic reviewed line by line —
# the bus reads match the launcher's layout (stage@0, tier@4, lock
# bit 0x80000000), tier writes are validated, the service control is
# allowlisted to the two stack units and restarts via sudo -n.
# fsync on an O_RDONLY fd is valid on Linux. NOT RUN: the `mcp` SDK
# is not installed on this VM, and no MCP server is registered from
# this repo without Andy's explicit call. Filed as the control half
# of the gateway design; see triple_ps_gateway_mcp.py for the merged
# variant and its separate, stricter status.
import mmap
import os
import struct
import subprocess
from typing import Any, Dict, List
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("triple-ps-control-mcp")

SHM_BUS_PATH = "/dev/shm/tri_ps_bus"
SHM_BUS_SIZE = 16 * 1024 * 1024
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
