"""Shared pytest setup: expose fixtures dir.

`halo_dashboard` is importable because `uv sync` installs the project
(editable) into the venv — no sys.path manipulation needed.
"""

from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"
