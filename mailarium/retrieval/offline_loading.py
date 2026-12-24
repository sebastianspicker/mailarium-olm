"""Keep Hugging Face model loads off the network while local-only loading is configured."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_OFFLINE_VARIABLES = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "DISABLE_SAFETENSORS_CONVERSION")

_lock = threading.Lock()
_depth = 0
_saved_environment: dict[str, str | None] = {}
_saved_hub_flag: Any = False


@contextmanager
def offline_model_load(enabled: bool) -> Iterator[None]:
    """Force the Hugging Face libraries offline while the block loads a model.

    Overlapping loads share the process-wide state: the first entry saves the original values and the last exit
    restores them, so one finished load never puts another back online.
    """
    if not enabled:
        yield
        return
    _enter()
    try:
        yield
    finally:
        _leave()


def _enter() -> None:
    global _depth, _saved_hub_flag
    constants = _hub_constants()
    with _lock:
        if _depth == 0:
            for name in _OFFLINE_VARIABLES:
                _saved_environment[name] = os.environ.get(name)
                os.environ[name] = "1"
            if constants is not None:
                # huggingface_hub reads the environment only once, at import.
                _saved_hub_flag = constants.HF_HUB_OFFLINE
                constants.HF_HUB_OFFLINE = True
        _depth += 1


def _leave() -> None:
    global _depth
    constants = _hub_constants()
    with _lock:
        _depth -= 1
        if _depth:
            return
        for name, value in _saved_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if constants is not None:
            constants.HF_HUB_OFFLINE = _saved_hub_flag


def _hub_constants() -> Any | None:
    try:
        from huggingface_hub import constants
    except ImportError:
        return None
    return constants
