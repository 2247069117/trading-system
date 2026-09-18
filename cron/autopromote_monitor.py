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
    # Mint missing evidence BEFORE deciding. `replay_candidate` is reachable only from the
    # strategist CLI, so without this a staged challenger sits at the score gate with
    # sample_size 0: `decide` returns `none` every tick, every run exits 0, and the loop
    # looks perfectly healthy while never promoting anything. Bounded to one candidate per
    # tick because a full replay is minutes of work.
    prepared, prep_error = run(["prepare", "--limit", "1"])
    decision, error = run(["decide"])
    if error or not decision:
        print("⚠️ 策略自动晋升检查失败: " + str(error))
        return 1
    # A failed `prepare` was previously discarded into `prep_error` and never read, so a
    # broken evidence step was invisible unless `decide` also failed. Surface it: the
    # decision below is then made on stale evidence, which is worth knowing.
    if prep_error:
        print("⚠️ 回放证据生成失败（本轮决策基于已有证据）: " + str(prep_error))
    action = decision.get("action")
    if action == "none":
        # Evidence generation is progress worth one line (it happens once per candidate),
        # but a decision of `none` must stay silent or the job spams a refusal every tick.
        for row in (prepared or {}).get("prepared", []):
            print("🔬 已为候选 %s 生成回放证据：%s → %s 条（门槛通过=%s）"
                  % (row.get("version"), row.get("evidence_before"),
                     row.get("shadow_results"), row.get("eligible")))
        # A stalled candidate is NOT progress and must not be reported as evidence. Say what
        # is wrong instead: this is the line that would have explained baseline-14's sixteen
        # identical "0 → 0 条" ticks as "this candidate can never trade". Reported once, on
        # the tick that diagnoses it - a recorded stall is not reprinted, or the job would
        # spam a condition it cannot fix. `autopromote.py status` still lists it on demand.
        for row in (prepared or {}).get("stalled", []):
            if row.get("already_recorded"):
                continue
            print("🧱 候选 %s 无法生成证据：%s\n   · 处置：%s"
                  % (row.get("version"), row.get("reason"),
                     "该候选的配置不可变，此结论不会改变；建议 retire"
                     if row.get("permanent") else "证据补齐后会自动重试"))
        return 0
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
    print("🚀 策略已自动%s\n%s" % (label, "\n".join(detail)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
