"""ClaimPilot claims processing worker.

Background companion of the main application: it parses uploaded documents,
asks the fraud-scoring agent for a risk verdict, applies the straight-through
auto-approval rules and releases stale claim locks at shift end.
"""

__all__ = ["__version__"]

__version__ = "1.0.0"
