"""The skill's tool lives in the core, because "tell Claude …" also runs without a model (session.py)."""
from timmy_core.tools.claude import TellClaude

__all__ = ["TellClaude"]
