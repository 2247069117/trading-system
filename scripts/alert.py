"""Small, redacted alert sink for unattended operation."""
import hashlib
import json
import os
import time
from urllib.request import Request, urlopen

from common import canonical, utcnow


def emit(store, severity, code, message, details=None, cooldown=900):
    details = details or {}
    fingerprint = hashlib.sha256((severity + ":" + code + ":" + message).encode()).hexdigest()[:32]
    previous = store.get("alert", fingerprint)
    now = time.time()
    if previous and now - previous.get("sent_at_epoch", 0) < cooldown:
        return False
    payload = {"at": utcnow(), "severity": severity, "code": code, "message": message,
               "details": details, "fingerprint": fingerprint}
    store.put("alert", fingerprint, {**payload, "sent_at_epoch": now})
    store.event("alert", payload)
    endpoint = os.environ.get("TRADING_ALERT_WEBHOOK_URL")
    if not endpoint:
        return False
    # Generic JSON webhook; URLs and credentials are never written to logs or events.
    body = json.dumps({"text": f"[{severity}] {code}: {message}", "details": details}).encode()
    try:
        request = Request(endpoint, data=body, headers={"Content-Type": "application/json",
                                                        "User-Agent": "hermes-trading-alert/2"}, method="POST")
        with urlopen(request, timeout=5) as response:
            if response.status >= 300:
                raise RuntimeError("webhook status " + str(response.status))
    except Exception as exc:
        store.event("alert_delivery_failed", {"code": code, "reason": str(exc)[:200]})
    return True
