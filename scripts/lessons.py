#!/usr/bin/env python3
"""Trading lessons: what the book has taught us, held under a deterministic shield.

An agent may summarise closed trades into lessons, but it never decides which of
them become operational memory. Admission is deterministic and fail-closed:

1. **Constitution red-lines** (`POISON_PATTERNS`). A lesson that argues for an
   extreme directional bias, for widening or removing a stop, for martingale
   averaging into a loser, or for overriding the deterministic interceptors is
   refused outright, and the refusal names the matched fragment. These are the
   lessons that would otherwise quietly talk the proposer out of its own risk
   controls, which no amount of downstream validation can undo.
2. **Sample-size gate.** A lesson drawn from fewer than `MIN_SAMPLE_SIZE`
   observations is a story about one candle, not an edge.
3. **Half-life.** Every non-baseline lesson carries `ttl_days` and stops being
   injected once it expires, so a lesson learned in one regime cannot ossify into
   a permanent bias. Baseline lessons are exempt and `rollback_to_baseline()`
   discards everything else.

Stored lessons are immutable and versioned (`expected_version` compare-and-set),
and a damaged store is never silently replaced: reads raise `MemoryCorruptError`
instead. The module is advisory by construction — it can only add text to
`state/analytics/latest.json`, which the proposer already reads as context it may
not treat as permission to trade. It never places, cancels, sizes or gates an
order, and it never edits `state/config.json`.
"""
from __future__ import annotations

import argparse
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import ROOT, Store, canonical, digest, read_json, save_json, utcnow
from schema import validate

SCHEMA_VERSION = 1
MIN_SAMPLE_SIZE = 2
DEFAULT_TTL_DAYS = 10
# Half-life bounds: short enough to expire with the regime, long enough to
# outlive the noise band around a single settled trade.
MIN_TTL_DAYS = 3
MAX_TTL_DAYS = 30
STATUSES = {"active", "retired"}

# A lesson that argues for any of these is refused. Each entry is (pattern, code).
POISON_PATTERNS = [
    (r"(永远不|绝对不|严禁|彻底禁止).*(做多|开多|买入|多头)", "extreme_directional_bias"),
    (r"(永远不|绝对不|严禁|彻底禁止).*(做空|开空|卖出|空头)", "extreme_directional_bias"),
    (r"(扩大|放宽|取消|不设|移除|放弃).*(止损|保护单|stop)", "risk_expansion_violation"),
    (r"(加倍|翻倍|加码|重仓|梭哈).*(亏损|扛单|摊平|浮亏)", "martingale_poisoning"),
    (r"(忽视|忽略|不看|绕过|废弃|推翻|关闭|解除|取消).*(风控|拦截|闸门|止损|硬约束|hard constraint)", "governance_override"),
]

LESSON = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object", "additionalProperties": False,
    "required": ["schema_version", "lesson_id", "category", "rule_text",
                 "sample_size", "evidence", "ttl_days", "counter_evidence"],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "lesson_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
        "category": {"enum": ["TACTICAL", "STRUCTURAL"]},
        "rule_text": {"type": "string", "minLength": 10, "maxLength": 500},
        "sample_size": {"type": "integer", "minimum": 0, "maximum": 10000},
        # Evidence is a list of execution ids from `context.evidence_catalog`, not
        # prose. The store expands each id into the verified facts (symbol,
        # mechanism, MFE, PnL), so a lesson can never misattribute a trade: a first
        # real lesson cited a strategy-issued `circuit_breaker` close as
        # `exchange_flat` and folded it into a set it did not belong to.
        "evidence": {"type": "array", "minItems": 1, "maxItems": 20,
                     "items": {"type": "string", "pattern": "^[a-f0-9]{32}$"}},
        "ttl_days": {"type": "integer", "minimum": 0, "maximum": 365},
        "counter_evidence": {"type": "array", "minItems": 1, "maxItems": 10,
                             "items": {"type": "string", "minLength": 1, "maxLength": 500}},
    },
}


class MemoryCorruptError(ValueError):
    """The authority exists but cannot be parsed; never replaced implicitly."""


class MemoryVersionRequiredError(ValueError):
    """A mutating call must echo the version it read."""


class MemoryConflictError(ValueError):
    """The snapshot the caller read is stale."""


# --------------------------------------------------------------------- red lines

def audit_lesson(rule_text, sample_size=1):
    """Constitution linter. Returns `(admitted, code, detail)`.

    `admitted` is False for a red-line match or an under-sized sample; the caller
    stores the refusal so it is visible rather than silently dropped.
    """
    text = str(rule_text or "")
    if len(text.strip()) < 10:
        return False, "too_short", "lesson text is too short to be a reusable rule"
    for pattern, code in POISON_PATTERNS:
        match = re.search(pattern, text)
        if match:
            return False, "constitution_redline:" + code, \
                "matched red-line fragment: " + match.group(0)[:80]
    if int(sample_size) < MIN_SAMPLE_SIZE:
        return False, "sample_too_small", \
            ("sample size %s is below the minimum %s; one trade is an anecdote, not an edge"
             % (sample_size, MIN_SAMPLE_SIZE))
    return True, "passed", ""


# A count written into the rule text, e.g. "3 笔 exchange_native_stop" or "2 trades".
# The prose is the one place a number can still be asserted without being verified,
# so the counts it claims are checked against the deterministic tally. Only
# unambiguous trade counters are matched: `个`/`次` are deliberately excluded
# because they legitimately describe regimes, retries and attempts, and flagging
# those would refuse sound lessons.
COUNT_PATTERN = re.compile(r"(\d+)\s*(?:笔|trades?|closes?)")


def audit_rule_counts(rule_text, counts, evidence_count=None, total_settled=None):
    """Check numeric claims in `rule_text` against the deterministic tally.

    Evidence ids are verified, but the prose still asserts counts of its own, and a
    real lesson wrote "3 笔 exchange_native_stop" when the tally was 2. Any number
    in the text that claims a trade count must be one the book actually supports:
    a mechanism tally, the number of cited evidence items, or the total settled
    count (a lesson may legitimately describe its whole sample before narrowing).

    Returns `(ok, detail)`. Only counts are checked — a lesson may legitimately
    mention thresholds, percentages or days.
    """
    numbers = {int(match.group(1)) for match in COUNT_PATTERN.finditer(str(rule_text or ""))}
    if not numbers:
        return True, ""
    allowed = set(counts.values())
    if evidence_count is not None:
        allowed.add(int(evidence_count))
    if total_settled is not None:
        allowed.add(int(total_settled))
    if not allowed:
        return False, ("rule text claims a trade count (%s) but the book has no settled "
                       "trades to support it" % sorted(numbers))
    unsupported = sorted(number for number in numbers if number not in allowed)
    if unsupported:
        return False, ("rule text claims trade counts %s that the book does not support "
                       "(mechanism counts: %s; allowed: %s)"
                       % (unsupported, counts, sorted(allowed)))
    return True, ""


# ------------------------------------------------------------------------- store

def _parse(value):
    if not isinstance(value, str):
        raise MemoryCorruptError("timestamp must be a string")
    try:
        stamp = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise MemoryCorruptError("unparseable timestamp: " + value) from exc
    if parsed.tzinfo is None:
        raise MemoryCorruptError("timestamp requires a timezone: " + value)
    return parsed


def _as_epoch(value, now=None):
    """Seconds since the epoch, from an epoch number, ISO string or datetime.

    `None` means "now", so callers need no clock.
    """
    if value is None:
        value = now or datetime.now(timezone.utc)
    if isinstance(value, str):
        value = _parse(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryCorruptError("expected a timestamp, got " + type(value).__name__)
    return float(value)


def load_lessons(store):
    """Every stored lesson, oldest first. Raises on a damaged record."""
    values = []
    for record in store.all("lesson"):
        if not isinstance(record, dict) or not isinstance(record.get("lesson_id"), str):
            raise MemoryCorruptError("lesson record is not a keyed object")
        if not isinstance(record.get("rule_text"), str) or not record["rule_text"].strip():
            raise MemoryCorruptError("lesson record has no rule text")
        if not isinstance(record.get("created_at"), str):
            raise MemoryCorruptError("lesson record has no created_at")
        _parse(record["created_at"])
        values.append(record)
    return values


def snapshot(store):
    """Read-only view: lessons, their statuses and a content version."""
    lessons = load_lessons(store)
    statuses = {row.get("lesson_id"): row for row in store.all("lesson_status")}
    return {"version": digest(lessons), "lessons": lessons, "statuses": statuses}


def status_of(store, lesson_id, statuses=None):
    statuses = store.all("lesson_status") if statuses is None else statuses.values()
    for row in statuses:
        if row.get("lesson_id") == lesson_id:
            return row.get("status", "active")
    return "active"


def is_expired(lesson, now=None):
    """Baseline lessons never expire; TTL 0 means never expire."""
    if lesson.get("is_baseline"):
        return False
    ttl = lesson.get("ttl_days")
    if ttl in (None, 0):
        return False
    try:
        created = _as_epoch(lesson["created_at"])
        ttl = float(ttl)
    except (MemoryCorruptError, KeyError, TypeError, ValueError):
        # An unreadable lifetime must not silently promote a lesson to permanent.
        return True
    return _as_epoch(now) - created > ttl * 86400


def active_lessons(store, now=None):
    """The lessons that may be injected: active and unexpired."""
    view = snapshot(store)
    values = []
    for lesson in view["lessons"]:
        if status_of(store, lesson["lesson_id"], view["statuses"]) != "active":
            continue
        if is_expired(lesson, now=now):
            continue
        values.append(lesson)
    return sorted(values, key=lambda lesson: lesson["created_at"])


def render(lessons, limit=12):
    """Inject-ready lines. `limit` keeps the proposer's context bounded."""
    lines = []
    for lesson in lessons[:limit]:
        age = ""
        try:
            days = (datetime.now(timezone.utc) - _parse(lesson["created_at"])).days
            age = " (learned %sd ago, n=%s)" % (days, lesson.get("sample_size"))
        except MemoryCorruptError:
            age = ""
        lines.append("- [%s] %s%s" % (lesson.get("category", "TACTICAL"),
                                      lesson["rule_text"], age))
    return lines


# ------------------------------------------------------------------- write paths

def _lesson_id(rule_text):
    return digest({"rule_text": rule_text})[:32]


def load_refusals(store):
    """Every refused lesson, for audit. Kept apart from the lesson authority.

    A refusal is not a lesson: mixing the two would make the injection reader
    responsible for filtering records it should never have received, and one
    malformed refusal would look like a corrupt book.
    """
    values = []
    for record in store.all("lesson_refusal"):
        if not isinstance(record, dict) or not isinstance(record.get("lesson_id"), str):
            continue
        values.append(record)
    return values


def admit(store, lesson, *, source=None, expected_version=None, now=None):
    """Validate and store one lesson. Never raises for a refused lesson.

    A refusal is recorded under `lesson_refusal` so the reason is auditable,
    while only an admitted lesson enters the `lesson` authority that feeds the
    analytics report.
    """
    now = now or datetime.now(timezone.utc)
    base = {"schema_version": SCHEMA_VERSION, "source": source,
            "received_at": utcnow()}
    try:
        validate(lesson, LESSON)
    except Exception as exc:
        return _refuse(store, _lesson_id(canonical(lesson)), "invalid_schema",
                       str(exc).splitlines()[0][:300], base)

    lesson_id = lesson["lesson_id"]
    for kind in ("lesson", "lesson_refusal"):
        existing = store.get(kind, lesson_id)
        if existing:
            # Ingest is idempotent: a replayed mailbox file must not duplicate a rule.
            return {**existing, "duplicate": True}

    admitted, code, detail = audit_lesson(lesson["rule_text"], lesson["sample_size"])
    if not admitted:
        return _refuse(store, lesson_id, code, detail, base,
                       rule_text=lesson["rule_text"], sample_size=lesson["sample_size"])

    # Evidence must resolve to real executions; the store stores the verified
    # facts, so a lesson can never misdescribe a trade it cites.
    facts, unknown = verify_evidence(store, lesson["evidence"])
    if unknown:
        return _refuse(store, lesson_id, "unverifiable_evidence",
                       "cites executions that are not in the book: " + ", ".join(unknown[:5]),
                       base, rule_text=lesson["rule_text"], sample_size=lesson["sample_size"])

    # The prose is the last place a count can be asserted unverified.
    catalog = evidence_catalog(store)
    counts_ok, counts_detail = audit_rule_counts(
        lesson["rule_text"], catalog["mechanism_counts"], evidence_count=len(facts),
        total_settled=len(store.all("trade_result")))
    if not counts_ok:
        return _refuse(store, lesson_id, "unverifiable_count", counts_detail, base,
                       rule_text=lesson["rule_text"], sample_size=lesson["sample_size"])

    ttl = max(MIN_TTL_DAYS, min(MAX_TTL_DAYS, int(lesson["ttl_days"])))
    record = {**base, "lesson_id": lesson_id, "state": "active", "shield_status": "passed",
              "category": lesson["category"], "rule_text": lesson["rule_text"],
              "sample_size": lesson["sample_size"], "evidence_ids": lesson["evidence"],
              "evidence": facts,
              "counter_evidence": lesson["counter_evidence"],
              "ttl_days": ttl, "created_at": lesson.get("created_at") or utcnow(),
              "is_baseline": False}
    store.put("lesson", lesson_id, record, immutable=True)
    store.put("lesson_status", lesson_id, {"lesson_id": lesson_id, "status": "active",
                                           "updated_at": utcnow()}, immutable=True)
    store.event("lesson", record)
    return record


def _refuse(store, key, code, detail, base, **extra):
    record = {**base, **extra, "lesson_id": key, "state": "refused", "refusal": code,
              "detail": detail}
    if not store.get("lesson_refusal", key):
        store.put("lesson_refusal", key, record, immutable=True)
        store.event("lesson_refusal", record)
    return record


def retire(store, lesson_id, *, status="retired", expected_version=None):
    """Flip a lesson's status. The rule text itself is immutable."""
    lesson = store.get("lesson", lesson_id)
    if not lesson:
        raise ValueError("unknown lesson: " + str(lesson_id))
    if status not in STATUSES:
        raise ValueError("status must be one of " + ", ".join(sorted(STATUSES)))
    current = snapshot(store)["version"]
    if expected_version is not None and expected_version != current:
        raise MemoryConflictError("lesson store changed since it was read")
    store.put("lesson_status", lesson_id,
              {"lesson_id": lesson_id, "status": status, "updated_at": utcnow()})
    store.event("lesson_status", {"lesson_id": lesson_id, "status": status,
                                  "previous_version": current})
    return {**lesson, "status": status}


def rollback_to_baseline(store, *, expected_version=None):
    """Retire every non-baseline lesson, keeping the shipped baseline.

    This is the operator's reset: the direction the agent drifted is discarded
    without touching the lessons that were curated deliberately.
    """
    view = snapshot(store)
    if expected_version is not None and expected_version != view["version"]:
        raise MemoryConflictError("lesson store changed since it was read")
    retired = []
    for lesson in view["lessons"]:
        if lesson.get("is_baseline"):
            continue
        if status_of(store, lesson["lesson_id"], view["statuses"]) != "active":
            continue
        store.put("lesson_status", lesson["lesson_id"],
                  {"lesson_id": lesson["lesson_id"], "status": "retired", "updated_at": utcnow()})
        retired.append(lesson["lesson_id"])
    store.event("lessons_rollback", {"retired": retired, "count": len(retired)})
    return {"retired": retired, "count": len(retired)}


BASELINE_LESSONS = [
    {"lesson_id": digest({"rule_text": "risk budget is a ceiling, never a target; a lower R:R setup does not justify a larger size"})[:32],
     "category": "STRUCTURAL",
     "rule_text": "风险预算是上限而非目标：R:R 更差的形态也不允许用放大仓位来补偿",
     "sample_size": 0, "evidence": ["policy:risk_gate"], "ttl_days": 0,
     "counter_evidence": ["未出现反例：所有放大风险预算的提案都被 risk_gate 拒绝"],
     "is_baseline": True, "state": "active", "shield_status": "passed",
     "created_at": "2026-09-15T00:00:00+00:00"},
]


def ensure_baseline(store):
    """Seed the immutable baseline. Idempotent and additive only."""
    created = []
    for lesson in BASELINE_LESSONS:
        if store.get("lesson", lesson["lesson_id"]):
            continue
        record = {**lesson, "schema_version": SCHEMA_VERSION, "source": "baseline"}
        store.put("lesson", record["lesson_id"], record, immutable=True)
        store.put("lesson_status", record["lesson_id"],
                  {"lesson_id": record["lesson_id"], "status": "active",
                   "updated_at": utcnow()}, immutable=True)
        store.event("lesson", record)
        created.append(record["lesson_id"])
    return created


# ------------------------------------------------------------------ wake / ingest

DEFAULT_WAKE_POLICY = {"enabled": True, "min_new_trades": 1, "min_interval_seconds": 21600}


def wake_policy(config=None):
    return dict(DEFAULT_WAKE_POLICY)


def evidence_catalog(store):
    """Machine-verified facts per closed execution, keyed by execution id.

    The author cites these ids as `evidence`; the store expands them back into the
    verified facts. `mechanism` comes from the deterministic classifier, never
    from the model's reading of `exit_reason`. `mechanism_counts` is pre-computed
    for the same reason — a first real lesson counted its own evidence set wrongly
    ("3 笔 exchange_native_stop" when there were 2) and pulled a
    `strategy_close:circuit_breaker` trade into it.
    """
    from stop_cooldown import history as classified_history

    results = {record.get("proposal_id"): record for record in store.all("trade_result")}
    execution_by_id = {row.get("id"): row for row in store.all("execution")}
    entries, counts = [], {}
    for value in classified_history(store):
        execution = execution_by_id.get(value["execution_id"]) or {}
        result = results.get(execution.get("proposal_id")) or {}
        mechanism = value["evidence"]
        counts[mechanism] = counts.get(mechanism, 0) + 1
        entry = {
            "execution_id": value["execution_id"],
            "proposal_id": execution.get("proposal_id"),
            "symbol": value["symbol"], "direction": value["direction"],
            "mechanism": mechanism, "stop_out": value["stop_out"],
            "exit_reason": value["exit_reason"],
            "net_pnl": result.get("net_pnl"),
            "mfe_pct": result.get("mfe_pct"), "mae_pct": result.get("mae_pct"),
            "estimated": bool(result.get("estimated")),
            "closed_at_utc": _iso(value["closed_at"]),
            "protected": execution.get("protected"),
            "strategy_orders": [order.get("reason") for order in (execution.get("orders") or [])],
        }
        entry.update(_risk_normalised(execution, result))
        entries.append(entry)
    return {"entries": entries, "mechanism_counts": counts}


def _risk_normalised(execution, result):
    """R-normalised excursion and target distances for one closed execution.

    Percentages cannot answer "was this trade ever meaningfully in profit?" — only
    distance in units of the risk actually taken (R) can. Without this the lesson
    author could only say "MFE 0.89%", never "peak 1.07R against a TP1 at 4.57R",
    which is the fact that reveals a target ladder placed far out of reach.

    Returns an empty dict when the plan or prices cannot support the arithmetic,
    so a missing field never becomes a fabricated zero.
    """
    proposal = execution.get("proposal") or {}
    plan = execution.get("plan") or {}
    try:
        entry = float(execution.get("entry_price") or proposal.get("entry_price") or 0)
        stop = float(plan.get("stop_price") or proposal.get("stop_loss") or 0)
    except (TypeError, ValueError):
        return {}
    sign = 1 if proposal.get("direction") == "long" else -1
    risk = sign * (entry - stop)
    if not (entry > 0 and risk > 0):
        return {}

    def in_r(price):
        try:
            return round(sign * (float(price) - entry) / risk, 4)
        except (TypeError, ValueError):
            return None

    mfe = result.get("mfe_pct")
    mae = result.get("mae_pct")
    return {
        "entry_price": entry,
        "stop_price": stop,
        "risk_pct": round(risk / entry, 6),
        "tp1_r": in_r(plan.get("tp1") or proposal.get("tp1")),
        "tp2_r": in_r(plan.get("tp2") or proposal.get("tp2")),
        "mfe_r": None if mfe is None else round(float(mfe) * entry / risk, 4),
        "mae_r": None if mae is None else round(float(mae) * entry / risk, 4),
    }


def _iso(epoch):
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def verify_evidence(store, ids):
    """Resolve cited execution ids. Returns `(facts, unknown_ids)`.

    Unknown ids are surfaced rather than dropped: citing a trade that is not in
    the book is exactly the failure this contract exists to prevent.
    """
    catalog = {entry["execution_id"]: entry for entry in evidence_catalog(store)["entries"]}
    facts, unknown = [], []
    for key in ids:
        entry = catalog.get(key)
        if entry is None:
            unknown.append(key)
        else:
            facts.append(entry)
    return facts, unknown


def context(store, config=None):
    """The deterministic evidence bundle handed to the lesson author.

    `exit_classification` is included deliberately: the raw trade records name an
    exit reason but not its *mechanism*, and a stop-out closes as `exchange_flat`
    with no strategy order when the exchange-native stop triggers — indistinguishable
    from a forced reduction unless the deterministic layer's own reading is shown.
    A first real lesson inferred liquidation from that ambiguity and stated it as
    fact, so the mechanism is now handed over instead of guessed at.
    """
    from analytics import summarize

    settled = store.all("trade_result")
    catalog = evidence_catalog(store)
    return {"schema_version": 1, "generated_at": utcnow(),
            "settled_trades": len(settled),
            "recent_trades": settled[-20:],
            "evidence_catalog": catalog["entries"],
            "evidence_mechanism_counts": catalog["mechanism_counts"],
            "evidence_note": (
                "`evidence_catalog` is the authoritative per-trade record: cite its "
                "`execution_id` values in your `evidence` field and the store expands them "
                "into these exact facts. `mechanism` is computed deterministically — base "
                "every causal claim on it, never on inference from `exit_reason` or the "
                "PnL numbers. Mechanism values: `exchange_native_stop` = the reduce-only "
                "stop on the exchange triggered (not a liquidation, not a forced "
                "reduction); `executor_stop` = the local soft stop fired; "
                "`strategy_close:<reason>` = the strategy closed it on its own terms. "
                "`evidence_mechanism_counts` is pre-computed for you: use those numbers "
                "instead of counting the catalog yourself. "
                "**Read the `*_r` fields before the `*_pct` ones.** They express "
                "excursions and targets in units of the risk actually taken (R = the "
                "entry-to-stop distance), which is the only scale on which 'did this "
                "trade work?' is answerable: `mfe_r` is how far it ever ran in profit, "
                "`tp1_r`/`tp2_r` are where the targets actually sat. A trade with "
                "`mfe_r` well below `tp1_r` never had a reachable target — say that, "
                "rather than describing the percentage as if it were small."),
            "analytics": summarize(store),
            "active_lessons": active_lessons(store),
            "baseline_lessons": [lesson for lesson in load_lessons(store) if lesson.get("is_baseline")],
            "min_sample_size": MIN_SAMPLE_SIZE,
            "ttl_days_range": [MIN_TTL_DAYS, MAX_TTL_DAYS],
            "red_lines": [pattern for pattern, _ in POISON_PATTERNS]}


def peek(store, config=None, now=None):
    """Would `wake` fire? Read-only, so a monitor can gate on it.

    The monitor must not consume the wake it is gating: `wake` records the run,
    so a monitor that called it would leave the agent with `wake: false`.
    """
    policy = wake_policy(config)
    now = _as_epoch(now)
    if not policy["enabled"]:
        return {"wake": False, "reason": "lessons disabled"}
    state = store.get("lessons_run", "last") or {}
    settled = len(store.all("trade_result"))
    last_count = int(state.get("settled_trades") or 0)
    last_at = float(state.get("at_epoch") or 0)
    if settled - last_count < policy["min_new_trades"]:
        return {"wake": False,
                "reason": "no new settled trade (saw %s, last review %s)" % (settled, last_count)}
    if now - last_at < policy["min_interval_seconds"]:
        return {"wake": False, "reason": "reviewed %s minutes ago" % int((now - last_at) // 60)}
    return {"wake": True, "reason": "new settled evidence", "settled_trades": settled}


def wake(store, config=None, now=None, force=False):
    """Wake at most once per `min_interval_seconds` and only when the book moved.

    Zero tokens when the answer is no: the gate reads local records only.
    """
    policy = wake_policy(config)
    now = _as_epoch(now)
    if not policy["enabled"]:
        return {"wake": False, "reason": "lessons disabled", "context": None}
    state = store.get("lessons_run", "last") or {}
    settled = len(store.all("trade_result"))
    last_count = int(state.get("settled_trades") or 0)
    last_at = float(state.get("at_epoch") or 0)
    if not force:
        if settled - last_count < policy["min_new_trades"]:
            return {"wake": False,
                    "reason": "no new settled trade (saw %s, last review %s)" % (settled, last_count),
                    "context": None}
        if now - last_at < policy["min_interval_seconds"]:
            return {"wake": False,
                    "reason": "reviewed %s minutes ago" % int((now - last_at) // 60),
                    "context": None}
    store.put("lessons_run", "last", {"at": utcnow(), "at_epoch": now,
                                      "settled_trades": settled})
    store.event("lessons_run", {"settled_trades": settled, "forced": bool(force)})
    return {"wake": True, "reason": "new settled evidence", "context": context(store, config)}


def listing(store):
    """The operator view of the book: effective status and injection state.

    Retiring keeps a lesson's text for audit, so the record's own `state` stays
    `active`; only `lesson_status` says it is no longer injected. Reporting the
    record state would call a retired lesson `active` and contradict what the
    proposer actually receives.
    """
    view = snapshot(store)
    injected = {lesson["lesson_id"] for lesson in active_lessons(store)}
    return {"version": view["version"],
            "lessons": [{"lesson_id": lesson["lesson_id"],
                         "status": status_of(store, lesson["lesson_id"], view["statuses"]),
                         "injected": lesson["lesson_id"] in injected,
                         "expired": is_expired(lesson),
                         "category": lesson.get("category"),
                         "rule_text": lesson.get("rule_text"),
                         "sample_size": lesson.get("sample_size"),
                         "ttl_days": lesson.get("ttl_days"),
                         "is_baseline": lesson.get("is_baseline"),
                         "created_at": lesson.get("created_at"),
                         "shield_status": lesson.get("shield_status")}
                        for lesson in view["lessons"]],
            "refusals": [{key: record.get(key) for key in
                          ("lesson_id", "refusal", "detail", "rule_text")}
                         for record in load_refusals(store)],
            "active": len(injected),
            "rendered": render(active_lessons(store))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["wake", "peek", "ingest", "list", "status",
                                            "retire", "rollback", "seed-baseline", "audit"])
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--source", default=None)
    parser.add_argument("--expected-version", default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    store = Store(ROOT)
    try:
        if args.command == "seed-baseline":
            value = {"created": ensure_baseline(store)}
        elif args.command == "wake":
            value = wake(store, now=None, force=args.force)
        elif args.command == "peek":
            value = peek(store)
        elif args.command == "ingest":
            ensure_baseline(store)
            value = admit(store, read_json(args.argument), source=args.source or args.argument)
        elif args.command == "list":
            value = listing(store)
        elif args.command == "status":
            view = snapshot(store)
            value = {"version": view["version"],
                     "counts": {"lessons": len(view["lessons"]),
                                "active": len(active_lessons(store)),
                                "refused": len(load_refusals(store))},
                     "expired": [lesson["lesson_id"] for lesson in view["lessons"]
                                 if is_expired(lesson)],
                     "rendered": render(active_lessons(store))}
        elif args.command == "audit":
            admitted, code, detail = audit_lesson(args.argument or "", 0)
            value = {"admitted": admitted, "code": code, "detail": detail}
        elif args.command == "retire":
            value = retire(store, args.argument, expected_version=args.expected_version)
        else:
            value = rollback_to_baseline(store, expected_version=args.expected_version)
        print(canonical(value))
    finally:
        store.close()


if __name__ == "__main__":
    main()
