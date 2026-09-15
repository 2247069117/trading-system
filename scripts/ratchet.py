"""Deterministic profit ratchet: the single source of truth for both layers.

The same arithmetic runs in two places and must never diverge, or the replay
evidence would describe a rule the executor does not actually apply:

- `replay.py` measures it offline against sealed snapshots.
- `executor.py` applies it to a live position.

Design rules, all deliberate:

1. **Off by default.** `profit_ratchet: false` leaves every existing path
   byte-identical. Promotion is an explicit operator decision after the numbers.
2. **Monotone toward profit only.** A long's stop only ever moves up. No input,
   including a corrupted stored peak, can widen the risk the plan accepted. The
   risk gate sized the position from `stop_loss`; loosening it after the fact
   would silently break the sizing contract.
3. **No intra-bar path is invented.** Stages are derived from a peak that the
   caller updates from observations it has already seen, never from the same
   observation that triggers the move. In replay a 1h candle exposes only
   high/low/close, so claiming a bar that peaked and collapsed inside itself was
   protected would be fabrication; the caller passing a prior-bar peak is what
   makes the measured benefit real.
4. **Vendor-neutral key names.** `breakeven_r`/`lock_r`/`lock_profit_r`/
   `buffer_pct` are the canonical names; `ratchet_*` aliases exist only so an
   existing deployment's config keeps working.
"""
from __future__ import annotations

DEFAULTS = {
    "breakeven_r": 0.8,     # peak needed (in R) before the stop moves to cost
    "lock_r": 1.5,          # peak needed before profit is locked in
    "lock_profit_r": 0.6,   # stage 2 parks the stop this far past entry, in R
    "buffer_pct": 0.002,    # stage 1 = entry + this (covers round-trip cost)
}

ALIASES = {
    "breakeven_r": ("breakeven_r", "ratchet_breakeven_r"),
    "lock_r": ("lock_r", "ratchet_lock_r"),
    "lock_profit_r": ("lock_profit_r", "ratchet_lock_profit_r"),
    "buffer_pct": ("buffer_pct", "ratchet_buffer_pct"),
}


def rules(config=None):
    """Resolve the four thresholds, preferring the canonical key names."""
    value = dict(DEFAULTS)
    for canonical, names in ALIASES.items():
        for name in names:
            if config and config.get(name) is not None:
                value[canonical] = float(config[name])
                break
    return value


def stage_for(peak_r, config=None):
    """Which ladder stage a favorable excursion of `peak_r` has earned.

    0 = untouched, 1 = breakeven, 2 = profit locked. Stages never decrease: the
    caller stores the stage and this function is only asked what the peak implies,
    so a vanished peak cannot undo a locked stop.
    """
    value = rules(config)
    if peak_r >= value["lock_r"]:
        return 2
    if peak_r >= value["breakeven_r"]:
        return 1
    return 0


def locked_level(direction, entry, risk, peak_r, config=None):
    """The stop level the ladder implies, or None if no stage is reached.

    `risk` is the per-unit distance between entry and the plan's stop: the R that
    the position was sized against, so stages stay in the same units the plan used.
    """
    entry, risk = float(entry), float(risk)
    if risk <= 0:
        return None
    stage = stage_for(peak_r, config)
    if stage == 0:
        return None
    value = rules(config)
    sign = 1 if direction == "long" else -1
    if stage == 2:
        return entry + sign * risk * value["lock_profit_r"]
    return entry + sign * max(0.0, entry * value["buffer_pct"])


def effective_stop(direction, base_stop, locked):
    """The stop that should actually protect the position: never looser than `base_stop`.

    A long's protection is the HIGHER of the plan stop and the ladder level, so a
    ladder level below the original stop (possible if `buffer_pct` is small and the
    plan stop is tight) is ignored rather than accepted as a widening.
    """
    if locked is None:
        return float(base_stop)
    base, locked = float(base_stop), float(locked)
    return max(base, locked) if direction == "long" else min(base, locked)


def is_tighter(direction, level, reference):
    """True when `level` protects at least as much as `reference`, with no tolerance.

    Used to decide whether an amendment is worth a cancel+replace: equal levels are
    not "tighter", so an already-ratcheted stop is never re-submitted on every tick.
    """
    if level is None:
        return False
    level, reference = float(level), float(reference)
    return level > reference if direction == "long" else level < reference
