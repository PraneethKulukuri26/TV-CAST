"""Tkinter Remote Control GUI entrypoint (delegates to modular tvcast package)."""

from __future__ import annotations

from tvcast.gui.app import CastRemoteGUI, main
from tvcast.logging_utils import normalize_source_input

__all__ = ["CastRemoteGUI", "main", "normalize_source_input"]

if __name__ == "__main__":
    raise SystemExit(main())
