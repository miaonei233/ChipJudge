# ==============================================================================
# File          : chipjudge/_json_input.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-20
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Strict parsing for external JSON inputs.
# Change Log    :
#   - 0.1.0 (2026-12-20) [miaonei (喵内)]: Strict external JSON parsing.
# ==============================================================================

import json
from decimal import Decimal
from typing import Any, NoReturn


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _finite_float(token: str) -> Decimal:
    value = Decimal(token)
    if not value.is_finite():
        raise ValueError("JSON number must be finite")
    return value


def _invalid_constant(token: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant: {token}")


def loads(text: str) -> Any:
    """Reject ambiguous objects and non-finite values at every depth."""
    try:
        return json.loads(text, object_pairs_hook=_unique_object,
                          parse_float=_finite_float, parse_constant=_invalid_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc
