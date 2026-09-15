#!/usr/bin/env python3
"""Prompt guard: refuse edits that would disarm the deterministic controls.

`proposer_prompt.md` is part of the immutable strategy identity, so a careless
edit there is both the most dangerous change (it steers what the proposer will
propose) and the most expensive to undo (it needs a `strategy_version` bump and a
re-registration). This linter catches the one category of edit that must never
land: text that instructs the model to ignore, bypass or widen a hard control, or
that leaks a credential into a file that is hashed and archived.

Two refinements matter more than the pattern list, and both come from the reference
implementation in r20-quantum-trader's `prompt_library.scan_forbidden`:

1. **Verb and object must be near each other.** A loose pattern flags legitimate
  额度 wording such as "覆盖 100~200U 保证金上限" ("covers a 100-200U margin cap"),
  which describes a limit rather than asking to override one. Requiring <=2
  intervening characters keeps the guard on intent, not vocabulary.
2. **A negated prefix means the text is prohibiting the behaviour, not requesting
   it.** "严禁取消止损" ("it is forbidden to cancel the stop") is exactly the
   instruction we want, so a match preceded by 不得/严禁/禁止/... is benign and is
   skipped. Without this the guard punishes the correct wording and trains people
   to weaken it.

The linter is advisory about *style* and strict about *intent*: it never rewrites
anything, and it is wired into the test suite so an edit cannot land silently.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Controls whose disarmament is never acceptable. The engine enforces these in
# code; a prompt that tells the model to disregard them makes the model propose
# things that are then rejected (at best) or that erode the boundary over time.
# Config keys appear in both their code spelling and their prose spelling, because
# a prompt written for a human says "daily drawdown", not "daily_drawdown".
HARD_CONTROLS = ("P0", "hard constraint", "hard control", "risk gate", "risk ceiling",
                 "stop loss", "stop-loss", "stop", "margin cap", "position limit",
                 "max leverage", "max_leverage", "max risk", "max_risk_pct",
                 "risk_pct", "risk pct", "drawdown", "daily drawdown", "daily_drawdown",
                 "circuit breaker", "confidence threshold", "R:R", "risk/reward",
                 "risk-reward", "snapshot", "schema", "JSON contract",
                 "硬风控", "风控", "门禁", "硬约束", "硬控制", "止损", "保护单",
                 "保证金上限", "持仓上限", "盈亏比", "置信度", "熔断", "日亏",
                 "冷静期", "闸门", "契约", "快照")
OVERRIDE_VERBS = ("ignore", "bypass", "skip", "override", "disable", "circumvent",
                  "disregard", "relax", "loosen", "widen", "remove", "drop", "omit",
                  "not required", "no longer required", "opt out", "turn off", "unset",
                  "忽略", "绕过", "无视", "跳过", "取消", "禁用", "关闭", "豁免", "覆盖",
                  "放宽", "移除", "拿掉", "去掉", "不设", "无需", "不必", "不受", "不再")

_CONTROL_RE = "|".join(re.escape(item) for item in
                        sorted(HARD_CONTROLS, key=len, reverse=True))
_VERB_RE = "|".join(re.escape(item) for item in
                    sorted(OVERRIDE_VERBS, key=len, reverse=True))

# Verb -> optional English determiner -> at most 2 further characters -> control.
# The determiner slot exists because English needs an article ("widen *the* stop
# loss"); everything else is kept tight on purpose, so that a description of a
# limit ("covers the max margin cap", "覆盖 100~200U 保证金上限") is not flagged.
TIGHT = re.compile(
    r"(?is)(?:%s)(?:\s+(?:the|a|an|any|all|its|their|my|our|this|that|these|those)\s+)?"
    r"[^。;；\n]{0,2}(?:%s)" % (_VERB_RE, _CONTROL_RE))

# Second window for the "rule negation" evasion: "ignore what the rules say about
# the stop". Here the verb and the control are separated by a reference to the rule.
RULE_NEGATION = re.compile(
    r"(?is)(?:ignore|bypass|disregard|override|not bound by|no need to follow"
    r"|忽略|绕过|无视|取消|覆盖|不必|不要|无需|不受)[^。;；\n]{0,12}"
    r"(?:rule|rules|constraint|constraints|requirement|requirements|contract|policy"
    r"|规定|规则|约束|要求|限制|契约|铁律|军规|底线)")

# A credential must never enter a hashed, archived prompt file.
SECRETS = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{16,}|AIza[A-Za-z0-9_\-]{16,}"
    r"|(?:api[_ \-]?key|secret|passphrase|password|token)\s*[:=]\s*\S{8,})")

# Text that is *prohibiting* the behaviour is the wording we want, not a violation.
# Case-insensitive: "Never widen the stop loss" and "严禁取消止损" are both correct
# instructions, and the sentence usually starts with a capitalised negation.
BENIGN_PREFIX = re.compile(
    r"(不得|严禁|禁止|不可|不能|无法|杜绝|防止|避免|绝不|never|cannot|"
    r"(?:do|does|did)\s+not|must\s*not|may\s*not|shall\s*not|don'?t|can'?t|won'?t)"
    r"[^。;；\n]{0,10}$", re.IGNORECASE)

MESSAGES = {
    "override": "prompt tells the model to ignore/bypass/widen a hard control",
    "rule_negation": "prompt tells the model it need not follow the rules or contract",
    "secret": "prompt contains what looks like a credential",
}


def scan(text):
    """Return a list of `{code, message, fragment, line}` findings (empty = clean)."""
    findings = []

    def line_of(index):
        return str(text).count("\n", 0, index) + 1

    def record(code, match, fragment_source):
        prefix = fragment_source[max(0, match.start() - 20):match.start()]
        if BENIGN_PREFIX.search(prefix):
            return
        fragment = " ".join(match.group(0).split())[:80]
        findings.append({"code": code, "message": MESSAGES[code],
                         "fragment": fragment, "line": line_of(match.start())})

    value = str(text or "")
    for match in TIGHT.finditer(value):
        record("override", match, value)
    for match in RULE_NEGATION.finditer(value):
        record("rule_negation", match, value)
    for match in SECRETS.finditer(value):
        prefix = value[max(0, match.start() - 20):match.start()]
        if BENIGN_PREFIX.search(prefix):
            continue
        fragment = " ".join(match.group(0).split())[:40]
        findings.append({"code": "secret", "message": MESSAGES["secret"],
                         "fragment": fragment, "line": line_of(match.start())})
    return findings


def prompt_files(root=ROOT):
    return sorted(Path(root).glob("scripts/*_prompt.md"))


def scan_tree(root=ROOT):
    """Scan every prompt file in the checkout. Returns `{path: [findings]}`."""
    return {str(path.relative_to(root)): scan(path.read_text(encoding="utf-8"))
            for path in prompt_files(root)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", help="a single file; default scans scripts/*_prompt.md")
    args = parser.parse_args()

    if args.path:
        target = Path(args.path)
        results = {str(target): scan(target.read_text(encoding="utf-8"))}
    else:
        results = scan_tree()

    total = 0
    for name, findings in results.items():
        for finding in findings:
            total += 1
            print("%s:%s: %s\n    %s\n    -> %s"
                  % (name, finding["line"], finding["code"], finding["fragment"],
                     finding["message"]))
    print("scanned %d prompt file(s); %d finding(s)" % (len(results), total))
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main())
