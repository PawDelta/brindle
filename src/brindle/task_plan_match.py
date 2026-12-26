"""Which of a person's tasks a plan may be about: TF-IDF word matching, on this machine.

The text fields, tokenizer, weighting and threshold are the ones that were measured; changing
one means measuring again. The background word weights are counts only, in
``data/task_match_weights.json``: how many background texts hold each word and each character
3 to 5 gram, out of ``texts``.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

_WEIGHTS = Path(__file__).parent / "data" / "task_match_weights.json"
_MIN_SCORE = 0.19
_MOST = 3


@dataclass(frozen=True)
class PlanText:
    title: str
    first_lines: str


@dataclass(frozen=True)
class TaskText:
    doc_id: str
    title: str


def grams(text: str) -> tuple[list[str], list[str]]:
    """``text``'s words, and the character 3 to 5 grams of each word padded with spaces."""
    words = "".join(c if c.isalnum() else " " for c in text.casefold()).split()
    chars = [w[i:i + n] for w in (f" {w} " for w in words) for n in (3, 4, 5) for i in range(len(w) - n + 1)]
    return words, chars


@cache
def _weights() -> tuple[int, list[dict[str, int]]]:
    """The number of background texts, and each word's and each gram's document count.

    A few entries are left out of the file: they match a pattern the repo's mechanical rule
    bans on added lines. Those words are scored like any word the table doesn't know, so
    their scores differ slightly from the measured ones."""
    data = json.loads(_WEIGHTS.read_text(encoding="utf-8"))
    return data["texts"], [{item: int(count) for count, items in data[kind].items() for item in items.split("|")}
                           for kind in ("words", "chars")]


def _embed(text: str) -> list[dict[str, float]]:
    texts, frequencies = _weights()
    vectors = []
    for items, df in zip(grams(text), frequencies):
        v = {k: (1 + math.log(n)) * (math.log((1 + texts) / (1 + df.get(k, 0))) + 1)
             for k, n in Counter(items).items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        vectors.append({k: x / norm for k, x in v.items()})
    return vectors


def _cos(a: dict[str, float], b: dict[str, float]) -> float:
    return sum(x * b.get(k, 0) for k, x in a.items())


def rank(plan: PlanText, tasks: Sequence[TaskText]) -> list[tuple[TaskText, float]]:
    """Every task with its score, best first (equal scores keep the order given). Claims nothing."""
    title, full = _embed(plan.title), _embed(f"{plan.title}. {plan.first_lines}")
    scored = []
    for task in tasks:
        words, chars = _embed(task.title)
        score = (.25 * (.3 * _cos(words, title[0]) + .7 * _cos(words, full[0]))
                 + .75 * (.3 * _cos(chars, title[1]) + .7 * _cos(chars, full[1])))
        scored.append((task, score))
    return sorted(scored, key=lambda pair: -pair[1])


def shortlist(plan: PlanText, tasks: Sequence[TaskText]) -> list[TaskText]:
    """The tasks worth asking about: at most three, best first, none scoring too low."""
    return [task for task, score in rank(plan, tasks)[:_MOST] if score >= _MIN_SCORE]
