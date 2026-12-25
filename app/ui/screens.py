"""
Monitors as the screen capture sees them (physical pixels) and as Qt does (logical pixels, which are larger when
Windows scales the display to 125%, 150%...).
"""
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QGuiApplication


def monitor_geometry(monitor):
    """
    (rectangle for `setGeometry`, physical pixels per logical pixel) of a captured monitor. Qt keeps the physical
    position of the corner of each screen and only scales its size, so the corner tells which screen it is.
    """
    for screen in QGuiApplication.screens():
        geometry, ratio = screen.geometry(), screen.devicePixelRatio()
        if (geometry.left(), geometry.top()) == (monitor["left"], monitor["top"]) \
                and abs(geometry.width() * ratio - monitor["width"]) <= 2 * ratio:
            return geometry, ratio
    return QRect(monitor["left"], monitor["top"], monitor["width"], monitor["height"]), 1.0
