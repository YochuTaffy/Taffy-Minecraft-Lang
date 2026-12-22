"""PySide6 desktop GUI for mc-lang-packer.

The GUI is a thin subprocess front end around the existing ``main.py`` CLI.
It does not import scanner, translator, report or resource-pack business
logic directly.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
