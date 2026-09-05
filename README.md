# 双层交易系统 (Proposer + Verifier)

> 2026-09-05 重构。替代原策略A/B/C 单 agent 模式。
> 核心原则：**提案与审核分离、执行期不可修改、单次拒绝即作废**。

## 架构

```
[每30分钟]                  [提案通过]                [执行完毕/失效]
   │                            │                          │
   ▼                            ▼                          ▼
┌──────────────┐         ┌──────────────┐          ┌──────────────┐
│  Proposer    │ ──提案─▶│  Verifier    │──pass──▶│  Executor    │
│  MiniMax M3  │         │  Kimi K3     │         │  MiniMax M3  │
│              │ ◀─拒因──│              │         │  (硬编码)    │
└──────────────┘         └──────────────┘          └──────────────┘
                                                              │
                                                              ▼
                                                       ┌──────────────┐
                                                       │  Archive     │
                                                       │  (含拒绝标签)│
                                                       └──────────────┘
```

## 关键纪律（硬约束）

1. **单次拒绝即作废**：Verifier 拒绝后，Proposer 不得在原提案上修改再提交，必须从头生成新提案
2. **执行期不可修改**：Executor 启动后，Proposer/Verifier 均不得修改 SL/TP/仓位参数
3. **紧急退出**：仅在「1分钟内价格异动 >3%」时允许，需 Proposer + Verifier 双签
4. **时间止损分级**：
   - 24h 未达 TP1 → 强制减仓 50%
   - 48h 未达 TP1 → 强制平仓
5. **利润阈值**：净利润必须 > 资金费率 + 手续费，否则视为失败

## 高波动挂起

放弃事件日历模式，改用 ATR 分位数触发：

- 每轮提案前计算 BTC 1H ATR(14) 的 95 分位数（近 30 天）
- 若当前 1H ATR > 95 分位，本轮直接跳过提案
- 避免「非农前 30 分钟」这类需要外部日历的硬编码

## 文件结构

```
trading_system/
├── proposals/          # Proposer 输出的提案 JSON
│   └── YYYYMMDD_HHMM_proposal.json
├── verdicts/           # Verifier 输出的审核结果 JSON
│   └── YYYYMMDD_HHMM_verdict.json
├── executions/         # 执行中的方案状态
│   └── exec_<id>.json
├── archive/            # 已完结方案（含拒绝原因标签）
│   └── YYYYMMDD_HHMM_<outcome>.json
├── scripts/            # 可执行脚本
│   ├── proposer_agent.py      # MiniMax M3 驱动
│   ├── verifier_agent.py      # Kimi K3 驱动
│   ├── executor.py            # 执行引擎（硬编码逻辑）
│   ├── emergency_exit.py      # 紧急退出（双签）
│   └── common.py              # 共享工具（OKX API、状态读写）
└── state/              # 系统状态
    ├── config.json            # 全局配置（ATR 阈值、时间止损参数等）
    └── active_execution.json  # 当前执行中的方案（仅允许一个）
```

## 数据流

1. **Proposer (cron 30m)**：
   - 读取 ATR 分位数，若超阈值则退出
   - 收集市场数据（OKX MCP + 资金费率 + OI）
   - 生成提案 JSON → `proposals/<timestamp>_proposal.json`
   - **不主动触发 Verifier**，等 Verifier 下轮扫描

2. **Verifier (cron 5m + monitor)**：
   - **monitor 脚本**：`scripts/verifier_monitor.py` 每 5 分钟扫描 `proposals/` 目录
   - 若无未审核提案：输出空，agent 不被唤醒（0 token）
   - 若发现新提案：输出提案 ID 列表，monitor 检测到变化，唤醒 agent
   - agent 被唤醒后：
   - 读取提案，检查：
     * 入场价是否合理（与现价偏离 <0.5%）
     * 盈亏比 ≥1:2
     * 止损位是否在关键支撑/阻力外
     * 杠杆 ≤ 用户上限
     * 仓位 ≤ 用户上限
   - 输出 verdict JSON → `verdicts/<timestamp>_verdict.json`
   - 若 pass：写入 `state/active_execution.json`，Executor 下轮接管
   - 若 reject：归档提案+verdict，本轮结束

3. **Executor (cron 5m，仅在 active_execution.json 存在时运行)**：
   - 读取 active_execution.json
   - 检查止盈/止损/时间止损
   - 触发即执行平仓
   - 执行完毕后归档到 `archive/`

4. **Emergency Exit (cron 1m)**：
   - 检测 1 分钟价格异动 >3%
   - 若触发，同时调用 Proposer + Verifier 双签
   - 双签通过则强制平仓

## 拒绝原因标签（用于 Proposer 学习）

每个被 Verifier 拒绝的提案必须打标签：
- `entry_too_far`：入场价偏离现价 >0.5%
- `rr_too_low`：盈亏比 <1:2
- `sl_too_close`：止损在噪声区间内
- `leverage_too_high`：杠杆超限
- `position_too_large`：仓位超限
- `market_too_volatile`：ATR 超阈值（本次未提案但记录）

Proposer 每次启动时扫描最近 20 条归档，若某标签出现 ≥3 次，本轮跳过该模式。

## 旧系统迁移

- 策略A（已完结）→ `archive/strategy_a_log.md`
- 策略B（已完结）→ `archive/strategy_b_log.md`
- 旧 cron job：
  - `e77753aefdc3`（策略B监控）— 已暂停，待新系统上线后移除
  - `03bec81d9990`（复盘分析师）— 已暂停，待新系统上线后移除

## Skills 使用

- `okx-cex-market`：Proposer/Verifier 共用，获取行情数据
- `okx-cex-portfolio`：Executor 查持仓
- `okx-cex-trade`：Executor 下单
- `okx-sentiment-tracker`：Proposer 可选，情绪数据
- ~~`trading-plan-generator`~~：不用于自动化，仅用户交互
- ~~`okx-review`~~：独立工具，不参与新系统
