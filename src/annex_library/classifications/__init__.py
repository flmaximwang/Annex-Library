"""Registry of pluggable catalog classification handlers."""

from __future__ import annotations

from .base import ClassificationHandler
from .doi import DoiClassification
from .isbn import IsbnClassification

BASE_CLASSIFICATION = ClassificationHandler()
CLASSIFICATIONS = {"doi": DoiClassification(), "isbn": IsbnClassification()}
KNOWN_CLASSIFICATIONS = frozenset(CLASSIFICATIONS)


def get_classification(name: str | None) -> ClassificationHandler:
    """Return the handler registered for ``name`` or the base handler."""
    if name is None:
        return BASE_CLASSIFICATION
    try:
        return CLASSIFICATIONS[name]
    except KeyError:
        expected = ", ".join(sorted(KNOWN_CLASSIFICATIONS))
        raise ValueError(
            f"Unknown classification {name!r}; expected one of {expected}"
        ) from None


__all__ = [
    "BASE_CLASSIFICATION",
    "CLASSIFICATIONS",
    "ClassificationHandler",
    "DoiClassification",
    "IsbnClassification",
    "KNOWN_CLASSIFICATIONS",
    "get_classification",
]
