#!/usr/bin/env python3
"""Auto-promotion monitor: drive the strategy loop unattended, silently when idle.

Design mirrors the other monitors in this directory:

- **Silent by default.** No output means no delivery, no tokens. It only prints when the
  decision engine found something to act on, so an idle market costs nothing.
- **Off unless the operator opts in.** `state/autopromote.json` `auto_promote_enabled`
  absent or false -> the monitor exits 0 without even reading the registry.
- **Two-phase.** `execute` (also in that file) decides whether an action is applied or
  merely reported. Default is report-only, so turning the monitor on cannot silently
  change live strategy; someone has to enable execution as a second, deliberate step.
- **Never loosens a gate.** All gating lives in the repo (`autopromote.decide` ->
  `strategy_registry.promote` / `adopt`); this script only formats the outcome.
- **One attempt per action.** Each applied action is recorded, and a `none` decision stays
  quiet, so the monitor cannot spam a refusal every tick.

Exit codes: 0 always unless the underlying command fails, so a transient repo error shows up
as a cron failure rather than as silence.
"""
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(os.environ.get("TRADING_SYSTEM_ROOT", "/opt/data/trading_system"))
POLICY = ROOT / "state" / "autopromote.json"


def policy():
    try:
        return json.loads(POLICY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}                      # missing or malformed = off, never a crash


def python():
    """The repo's interpreter if it exists, else whatever runs this scheduler."""
    candidate = ROOT / ".venv" / "bin" / "python"
    return str(candidate) if candidate.exists() else sys.executable


def run(args):
    result = subprocess.run([python(), str(ROOT / "scripts" / "autopromote.py")] + args,
                            cwd=str(ROOT), text=True, capture_output=True)
    if result.returncode != 0:
        return None, (result.stderr or result.stdout or "").strip()[:300]
    try:
        return json.loads(result.stdout), None
    except ValueError:
        return None, "unparseable output: " + result.stdout.strip()[:200]


def main():
    value = policy()
    if not value.get("auto_promote_enabled"):
        return 0                                   # not opted in: nothing to say
    execute = bool(value.get("execute"))
    decision, error = run(["decide"])
    if error or not decision:
        print("⚠️ 策略自动晋升检查失败: " + str(error))
        return 1
    action = decision.get("action")
    if action == "none":
        return 0                                   # the quiet path: zero output, zero cost
    label = {"promote_canary": "晋升到 canary",
             "promote_active": "晋升到 active（替换现任）",
             "rollback": "回滚"}.get(action, action)
    if not execute:
        print("🚀 策略委员会决定「%s」但未执行（execute=false）\n· 原因: %s\n· 回复「执行」我立刻落地"
              % (label, decision.get("reason")))
        return 0
    applied, error = run(["run", "--execute"])
    if error or not applied:
        print("⚠️ 策略自动执行失败: " + str(error or applied))
        return 1
    if not applied.get("applied"):
        return 0
    detail = []
    if applied.get("adopted"):
        detail.append("· 新版本 %s（原 %s）" % (applied["adopted"], applied.get("from")))
        for key, val in sorted((applied.get("changes") or {}).items()):
            detail.append("  · %s = %s" % (key, val))
    if applied.get("status"):
        detail.append("· 状态 → %s" % applied["status"])
    if applied.get("detail"):
        detail.append("· 依据: %s" % applied["detail"])
    print("�� 策略已自动%s\n%s" % (label, "\n".join(detail)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
