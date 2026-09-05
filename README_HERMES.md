# Hermes runbook

This repository is a risk-controlled workflow, not a standalone exchange client. Hermes must run the proposer and verifier as untrusted workers, then invoke `scripts/supervisor.py` for the deterministic promotion step. No model may call an order tool directly.

1. Install `requirements.txt`, set `TRADING_SYSTEM_ROOT` to this checkout, and leave `state/config.json` in `demo` mode.
2. Run the proposer on its schedule. It writes an immutable v2 proposal with a market snapshot.
3. Run the verifier monitor every 15 seconds and review each pending proposal. The verifier writes an immutable pass or reject verdict.
4. Invoke `supervisor.py proposal.json verdict.json --current-price PRICE`. It validates the schema, hash, TTL, symbol allow-list and risk gate, then atomically creates `state/active_execution.json`.
5. The executor reconciles the claimed execution with OKX using client order IDs and reduce-only protection orders. Quantity must use OKX instrument metadata.
6. Run `emergency_detector.py` every few seconds. A trigger is an operational alert; the close must be performed by an exchange-native kill switch or deterministic executor path, without model dual-sign approval.

Set `mode` to `live` only after paper-trading evidence, and set `TRADING_ENABLE_LIVE=YES` in the Hermes process environment. Keep API keys outside the repository.
