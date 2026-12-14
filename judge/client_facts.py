"""Fact readers for a task against a client's own API (Phase 3).

A client task lists its facts in the tasks file instead of in code:

  {"name": "temperature_c", "path": "current_weather.temperature",
   "answer": "(-?\\d+(?:\\.\\d+)?)\\s*°C", "tolerance": 0.05}

From a body: the value at the dotted path (list items by index), or UNKNOWN when
the path is missing, the value is null or the body is not JSON.
From an answer: the first match of the regex (one group), as a number when it
parses as one. Rules stay deterministic: no model in the measurement loop.
"""
import re

from judge.facts import TOLERANCE, UNKNOWN, normalize

__all__ = ["UNKNOWN", "client_readers"]


def _at(body, path):
    node = body
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return UNKNOWN
    if node is None or isinstance(node, (dict, list)):
        return UNKNOWN
    return node


def _value(text):
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return text.strip()


def client_readers(task):
    facts = task["facts"]
    patterns = {}
    for fact in facts:
        name = fact["name"]
        tolerance = fact.get("tolerance")
        if tolerance is not None:
            if TOLERANCE.get(name, tolerance) != tolerance:
                raise ValueError(f"fact name {name!r} clashes with a built-in fact")
            TOLERANCE[name] = tolerance
        elif name in TOLERANCE:
            raise ValueError(f"fact name {name!r} clashes with a built-in fact")
        patterns[name] = re.compile(fact["answer"], re.I)

    def from_body(body):
        return {fact["name"]: _at(body, fact["path"]) for fact in facts}

    def from_answer(text):
        text = normalize(text)
        stated = {}
        for name, pattern in patterns.items():
            match = pattern.search(text)
            if match:
                stated[name] = _value(match.group(1))
        return stated

    return from_body, from_answer
