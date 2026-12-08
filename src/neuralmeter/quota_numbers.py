from __future__ import annotations

import math
from decimal import Decimal, DecimalException


def parse_json_decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except DecimalException as exc:
        raise ValueError("invalid JSON number") from exc


def number_in_range(value: object, minimum: int, maximum: int) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite() and Decimal(minimum) <= value <= Decimal(maximum)
    if isinstance(value, int):
        return minimum <= value <= maximum
    if isinstance(value, float):
        return math.isfinite(value) and minimum <= value <= maximum
    return False


def finite_number_to_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(result) or value != 0 and result == 0:
        return None
    return result


def remaining_fraction_percent(value: object) -> float | None:
    if not number_in_range(value, 0, 1):
        return None
    if value == 1:
        return 0.0
    if value == 0:
        return 100.0
    remaining = finite_number_to_float(value)
    if remaining is None:
        return None
    percent = (1.0 - remaining) * 100.0
    return percent if math.isfinite(percent) and percent != 0 else None


def bounded_percent(value: object) -> float | None:
    if not number_in_range(value, 0, 100):
        return None
    return finite_number_to_float(value)
