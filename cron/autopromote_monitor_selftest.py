#!/usr/bin/env python3
"""Self-test for autopromote_monitor.py — the quiet paths matter most here.

The monitor can change which strategy is LIVE, so the assertions are mostly about what it
refuses to do: stay silent when not opted in, stay silent when the evidence supports no
action, and refuse to apply anything unless `execute` was deliberately turned on.

    python3 cron/autopromote_monitor_selftest.py
"""
import importlib.util
import io
import json
import pathlib
import sys
from contextlib import redirect_stdout

HERE = pathlib.Path(__file__).resolve().parent
MODULE_PATH = HERE / "autopromote_monitor.py"


def load(policy, decision, applied=None, fail=False):
    spec = importlib.util.spec_from_file_location("monitor_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.policy = lambda: policy

    def fake_run(args):
        if fail:
            return None, "boom"
        if args[0] == "decide":
            return decision, None
        return applied, None

    module.run = fake_run
    return module


def capture(module):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = module.main()
    return code, buffer.getvalue()


CASES = []


def case(name):
    def wrap(fn):
        CASES.append((name, fn))
        return fn
    return wrap


@case("absent policy is silent")
def _():
    module = load({}, {"action": "promote_canary"})
    code, out = capture(module)
    assert code == 0 and out == "", "must be silent when not opted in, got %r" % out


@case("disabled policy is silent even with a decision")
def _():
    module = load({"auto_promote_enabled": False}, {"action": "rollback"})
    code, out = capture(module)
    assert code == 0 and out == "", "must be silent, got %r" % out


@case("no action means no output (the zero-cost path)")
def _():
    module = load({"auto_promote_enabled": True, "execute": True}, {"action": "none"})
    code, out = capture(module)
    assert code == 0 and out == "", "a none decision must cost nothing, got %r" % out


@case("an action without execute reports but does not apply")
def _():
    module = load({"auto_promote_enabled": True, "execute": False},
                  {"action": "promote_canary", "reason": "gate cleared", "version": "baseline-9"})
    code, out = capture(module)
    assert code == 0, "dry-run should exit 0"
    assert "promote" in out.lower() or "晋升" in out, "must name the action: %r" % out
    assert "gate cleared" in out, "must carry the reason: %r" % out


@case("execute applies the action and reports what changed")
def _():
    module = load({"auto_promote_enabled": True, "execute": True},
                  {"action": "rollback", "reason": "worse", "version": "baseline-9"},
                  applied={"applied": True, "adopted": "baseline-13", "from": "baseline-12",
                           "changes": {"rr_min_medium": 1.2}, "detail": "0.10 vs -0.20"})
    code, out = capture(module)
    assert code == 0
    assert "baseline-13" in out and "rr_min_medium" in out, "must report the adoption: %r" % out
    assert "0.10 vs -0.20" in out, "must report the evidence: %r" % out


@case("an ineligible decision applies nothing and stays quiet")
def _():
    module = load({"auto_promote_enabled": True, "execute": True},
                  {"action": "promote_canary", "reason": "x", "version": "b-9"},
                  applied={"action": "promote_canary", "applied": False})
    code, out = capture(module)
    assert code == 0 and out == "", "a non-application must not push, got %r" % out


@case("a repo failure is reported as a cron failure")
def _():
    module = load({"auto_promote_enabled": True, "execute": True}, None, fail=True)
    code, out = capture(module)
    assert code == 1, "an error must surface as a non-zero exit"
    assert "失败" in out, "must say it failed: %r" % out


def main():
    failures = 0
    for name, fn in CASES:
        try:
            fn()
            print("PASS - %s" % name)
        except AssertionError as exc:
            failures += 1
            print("FAIL - %s | %s" % (name, exc))
        except Exception as exc:                       # noqa: BLE001 - report and continue
            failures += 1
            print("ERROR - %s | %s: %s" % (name, type(exc).__name__, exc))
    print("\nTOTAL: %d  PASS: %d  FAIL: %d" % (len(CASES), len(CASES) - failures, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
