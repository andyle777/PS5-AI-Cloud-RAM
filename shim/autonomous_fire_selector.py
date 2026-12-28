# autonomous_fire_selector.py — simulation fire-control / dispatch mode selector
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied. Scope: a
# mode selector for SIMULATED bots (L4D2 Director / Triple-PS sim
# stack) and, by the same logic, an agent token-dispatch rate
# selector. It drives no hardware.
#
# ADJUDICATION (Samus, 28 Dec 2026 — ran the draft's own walkthrough):
#   All five supplied scenarios land where the code intends:
#   long range -> SEMI, mid build-up -> BURST, close swarm -> AUTO,
#   low ammo -> SEMI, friendly in LOS -> SAFE with fire denied.
#   Safety interlocks bypass the dwell hysteresis, as documented.
#   TABLE-vs-CODE DRIFT in the draft itself (the code is what ships;
#   the decision matrix in the draft's prose disagrees with it):
#   1. Tier 3: the matrix says TIER_3_OFFLINE_SAFE forces SAFE
#      ("resource conservation lock"). The code returns SEMI and
#      authorizes fire (verified with a tier-3 probe scenario).
#      One of them must be corrected before this drives anything.
#   2. AUTO close-quarters threshold: matrix says >= 4 targets;
#      code uses threat_count >= 2.
#   3. BURST intensity band: matrix says 0.35-0.75; code escalates
#      to BURST at >= 0.40 (any range) and to AUTO at >= 0.78
#      within 14 m.
#   4. The matrix's SEMI trigger "spread_limit < 0.02" has no
#      corresponding input in TacticalTelemetry — prose only.
#   5. The matrix's BURST "stabilization pause" is not implemented;
#      the gate emits 1 shot/tick and cycles the burst counter.
#   The draft's gateway wiring snippet (a module-level selector
#   inside triple_ps_gateway_mcp.py) is NOT applied: that gateway
#   stands filed-but-held (see its header).
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, Any

class FireMode(IntEnum):
    SAFE  = 0
    SEMI  = 1
    BURST = 2
    AUTO  = 3

@dataclass
class TacticalTelemetry:
    target_distance_m: float
    threat_count: int
    director_intensity: float
    ammo_ratio: float
    friendly_in_los: bool
    failover_tier_id: int = 0

class AutonomousFireSelector:
    def __init__(self, burst_size: int = 3, min_dwell_ms: float = 250.0, low_ammo_floor: float = 0.20):
        self.mode: FireMode = FireMode.SAFE
        self.burst_size = burst_size
        self.min_dwell_sec = min_dwell_ms / 1000.0
        self.low_ammo_floor = low_ammo_floor
        self.last_switch_time: float = 0.0
        self.burst_shots_remaining: int = 0

    def evaluate(self, tel: TacticalTelemetry) -> Dict[str, Any]:
        now = time.monotonic()
        if tel.friendly_in_los or tel.threat_count <= 0 or tel.ammo_ratio <= 0.0:
            self._set_mode(FireMode.SAFE, now)
            return self._decision_packet(tel, fire_authorized=False, reason="SAFETY_OR_NO_TARGET")
        desired = self._select_desired_mode(tel)
        if desired != self.mode:
            escalating_emergency = (desired == FireMode.AUTO and tel.target_distance_m < 6.0)
            if escalating_emergency or (now - self.last_switch_time) >= self.min_dwell_sec:
                self._set_mode(desired, now)
        shots_to_fire = 0
        if self.mode == FireMode.SEMI:
            shots_to_fire = 1
        elif self.mode == FireMode.BURST:
            if self.burst_shots_remaining <= 0:
                self.burst_shots_remaining = self.burst_size
            shots_to_fire = 1
            self.burst_shots_remaining -= 1
        elif self.mode == FireMode.AUTO:
            shots_to_fire = 1
        return self._decision_packet(tel, fire_authorized=(shots_to_fire > 0), shots_this_tick=shots_to_fire, reason="ENGAGE_OPTIMAL")

    def _select_desired_mode(self, tel: TacticalTelemetry) -> FireMode:
        if tel.ammo_ratio <= self.low_ammo_floor or tel.failover_tier_id >= 3:
            return FireMode.SEMI
        if (tel.target_distance_m <= 8.0 and tel.threat_count >= 2) or (
            tel.target_distance_m <= 14.0 and tel.director_intensity >= 0.78
        ):
            return FireMode.AUTO
        if tel.target_distance_m <= 25.0 or tel.director_intensity >= 0.40:
            return FireMode.BURST
        return FireMode.SEMI

    def _set_mode(self, new_mode: FireMode, timestamp: float):
        self.mode = new_mode
        self.last_switch_time = timestamp
        self.burst_shots_remaining = self.burst_size if new_mode == FireMode.BURST else 0

    def _decision_packet(self, tel, fire_authorized, shots_this_tick=0, reason=""):
        return {
            "selector_mode": self.mode.name,
            "selector_mode_id": int(self.mode),
            "fire_authorized": fire_authorized,
            "shots_this_tick": shots_this_tick,
            "burst_remaining": self.burst_shots_remaining,
            "reason": reason,
            "telemetry_snapshot": {
                "distance_m": tel.target_distance_m,
                "threats": tel.threat_count,
                "intensity": round(tel.director_intensity, 2),
                "ammo_pct": round(tel.ammo_ratio * 100.0, 1),
            },
        }

if __name__ == "__main__":
    selector = AutonomousFireSelector(burst_size=3, min_dwell_ms=0.0)
    scenarios = [
        ("Long-Range Sniper Check", TacticalTelemetry(42.0, 1, 0.20, 0.90, False)),
        ("Mid-Range Horde Build-Up", TacticalTelemetry(18.0, 3, 0.55, 0.80, False)),
        ("Close-Quarters Peak Swarm", TacticalTelemetry(5.5, 6, 0.88, 0.65, False)),
        ("Low Ammo Conservation", TacticalTelemetry(6.0, 4, 0.85, 0.15, False)),
        ("Friendly Crossfire Interlock", TacticalTelemetry(6.0, 4, 0.85, 0.60, True)),
        ("Tier-3 Offline (table says SAFE)", TacticalTelemetry(30.0, 2, 0.30, 0.90, False, failover_tier_id=3)),
    ]
    for label, sample in scenarios:
        out = selector.evaluate(sample)
        print(f"{label:<32} -> Mode={out['selector_mode']:<5} | Fire={str(out['fire_authorized']):<5} | Reason={out['reason']}")
