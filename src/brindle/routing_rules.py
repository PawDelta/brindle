"""Per-size preferences, keyed by size in the scoped routing_rules config."""

from collections.abc import Sequence

from typing_extensions import TypedDict


class RoutingRule(TypedDict, total=False):
    always: str
    if_busy: str
    then: list[str]     # further backups, in order: what a longer ordered list held
    avoid: list[str]


def check_structure(size: str, rule: RoutingRule) -> None:
    """Check the persisted shape independently of current model availability."""
    from brindle.config import WEIGHTS

    if size not in (*WEIGHTS, "reviewer"):
        raise ValueError(f"Unknown routing size {size!r}")
    if not isinstance(rule, dict) or set(rule) - {"always", "if_busy", "then", "avoid"}:
        raise ValueError("Unknown routing preference")
    if "avoid" in rule:
        avoided = rule["avoid"]
        if set(rule) != {"avoid"}:
            raise ValueError("Choose either Always use or Avoid")
        if not isinstance(avoided, list) or not all(isinstance(n, str) and n for n in avoided):
            raise ValueError("Avoid requires a list of profiles")
    for key in ("always", "if_busy"):
        if key in rule and not (isinstance(rule[key], str) and rule[key].strip()):
            raise ValueError(f"{key} requires a profile name")
    if "if_busy" in rule and ("always" not in rule or rule["if_busy"] == rule["always"]):
        raise ValueError("A backup requires a different preferred model")
    if "then" in rule and ("if_busy" not in rule or not isinstance(rule["then"], list)
                           or not all(isinstance(n, str) and n for n in rule["then"])):
        raise ValueError("Further backups require a backup and a list of profiles")


def validate_rule(size: str, rule: RoutingRule, pool: Sequence[str] | None, *, pins: Sequence[str]) -> None:
    """Raise ValueError for an invalid preference, including conflicts with runnable pins.
    ``pool`` None: a rule saved before, whose models needn't be able to run now."""
    check_structure(size, rule)
    avoided = rule.get("avoid", [])
    conflict = set(pins).intersection(avoided)
    if conflict:
        raise ValueError(f"An agent is pinned to {', '.join(sorted(conflict))} for {size}")
    if pool is None:
        return
    if avoided and not set(pool).difference(avoided):
        raise ValueError(f"Keep at least one eligible model for {size}")
    for key in ("always", "if_busy"):
        if key in rule and rule[key] not in pool:
            raise ValueError(f"{rule[key]!r} is unavailable for {size}")


def preferences(rule: RoutingRule, pins: Sequence[str] = ()) -> list[str]:
    """Explicit choices in precedence order; the caller checks their eligibility."""
    return list(dict.fromkeys(n for n in (*pins, rule.get("always"), rule.get("if_busy"), *rule.get("then", [])) if n))


def apply_rule(size: str, rule: RoutingRule, pool: Sequence[str], *, pins: Sequence[str] = ()) -> list[str]:
    """Apply one preference to the size's already eligible, ranked profiles."""
    allowed = [name for name in pool if name not in rule.get("avoid", [])]
    preferred = [name for name in preferences(rule, pins) if name in allowed]
    return preferred + [name for name in allowed if name not in preferred]
