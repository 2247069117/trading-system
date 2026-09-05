"""Versioned contracts for untrusted agent output."""
from jsonschema import Draft202012Validator, FormatChecker

PRICE = {"type": "number", "exclusiveMinimum": 0, "maximum": 1e9}
TEXTS = {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string", "minLength": 1, "maxLength": 1000}}
ID = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
PROPOSAL = {"$schema":"https://json-schema.org/draft/2020-12/schema", "type":"object", "additionalProperties":False,
 "required":["schema_version","proposal_id","snapshot_id","created_at","symbol","direction","condition","signal_strength","entry_price","stop_loss","tp1","tp2","leverage","risk_pct","supporting_evidence","counter_evidence"],
 "properties":{"schema_version":{"const":2},"proposal_id":ID,"snapshot_id":ID,"created_at":{"type":"string","format":"date-time"},"symbol":{"type":"string","pattern":"^[A-Z0-9]+-USDT-SWAP$"},"direction":{"enum":["long","short"]},"condition":{"enum":["A","B","C"]},"signal_strength":{"enum":["strong","medium","weak"]},"entry_price":PRICE,"stop_loss":PRICE,"tp1":PRICE,"tp2":PRICE,"leverage":{"type":"integer","minimum":1,"maximum":3},"risk_pct":{"type":"number","exclusiveMinimum":0,"maximum":0.005},"supporting_evidence":TEXTS,"counter_evidence":TEXTS,"strategy_version":{"type":"string","pattern":"^[A-Za-z0-9._-]{1,64}$"},"feature_version":{"type":"string","pattern":"^[A-Za-z0-9._-]{1,64}$"},"prompt_hash":{"type":"string","pattern":"^[a-f0-9]{64}$"}}}
VERDICT = {"type":"object","additionalProperties":False,"required":["schema_version","proposal_id","proposal_hash","review_id","decision","reason_codes","reasoning"],"properties":{"schema_version":{"const":2},"proposal_id":ID,"review_id":ID,"proposal_hash":{"type":"string","pattern":"^[a-f0-9]{64}$"},"decision":{"enum":["pass","reject"]},"reason_codes":{"type":"array","maxItems":20,"uniqueItems":True,"items":{"enum":["evidence_insufficient","technical_invalid","risk_unacceptable","data_unavailable","timeout","no_objection"]}},"reasoning":{"type":"string","minLength":1,"maxLength":4000}}}

def validate(value, schema):
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)

def calculate_rr(proposal, entry=None, cost_fraction=0.0):
    entry = proposal["entry_price"] if entry is None else entry
    sign = 1 if proposal["direction"] == "long" else -1
    risk = sign * (entry - proposal["stop_loss"])
    reward = sign * (proposal["tp1"] - entry)
    cost = entry * cost_fraction
    return (reward - cost) / (risk + cost) if risk > 0 else -1.0
