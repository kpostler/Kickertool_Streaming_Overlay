"""Zaehlerbilder aus drei Aufbauten mit unterschiedlicher Tischposition.

Die Bilder enthalten oben den hinteren und darunter den vorderen Streifen des Kamerabilds.
"""
import sys
import unittest
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scoreboard

# Datei: (Tore links, Tore rechts, Saetze links, Saetze rechts)
EXPECTED = {
    "w1_0047": (0, 0, 0, 0), "w1_0152": (2, 2, 0, 0), "w1_0207": (3, 2, 0, 0),
    "w1_0322": (4, 4, 0, 0), "w1_0792": (4, 4, 1, 0), "w1_0897": (0, 0, 1, 1),
    "w1_1341": (3, 4, 1, 1), "w2_0044": (0, 0, 0, 0), "w2_0144": (2, 1, 0, 0),
    "w2_0204": (3, 1, 0, 0), "w2_0269": (4, 2, 0, 0), "w2_0384": (0, 2, 1, 0),
    "w2_0769": (2, 4, 1, 0), "w2_0784": (0, 0, 1, 1), "w2_1039": (3, 3, 1, 1),
    "w2_1239": (4, 5, 1, 1), "w3_0000": (0, 0, 1, 0),
}


# Spielfeldecken im Bild und in cm: damit laesst sich ein verdrehter Tisch nachstellen.
CORNERS = {"w1": [(690, 165), (1160, 165), (1235, 745), (585, 745)],
           "w2": [(735, 168), (1200, 170), (1272, 740), (618, 740)],
           "w3": [(690, 216), (1166, 218), (1212, 850), (564, 842)]}
FIELD = [(0, 0), (68, 0), (68, 115), (0, 115)]


def frame(name):
    """Setzt die beiden gespeicherten Streifen wieder an ihre Stelle im Kamerabild."""
    strips = cv2.imread(str(Path(__file__).parent / "zaehler" / f"{name}.jpg"))
    image = np.zeros((1080, 1920, 3), np.uint8)
    far = 150 if len(strips) == 450 else 120   # w3 steht naeher an der Kamera
    image[0:far, 380:1540] = strips[:far]
    image[780:780 + len(strips) - far, 380:1540] = strips[far:]
    return image


def moved(name, degrees, across, along):
    """Das Bild, wie es bei verdrehtem (Grad) und verschobenem (cm) Tisch aussaehe."""
    to_field = cv2.getPerspectiveTransform(np.float32(CORNERS[name[:2]]), np.float32(FIELD))
    turn = np.vstack([cv2.getRotationMatrix2D((34, 57.5), degrees, 1), [0, 0, 1]])
    turn[:2, 2] += across, along
    return cv2.warpPerspective(frame(name), np.linalg.inv(to_field) @ turn @ to_field, (1920, 1080))


def values(reading):
    return (*reading.goals, *reading.sets)


class ScoreboardImageTest(unittest.TestCase):
    def test_real_counters(self):
        for name, expected in EXPECTED.items():
            with self.subTest(name):
                self.assertEqual(values(scoreboard.read(frame(name))), expected)

    def test_turned_and_moved_table(self):
        """Fast alles lesbar und nichts falsch."""
        for pose in ((-6, 0, 0), (-3, 0, 0), (3, 0, 0), (6, 0, 0), (-4, 6, 3), (4, -6, -3), (0, 0, -4)):
            unreadable = 0
            for name, expected in EXPECTED.items():
                for value, wanted in zip(values(scoreboard.read(moved(name, *pose))), expected):
                    unreadable += value is None
                    self.assertIn(value, (wanted, None), f"{name} bei {pose}")
            self.assertLessEqual(unreadable, 4, str(pose))

    def test_picture_without_table(self):
        self.assertEqual(values(scoreboard.read(np.zeros((1080, 1920, 3), np.uint8))), (None,) * 4)


if __name__ == "__main__":
    unittest.main()
