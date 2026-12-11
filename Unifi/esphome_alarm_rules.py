"""ESPHome entity -> Protect Alarm Manager webhook rules (pure helpers, no network).

Protect 7.3.74 lets an alarm in Alarm Manager start from a "Webhook" trigger with a user-defined
Trigger ID. The integration API call `POST /v1/alarm-manager/webhook/{id}` fires every alarm whose
webhook trigger has that ID (docs/protect-alarm-webhooks.md). The call carries nothing but the ID, so
a rule here decides *when* to call *which* ID:

- binary_sensor: when the entity becomes active (`on`), inactive (`off`) or either (`both`);
- event (buttons): when one of the chosen event types arrives (none chosen = any);
- sensor (numbers): when the value reaches `threshold` going up (`above`) or down (`below`). It fires
  once per crossing and re-arms only after the value has gone back past the threshold by `hysteresis`.

Every rule has a cooldown: a rule that fired less than `cooldown_s` ago is suppressed. Nothing fires
on the first value after the Bridge (re)starts: that is a state, not a change.

Rules are plain dicts (stored in Web/data/protect_alarms.json, see Web/protect_alarms.py); the per-rule
runtime state (`armed`, `last_fired`) is a separate dict so evaluation stays a pure function.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, Optional

BINARY_MODES = ("on", "off", "both")
NUMERIC_MODES = ("above", "below")
DEFAULT_COOLDOWN_S = 30.0
MAX_COOLDOWN_S = 86400.0
# Protect takes any string as Trigger ID; keep to one URL path segment without spaces.
_WEBHOOK_ID_RE = re.compile(r"^[^\s/?#%\\]{1,128}$")
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

FIRE = "fire"
COOLDOWN = "cooldown"


def rule_kind(entity_kind: str) -> Optional[str]:
    """ESPHome entity kind -> rule kind ('binary', 'event', 'numeric'), None when rules don't apply."""
    return {"binary_sensor": "binary", "event": "event", "sensor": "numeric"}.get(entity_kind or "")


def valid_webhook_id(value: str) -> bool:
    return bool(_WEBHOOK_ID_RE.match(value or ""))


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if math.isnan(v) or math.isinf(v):
        raise ValueError(f"{name} must be a number")
    return v


def normalise_rule(raw: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """Validate a rule coming from the API for an entity of rule kind `kind`. Raises ValueError with a
    message for the GUI. Returns only the known fields."""
    if kind not in ("binary", "event", "numeric"):
        raise ValueError("alarm triggers work for binary sensors, events and numeric sensors only")
    webhook_id = str(raw.get("webhook_id") or "").strip()
    if not valid_webhook_id(webhook_id):
        raise ValueError("webhook ID: copy the Trigger ID from the alarm in Protect (1-128 characters, no spaces or /?#%)")
    cooldown = _number(raw.get("cooldown_s", DEFAULT_COOLDOWN_S), "cooldown")
    if not 0 <= cooldown <= MAX_COOLDOWN_S:
        raise ValueError("cooldown must be 0-86400 seconds")
    rule: Dict[str, Any] = {"webhook_id": webhook_id, "cooldown_s": cooldown, "enabled": bool(raw.get("enabled", True)),
                            "kind": kind}
    mode = str(raw.get("mode") or "").strip()
    if kind == "binary":
        mode = mode or "on"
        if mode not in BINARY_MODES:
            raise ValueError("condition must be on (becomes active), off (becomes inactive) or both")
        rule["mode"] = mode
    elif kind == "event":
        types = raw.get("event_types") or []
        if isinstance(types, str):
            types = [t for t in re.split(r"[,\s]+", types) if t]
        if not isinstance(types, (list, tuple)) or not all(isinstance(t, str) and _EVENT_TYPE_RE.match(t) for t in types):
            raise ValueError("event types must be names like press, double_press, long_press")
        rule["mode"] = "event"
        rule["event_types"] = sorted(set(types))
    else:
        mode = mode or "above"
        if mode not in NUMERIC_MODES:
            raise ValueError("condition must be above or below")
        rule["mode"] = mode
        rule["threshold"] = _number(raw.get("threshold"), "threshold")
        hyst = _number(raw.get("hysteresis", 0), "hysteresis")
        if hyst < 0:
            raise ValueError("hysteresis must be 0 or more")
        rule["hysteresis"] = hyst
    return rule


def describe(rule: Dict[str, Any], unit: str = "") -> str:
    """Short text for the GUI and the history, e.g. 'becomes active', 'above 30 °C (re-arms below 29 °C)'."""
    mode = rule.get("mode")
    if mode == "on":
        return "becomes active"
    if mode == "off":
        return "becomes inactive"
    if mode == "both":
        return "any change"
    if mode == "event":
        types = rule.get("event_types") or []
        return ("event " + ", ".join(types)) if types else "any event"
    u = f" {unit}" if unit else ""
    t, hy = rule.get("threshold"), rule.get("hysteresis") or 0
    fmt = lambda v: f"{v:g}"  # noqa: E731
    if mode == "above":
        return f"at or above {fmt(t)}{u}" + (f" (re-arms below {fmt(t - hy)}{u})" if hy else "")
    if mode == "below":
        return f"at or below {fmt(t)}{u}" + (f" (re-arms above {fmt(t + hy)}{u})" if hy else "")
    return str(mode)


def _numeric(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def _reached(rule: Dict[str, Any], v: float) -> bool:
    return v >= rule["threshold"] if rule["mode"] == "above" else v <= rule["threshold"]


def _rearmed(rule: Dict[str, Any], v: float) -> bool:
    hy = rule.get("hysteresis") or 0
    return v < rule["threshold"] - hy if rule["mode"] == "above" else v > rule["threshold"] + hy


def condition_met(rule: Dict[str, Any], state: Dict[str, Any], prev: Any, value: Any) -> bool:
    """Does this state update satisfy the rule's condition? Updates `state['armed']` for numeric rules.
    `prev` is the entity's value before this update (None after a Bridge start), `value` the new one."""
    kind = rule.get("kind")
    if kind == "binary":
        if not isinstance(prev, bool) or not isinstance(value, bool) or prev == value:
            return False
        mode = rule.get("mode")
        return mode == "both" or (mode == "on" and value) or (mode == "off" and not value)
    if kind == "event":
        if not isinstance(value, str) or not value:
            return False
        types = rule.get("event_types") or []
        return not types or value in types
    if kind == "numeric":
        v = _numeric(value)
        if v is None:
            return False
        if state.get("armed") is None:
            p = _numeric(prev)
            if p is None:  # first value: take it as the baseline, never fire on it
                state["armed"] = not _reached(rule, v)
                return False
            state["armed"] = not _reached(rule, p)
        if state["armed"] and _reached(rule, v):
            state["armed"] = False
            return True
        if not state["armed"] and _rearmed(rule, v):
            state["armed"] = True
        return False
    return False


def evaluate(rule: Dict[str, Any], state: Dict[str, Any], prev: Any, value: Any, now: float) -> Optional[str]:
    """FIRE, COOLDOWN (condition met but the rule fired less than cooldown_s ago) or None.
    Mutates `state` (armed, last_fired)."""
    if not rule.get("enabled", True):
        return None
    if not condition_met(rule, state, prev, value):
        return None
    last = state.get("last_fired")
    if last is not None and now - last < float(rule.get("cooldown_s", DEFAULT_COOLDOWN_S)):
        return COOLDOWN
    state["last_fired"] = now
    return FIRE


def matching(rules: Iterable[Dict[str, Any]], device_id: str, entity: str) -> list:
    return [r for r in rules if r.get("device_id") == device_id and r.get("entity") == entity]
