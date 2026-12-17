"""Northline 2.0 — Predict.fun BNB-only depth-aware paper arbitrage engine."""

from .config import Settings, load_settings
from .types import (
    Classification,
    ConditionType,
    Direction,
    LifecycleState,
    ObservationMode,
    ReasonCode,
    Side,
    StrategyKind,
)

__version__ = "2.0.0"

__all__ = [
    "Settings",
    "load_settings",
    "Classification",
    "ConditionType",
    "Direction",
    "LifecycleState",
    "ObservationMode",
    "ReasonCode",
    "Side",
    "StrategyKind",
    "__version__",
]
