"""Validate the normalized snapshot contract and select observable versions."""

from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite


@dataclass(frozen=True)
class Observation:
    key: str
    period: date
    available_at: datetime
    source: str
    values: dict

    def provenance(self):
        return {
            "period": self.period.isoformat(),
            "available_at": self.available_at.isoformat(),
            "source": self.source,
        }


def timestamp(raw):
    result = datetime.fromisoformat(raw)
    if result.utcoffset() is None:
        raise ValueError(f"timestamp needs a UTC offset: {raw!r}")
    return result


def named(row, field):
    value = row[field]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def number(row, field):
    value = row.get(field)
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
    ):
        raise ValueError(f"{field} must be a finite number or null")
    return value


def visible_observations(rows, *, key, fields, cutoff, as_of):
    """Return latest visible revisions per key and period, newest period first."""
    versions = {}
    seen = set()
    for row in rows:
        key_value = named(row, key)
        period = date.fromisoformat(row["period"])
        available_at = timestamp(row["available_at"])
        source = named(row, "source")
        values = {field: number(row, field) for field in fields}
        values["currency"] = named(row, "currency")
        if "capex" in values and values["capex"] is not None and values["capex"] < 0:
            raise ValueError("capex must be a nonnegative outlay")
        if period > as_of or available_at > cutoff:
            continue
        version = (key_value, period, available_at)
        if version in seen:
            raise ValueError(f"duplicate observation version: {key_value} {period} {available_at}")
        seen.add(version)
        observation = Observation(key_value, period, available_at, source, values)
        identity = (key_value, period)
        previous = versions.get(identity)
        if previous is None or previous.available_at < available_at:
            versions[identity] = observation

    by_key = {}
    for observation in sorted(versions.values(), key=lambda row: row.period, reverse=True):
        by_key.setdefault(observation.key, []).append(observation)
    return by_key
