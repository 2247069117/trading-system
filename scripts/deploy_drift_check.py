"""全量排查：部署副本 vs 仓库版本（同类 bug 已出现两次，需要系统性清一遍）。

已发现两例：
  1. grid_monitor.py —— 部署副本旧 2h27m，导致 auto_reopen 从未生效
  2. analytics.py  —— 部署副本旧 7 天，缺 lessons_block，导致心法从未到达 Proposer

部署目录 /opt/data/scripts/ 里的脚本可能来自仓库的 cron/ 或 scripts/。
逐个比对：一致 / 不一致（列出差异行数与 mtime）/ 仓库里找不到对应文件（孤儿）。
"""
import hashlib
import pathlib
import subprocess

HOME = pathlib.Path("/opt/data")
DEPLOY = HOME / "scripts"
REPO = HOME / "trading_system"
CANDIDATE_DIRS = [REPO / "cron", REPO / "scripts"]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def find_counterpart(name):
    for directory in CANDIDATE_DIRS:
        candidate = directory / name
        if candidate.exists():
            return candidate
    return None


deployed = sorted(p for p in DEPLOY.glob("*.py")) + sorted(DEPLOY.glob("*.sh"))
same, differ, orphan = [], [], []
for path in deployed:
    if ".bak-" in path.name:
        continue
    counterpart = find_counterpart(path.name)
    if counterpart is None:
        orphan.append(path)
    elif digest(path) == digest(counterpart):
        same.append((path, counterpart))
    else:
        differ.append((path, counterpart))

print("=== 部署目录: %s（%d 个脚本）===" % (DEPLOY, len(same) + len(differ) + len(orphan)))
print("  一致 : %d" % len(same))
print("  不一致: %d" % len(differ))
print("  孤儿 : %d（仓库里没有对应文件）" % len(orphan))

if differ:
    print("\n### 不一致（需要部署）###")
    for path, counterpart in differ:
        repo_text = counterpart.read_text(encoding="utf-8").splitlines()
        dep_text = path.read_text(encoding="utf-8").splitlines()
        result = subprocess.run(["diff", str(path), str(counterpart)], capture_output=True, text=True)
        changed = sum(1 for line in result.stdout.splitlines()
                      if line[:1] in "+-" and not line.startswith(("+++", "---")))
        only_deployed = set(dep_text) - set(repo_text)
        print("  %-26s 部署 %4d 行 / 仓库 %4d 行   差异 %3d 行  仓库更新 %s"
              % (path.name, len(dep_text), len(repo_text), changed,
                 path.stat().st_mtime < counterpart.stat().st_mtime))
        # 只看仓库新增的函数/关键字，判断功能缺了什么
        keywords = ("lessons", "auto_reopen", "horizon", "policy_horizon", "reopen")
        missing = [k for k in keywords
                   if k in counterpart.read_text(encoding="utf-8") and k not in path.read_text(encoding="utf-8")]
        if missing:
            print("     仓库版含而部署版缺的关键词: %s" % ", ".join(missing))

if orphan:
    print("\n### 孤儿（部署目录独有；确认是否应该进仓库）###")
    for path in orphan:
        print("  %-26s %5d 行" % (path.name, len(path.read_text(encoding="utf-8").splitlines())))

print("\n=== 结论 ===")
if differ:
    print("  有 %d 个部署副本落后于仓库 —— 每个都可能是「功能已写好但线上没生效」。"
          % len(differ))
else:
    print("  部署副本与仓库一致。")
