"""
registry.py — Driving models by name
====================================

    model = create_model("cruise", {"target_speed": 8.0})

A model module registers a factory with ``@register("name")``. Factories take
the model's config dict (``--model-config``). Models are imported lazily, so a
heavy model (e.g. TCP with torch) is only loaded when it is selected.
"""
from __future__ import annotations

import importlib
import json
import os
from typing import Callable

from autonomy.interfaces import DrivingModel

_FACTORIES: dict[str, Callable[[dict], DrivingModel]] = {}

# name -> module that registers it (imported on demand)
_MODULES = {
    "cruise": "autonomy.models.cruise",
    "tcp": "autonomy.models.tcp",
}


def register(name: str):
    def decorator(factory):
        _FACTORIES[name] = factory
        return factory
    return decorator


def available_models() -> list[str]:
    return sorted(set(_MODULES) | set(_FACTORIES))


def parse_config(value: str | None) -> dict:
    """--model-config: a JSON object, or the path of a JSON file."""
    if not value:
        return {}
    if os.path.isfile(value):
        with open(value, encoding="utf-8") as f:
            value = f.read()
    config = json.loads(value)
    if not isinstance(config, dict):
        raise ValueError("--model-config must be a JSON object")
    return config


def create_model(name: str, config: dict | None = None) -> DrivingModel:
    if name not in _FACTORIES and name in _MODULES:
        importlib.import_module(_MODULES[name])
    if name not in _FACTORIES:
        raise ValueError(f"unknown model '{name}' (available: {', '.join(available_models())})")
    return _FACTORIES[name](dict(config or {}))
