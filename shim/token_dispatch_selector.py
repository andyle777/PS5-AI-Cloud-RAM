# token_dispatch_selector.py — adaptive AI token-dispatch rate selector
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied (repurposed
# from autonomous_fire_selector.py's state machine).
#
# ADJUDICATION (Samus, 28 Dec 2026 — ran the draft's own walkthrough):
#   Phases 1, 2, 3, 5 land exactly as the matrix intends (SINGLE on
#   high entropy with RLM trigger, HOLD on reflection lock, BURST
#   post-reflection, SINGLE on Tier-3 failover — this selector's
#   tier behaviour MATCHES its matrix, unlike the fire selector's).
#   HEADLINE: phase 4, "High-Confidence Boilerplate" (entropy 0.18,
#   instantaneous acceptance 0.92), lands in SPECULATIVE_BURST, not
#   the CONTINUOUS_STREAM the matrix promises — the STREAM gate reads
#   the EMA acceptance tracker (0.658 at that tick), not the
#   instantaneous ratio. From a cold start, STREAM takes 4
#   consecutive 0.92-acceptance ticks to reach (EMA 0.704 -> 0.747
#   -> 0.782 -> 0.809). Smoothing may be the intent, but the matrix
#   documents instantaneous triggers; the two disagree and the
#   walkthrough's own labels side with the matrix.
#   Smaller notes: (1) the KV reserve floor (<= 0.15 -> SINGLE) is
#   code-only; the matrix lists KV only as the < 2% HOLD trigger.
#   (2) burst_tokens_remaining is bookkeeping only — BURST refills
#   and dispatches a full burst every tick, no inter-burst pause
#   (same shape as the fire selector). (3) The EMA updates on HOLD
#   ticks too, including reflection-lock ticks.
#   The draft's gateway wiring snippet is NOT applied (the gateway
#   stands filed-but-held), and the offered prefetcher-lookahead
#   wiring is a separate tap, not done here.
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, Any

class TokenDispatchMode(IntEnum):
    HOLD              = 0
    SINGLE_TOKEN      = 1
    SPECULATIVE_BURST = 2
    CONTINUOUS_STREAM = 3

@dataclass
class TokenTelemetry:
    pending_tokens: int
    mean_token_entropy: float
    draft_accept_ratio: float
    kv_cache_free_ratio: float
    rlm_reflection_lock: bool
    failover_tier_id: int = 0

class AdaptiveTokenDispatchSelector:
    def __init__(self, base_burst_tokens: int = 4, max_stream_tokens: int = 8,
                 min_dwell_ms: float = 200.0, kv_reserve_floor: float = 0.15):
        self.mode: TokenDispatchMode = TokenDispatchMode.HOLD
        self.base_burst_tokens = base_burst_tokens
        self.max_stream_tokens = max_stream_tokens
        self.min_dwell_sec = min_dwell_ms / 1000.0
        self.kv_reserve_floor = kv_reserve_floor
        self.last_switch_time: float = 0.0
        self.ema_accept_ratio: float = 0.65
        self.burst_tokens_remaining: int = 0

    def evaluate(self, tel: TokenTelemetry) -> Dict[str, Any]:
        now = time.monotonic()
        self.ema_accept_ratio = (0.80 * self.ema_accept_ratio) + (0.20 * tel.draft_accept_ratio)
        if tel.rlm_reflection_lock or tel.pending_tokens <= 0 or tel.kv_cache_free_ratio <= 0.02:
            self._set_mode(TokenDispatchMode.HOLD, now)
            return self._packet(tel, dispatch_authorized=False, tokens_this_tick=0, reason="HOLD_INTERLOCK")
        desired = self._select_desired_mode(tel)
        if desired != self.mode:
            urgent_downshift = (desired == TokenDispatchMode.SINGLE_TOKEN and tel.mean_token_entropy >= 0.78)
            if urgent_downshift or (now - self.last_switch_time) >= self.min_dwell_sec:
                self._set_mode(desired, now)
        tokens_to_dispatch = 0
        trigger_rlm = False
        prefetch_pages = 0
        if self.mode == TokenDispatchMode.SINGLE_TOKEN:
            tokens_to_dispatch = 1
            trigger_rlm = (tel.mean_token_entropy >= 0.72)
            prefetch_pages = 1
        elif self.mode == TokenDispatchMode.SPECULATIVE_BURST:
            if self.burst_tokens_remaining <= 0:
                self.burst_tokens_remaining = self.base_burst_tokens
            tokens_to_dispatch = min(self.base_burst_tokens, tel.pending_tokens)
            self.burst_tokens_remaining = max(0, self.burst_tokens_remaining - tokens_to_dispatch)
            prefetch_pages = 4
        elif self.mode == TokenDispatchMode.CONTINUOUS_STREAM:
            tokens_to_dispatch = min(self.max_stream_tokens, tel.pending_tokens)
            prefetch_pages = 8
        return self._packet(tel, dispatch_authorized=(tokens_to_dispatch > 0),
                            tokens_this_tick=tokens_to_dispatch, trigger_rlm_reflection=trigger_rlm,
                            recommended_dmem_prefetch_pages=prefetch_pages, reason="DISPATCH_OPTIMAL")

    def _select_desired_mode(self, tel: TokenTelemetry) -> TokenDispatchMode:
        if (tel.mean_token_entropy >= 0.72 or tel.kv_cache_free_ratio <= self.kv_reserve_floor
                or tel.failover_tier_id >= 3):
            return TokenDispatchMode.SINGLE_TOKEN
        if (tel.mean_token_entropy <= 0.35 and self.ema_accept_ratio >= 0.80
                and tel.failover_tier_id == 0 and tel.kv_cache_free_ratio >= 0.25):
            return TokenDispatchMode.CONTINUOUS_STREAM
        return TokenDispatchMode.SPECULATIVE_BURST

    def _set_mode(self, new_mode: TokenDispatchMode, timestamp: float):
        self.mode = new_mode
        self.last_switch_time = timestamp
        self.burst_tokens_remaining = self.base_burst_tokens if new_mode == TokenDispatchMode.SPECULATIVE_BURST else 0

    def _packet(self, tel, dispatch_authorized, tokens_this_tick=0, trigger_rlm_reflection=False,
                recommended_dmem_prefetch_pages=0, reason=""):
        return {
            "dispatch_mode": self.mode.name,
            "dispatch_mode_id": int(self.mode),
            "dispatch_authorized": dispatch_authorized,
            "tokens_this_tick": tokens_this_tick,
            "trigger_rlm_reflection": trigger_rlm_reflection,
            "recommended_dmem_prefetch_pages": recommended_dmem_prefetch_pages,
            "ema_accept_ratio": round(self.ema_accept_ratio, 3),
            "reason": reason,
        }

if __name__ == "__main__":
    selector = AdaptiveTokenDispatchSelector(min_dwell_ms=0.0)
    phases = [
        ("Ambiguous Math/Logic Step", TokenTelemetry(64, 0.84, 0.40, 0.75, False, 0)),
        ("Cloud RLM Reflection Active", TokenTelemetry(64, 0.84, 0.40, 0.75, True, 0)),
        ("Post-Reflection Code Gen", TokenTelemetry(60, 0.48, 0.72, 0.70, False, 0)),
        ("High-Confidence Boilerplate", TokenTelemetry(48, 0.18, 0.92, 0.65, False, 0)),
        ("Starlink Offline Failover", TokenTelemetry(32, 0.25, 0.88, 0.60, False, 3)),
    ]
    for label, sample in phases:
        res = selector.evaluate(sample)
        print(f"{label:<28} -> Mode={res['dispatch_mode']:<17} | Tokens={res['tokens_this_tick']} | RLM={str(res['trigger_rlm_reflection']):<5} | Prefetch={res['recommended_dmem_prefetch_pages']} pages | EMA={res['ema_accept_ratio']}")
