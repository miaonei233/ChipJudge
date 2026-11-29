# ==============================================================================
# File          : chipjudge/ranker/rating.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-11-30
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Gaussian-prior Bradley-Terry MAP solver with Laplace and flip/cycle penalties.
# Change Log    :
#   - 0.1.0 (2026-11-30) [miaonei (喵内)]: Initial open-source release.
# ==============================================================================

"""Gaussian-prior Bradley-Terry MAP estimator with Laplace + disagreement uncertainty."""

from __future__ import annotations

from math import exp, isfinite, log1p, sqrt, ulp
from typing import Any, Iterable


def linear_solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve a symmetric positive-definite linear system via Gauss-Jordan elimination."""
    rows = [list(row) + [value] for row, value in zip(matrix, rhs)]
    n = len(rows)
    for i in range(n):
        pivot = rows[i][i]
        for col in range(i, n + 1):
            rows[i][col] /= pivot
        for j, row in enumerate(rows):
            if j == i:
                continue
            scale = row[i]
            for col in range(i, n + 1):
                row[col] -= scale * rows[i][col]
    return [row[-1] for row in rows]


def posterior(
    scores: list[float],
    observations: list[tuple[int, int, float]],
    precision: float,
) -> tuple[float, list[float], list[list[float]]]:
    """Evaluate Gaussian-prior Bradley-Terry log-posterior, gradient, and negative Hessian."""
    n = len(scores)
    objective = -precision * sum(value * value for value in scores) / 2
    grad = [-precision * value for value in scores]
    hessian = [[precision if i == j else 0.0 for j in range(n)] for i in range(n)]
    for a, b, wins in observations:
        diff = scores[a] - scores[b]
        z = exp(-abs(diff))
        p = 1 / (1 + z) if diff >= 0 else z / (1 + z)
        objective += wins * diff - max(0.0, diff) - log1p(z)
        grad[a] += wins - p
        grad[b] -= wins - p
        weight = p * (1 - p)
        hessian[a][a] += weight
        hessian[b][b] += weight
        hessian[a][b] -= weight
        hessian[b][a] -= weight
    return objective, grad, hessian


def in_cycle(start: int, graph: list[set[int]]) -> bool:
    """Return True if ``start`` belongs to a directed preference cycle."""
    pending = list(graph[start])
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if node == start:
            return True
        if node not in seen:
            seen.add(node)
            pending.extend(graph[node])
    return False


def rate(
    candidate_ids: Iterable[str],
    matches: Iterable[dict[str, Any]],
    *,
    prior_variance: float = 1.0,
    k: float = 1.0,
) -> dict[str, dict[str, float]]:
    """Compute Bradley-Terry MAP mean, Laplace variance, uncertainty penalty, and conservative score.

    Conservative score is defined as:
        ``conservative_score = score - k * sqrt(posterior_variance + uncertainty_penalty)``

    where ``uncertainty_penalty`` penalizes AB/BA position flips, ties, and preference cycles.
    """
    if not isfinite(prior_variance) or prior_variance <= 0 or not isfinite(k) or k < 0:
        raise ValueError("Invalid Bradley-Terry prior_variance or conservative multiplier k")
    ids = sorted(candidate_ids)
    index = {key: i for i, key in enumerate(ids)}
    if len(ids) != len(index):
        raise ValueError("Duplicate candidate_id in rating input")

    n = len(ids)
    observations: list[tuple[int, int, float]] = []
    appearances = [0] * n
    disagreement = [0] * n
    ties = [0] * n
    wins_total = [0.0] * n
    graph: list[set[int]] = [set() for _ in ids]

    for match in matches:
        a, b = index[match["cand_a"]], index[match["cand_b"]]
        winner = match["winner"]
        if a == b or winner not in ("A", "B", "TIE"):
            raise ValueError("Invalid Bradley-Terry match record")
        consistent = match["position_consistent"]
        if type(consistent) is not bool or (not consistent and winner != "TIE"):
            raise ValueError("Position-inconsistent match must be recorded as TIE")
        wins = {"A": 1.0, "B": 0.0, "TIE": 0.5}[winner]
        observations.append((a, b, wins))
        appearances[a] += 1
        appearances[b] += 1
        wins_total[a] += wins
        wins_total[b] += 1.0 - wins
        if not consistent:
            disagreement[a] += 1
            disagreement[b] += 1
        elif winner == "TIE":
            ties[a] += 1
            ties[b] += 1
        elif winner == "A":
            graph[a].add(b)
        else:
            graph[b].add(a)

    scores = [0.0] * n
    precision = 1.0 / prior_variance
    hessian: list[list[float]] = []
    for _ in range(100):
        objective, grad, hessian = posterior(scores, observations, precision)
        step = linear_solve(hessian, grad)
        if max(map(abs, step), default=0.0) <= 1e-9:
            break
        rounding = 8 * ulp(max(1.0, abs(objective)))
        fraction = 1.0
        while fraction > 1e-8:
            candidate = [value + fraction * delta for value, delta in zip(scores, step)]
            if posterior(candidate, observations, precision)[0] >= objective - rounding:
                scores = candidate
                break
            fraction /= 2
        else:
            raise RuntimeError("Bradley-Terry line search did not converge")
    else:
        raise RuntimeError("Bradley-Terry MAP did not converge")

    ratings: dict[str, dict[str, float]] = {}
    for i, key in enumerate(ids):
        laplace = linear_solve(hessian, [float(i == j) for j in range(n)])[i]
        comparisons = max(1, appearances[i])
        penalty = prior_variance * (
            (disagreement[i] + 0.5 * ties[i]) / comparisons + 0.5 * in_cycle(i, graph)
        )
        variance = laplace + penalty
        ratings[key] = {
            "wins": wins_total[i],
            "score": scores[i],
            "score_var": variance,
            "posterior_variance": laplace,
            "uncertainty_penalty": penalty,
            "conservative_score": scores[i] - k * sqrt(variance),
        }
    return ratings
