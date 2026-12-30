"""Small helpers for hand-written Qt stylesheets.

shadcn.py owns the application-wide stylesheet. A few workspaces add a sheet
of their own on top of it; what those need in common lives here, so that no
workspace has to import another one (or keep a private copy) to get it.
"""
import os
import tempfile

from PySide6.QtGui import QColor

from ui.python.shadcn import icon


def rgba(hex_color: str, alpha: float) -> str:
    """``#rrggbb`` token + alpha -> ``rgba(r,g,b,a)`` for QSS tints."""
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha:.2f})"


def icon_file(name: str, size: int, color: str) -> str:
    """Render a Tabler icon to a PNG on disk and return a QSS-safe path.

    ``QComboBox::down-arrow``, tree branch indicators and friends only take
    ``image: url(...)``, so the glyph has to exist as a file; one per
    (name, size, colour) is cached in the temp dir. Forward slashes: QSS
    chokes on Windows backslashes.
    """
    key = color.lstrip("#").replace("(", "").replace(")", "").replace(",", "_").replace(".", "")
    path = os.path.join(tempfile.gettempdir(), f"eds-icon-{name}-{size}-{key}.png")
    if not os.path.exists(path):
        icon(name, size, color).pixmap(size, size).save(path, "PNG")
    return path.replace("\\", "/")
