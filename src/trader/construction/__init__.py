"""Portfolio Constructor (design section 11). Deterministic; never imports LLM code."""

from trader.construction.constructor import (
    CONSTRUCTOR_VERSION,
    ConstructionInputs,
    ConstructionResult,
    construct,
)
from trader.construction.params import ConstructionConfigError, ConstructionParams

__all__ = [
    "CONSTRUCTOR_VERSION",
    "ConstructionConfigError",
    "ConstructionInputs",
    "ConstructionParams",
    "ConstructionResult",
    "construct",
]
