"""Offline report-only dream review (manual CLI: ``scripts/dream.py``).

Nothing here runs on the trading path: a run reviews terminal decisions,
stages notes as a new ``dream_memory`` version, and writes a report. No note
is ever injected into any live prompt.
"""

from .memory import DreamMemoryError
from .service import DreamService

__all__ = ["DreamMemoryError", "DreamService"]
