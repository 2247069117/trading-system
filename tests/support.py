"""Test support: deployment-independent configuration and environment (issue #20).

Unit tests must never depend on the workspace `state/config.json`, which may
carry uncommitted local overrides (for example `mode: live`), nor on deployment
environment variables exported by the Hermes supervisor process.
"""
import json
import os
from pathlib import Path

CONFIG_FIXTURE = Path(__file__).with_name("fixtures") / "config.json"
ENV_KEYS = (
    "TRADING_MODE",
    "TRADING_ENABLE_LIVE",
    "TRADING_WATCHDOG_FAILURE_THRESHOLD",
    "TRADING_WATCHDOG_MAX_AGE_SECONDS",
    "TRADING_SETTLEMENT_GAP_SECONDS",
    "TRADING_GRID_ENABLE_LIVE",
    "TRADING_ALERT_WEBHOOK_URL",
)


def base_config(**overrides):
    """A valid demo config, independent of the workspace state/config.json."""
    value = json.loads(CONFIG_FIXTURE.read_text(encoding="utf-8"))
    value["mode"] = "demo"
    value.update(overrides)
    return value


def clear_env():
    """Remove deployment environment overrides; returns them for restoration."""
    return {key: os.environ.pop(key, None) for key in ENV_KEYS}


def restore_env(saved):
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
