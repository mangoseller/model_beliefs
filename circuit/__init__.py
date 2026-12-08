"""Unified 4-stage record-lookup, belief-leakage & lookback circuit package for Qwen3 (8B, 14B, 32B)."""
from circuit.program import (
    DEFAULT_PARAMS,
    HW_SPECS,
    KeyBlock,
    Qwen3Transcription,
    Registers,
)

__all__ = [
    "DEFAULT_PARAMS",
    "HW_SPECS",
    "KeyBlock",
    "Qwen3Transcription",
    "Registers",
]
