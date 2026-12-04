"""Dark theme palette, ttk styling, and button factory for the Tkinter controller."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any


BG = "#12161f"
CARD_BG = "#1b2130"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SUCCESS = "#22c55e"
WARN = "#f59e0b"
DANGER = "#ef4444"
FG = "#e5e7eb"
MUTED = "#9ca3af"
BORDER = "#2a3347"


def configure_styles(root: tk.Tk) -> None:
    """Apply dark theme styling across ttk widgets and combobox popdowns."""
    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=CARD_BG)
    style.configure("TLabel", background=CARD_BG, foreground=FG, font=("Segoe UI", 10))
    style.configure("Header.TLabel", background=BG, foreground=FG, font=("Segoe UI", 13, "bold"))
    style.configure("CardTitle.TLabel", background=CARD_BG, foreground="#93c5fd", font=("Segoe UI", 10, "bold"))
    style.configure("Muted.TLabel", background=CARD_BG, foreground=MUTED, font=("Segoe UI", 9))
    style.configure(
        "TCheckbutton",
        background=CARD_BG,
        foreground=FG,
        indicatorbackground="#0f131c",
        indicatorforeground=FG,
        font=("Segoe UI", 9),
    )
    style.map(
        "TCheckbutton",
        background=[("active", CARD_BG), ("selected", CARD_BG)],
        foreground=[("active", FG), ("disabled", MUTED)],
        indicatorbackground=[("selected", ACCENT), ("active", "#1e293b")],
        indicatorforeground=[("selected", "#ffffff")],
    )
    style.configure(
        "Dark.TCombobox",
        fieldbackground="#0f131c",
        background="#252e42",
        foreground=FG,
        arrowcolor=FG,
        bordercolor=BORDER,
        darkcolor=BORDER,
        lightcolor=BORDER,
        selectbackground="#0f131c",
        selectforeground=FG,
        insertcolor=FG,
        padding=(8, 5),
    )
    style.map(
        "Dark.TCombobox",
        fieldbackground=[("readonly", "#0f131c"), ("focus", "#0f131c"), ("disabled", "#161b26")],
        foreground=[("readonly", FG), ("focus", FG), ("disabled", MUTED)],
        background=[("active", "#334155"), ("pressed", "#334155"), ("readonly", "#252e42")],
        arrowcolor=[("readonly", FG), ("active", "#ffffff"), ("disabled", MUTED)],
        selectbackground=[("readonly", "#0f131c"), ("focus", "#0f131c")],
        selectforeground=[("readonly", FG), ("focus", FG)],
        bordercolor=[("focus", ACCENT), ("!focus", BORDER)],
    )
    root.option_add("*TCombobox*Listbox.background", "#0f131c")
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))
    style.configure(
        "Horizontal.TProgressbar",
        troughcolor="#0f131c",
        background=ACCENT,
        bordercolor=BORDER,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
    )


def make_button(
    parent: tk.Misc,
    text: str,
    command: Any,
    bg: str = "#252e42",
    fg: str = FG,
    width: int | None = None,
) -> tk.Button:
    """Create a styled flat button matching the dark UI palette."""
    btn = tk.Button(
        parent,
        text=text,
        command=command,
        bg=bg,
        fg=fg,
        activebackground=ACCENT_HOVER,
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        padx=12,
        pady=6,
        cursor="hand2",
        font=("Segoe UI", 9, "bold"),
    )
    if width is not None:
        btn.configure(width=width)
    return btn
