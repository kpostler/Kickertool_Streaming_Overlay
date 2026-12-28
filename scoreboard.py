"""Liest die Zaehler am Leonhart-Tisch aus dem Kamerabild (1920x1080).

                 linkes (schwarzes) Team      rechtes (gruenes) Team
Tore             hinten links                 vorne rechts
Saetze           vorne links, linkes Paar     hinten rechts, rechtes Paar

An beiden Tischenden wird der gruene Block des linken Zaehlers gesucht, alles andere wird
relativ dazu gemessen. Die gruenen Bloecke des rechten Zaehlers zeigen, wie schraeg der Tisch
steht. Vor dem Ablesen wird der Streifen perspektivisch richtig in die Normallage gerechnet. So
darf der Tisch verschoben und verdreht stehen. Hoehe, Neigung und Zoom der Kamera muessen
ungefaehr gleich bleiben.
"""
from collections import namedtuple

import cv2
import numpy as np

NEAR = (380, 780, 1160, 300)   # x, y, Breite, Hoehe des vorderen Suchbereichs
FAR = (480, 0, 960, 150)       # hinterer Suchbereich
MAX_SLOPE = 0.16               # groesste Schraeglage, rund 9 Grad


def crop(frame, box):
    x, y, w, h = box
    return frame[y:y + h, x:x + w]


def green_mask(img):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, (43, 111, 121), (79, 255, 255))


def blobs(mask):
    """Zusammenhaengende Flaechen als (Mitte x, Mitte y, Breite, Hoehe, Flaeche)."""
    _, _, stats, centers = cv2.connectedComponentsWithStats(mask)
    return [(c[0], c[1], s[2], s[3], s[4]) for s, c in zip(stats[1:], centers[1:])]


def dots(img, green, low, high):
    """Helle Punkte auf den schwarzen Bloecken."""
    value = img.max(2).astype(np.float32)
    mask = ((value - np.median(value)) > 45).astype(np.uint8)
    mask[green > 0] = 0
    return [b for b in blobs(mask) if low <= b[4] <= high]


# Kamera: Bildpunkt (x, y) -> Lage auf der Tischebene ((x - 960) / (y + H), K / (y + H)).
# H und K sind aus den Spielfeldecken in zwei Streams bestimmt.
H, K = 1250, 2740
TO_TABLE = np.array([[1.0, 0, -960], [0, 0, K], [0, 1, H]])

# Normallage: Anker im Bild und Steigung der Linie zum rechten Zaehler
NEAR_POSE = (705, 867, 0.014)
FAR_POSE = (850, 51, 0.009)
SIZE = (600, 60)      # Ausschnitt nach dem Geraderichten
ANCHOR = (110, 24)    # Lage des Ankers darin


def on_table(x, y):
    return np.array([(x - 960) / (y + H), K / (y + H)])


def right_point(anchor, blocks, low, high):
    """Schwerpunkt der gruenen Bloecke des rechten Zaehlers, None wenn verdeckt."""
    right = [b for b in blocks if low < b[0] - anchor[0] < high
             and abs(b[1] - anchor[1]) < MAX_SLOPE * (b[0] - anchor[0])]
    best, best_area = None, 0
    for guide in right:
        # Nur Bloecke auf einer Linie mit dem Anker, sonst stoert der gruene Torrahmen.
        rise = (guide[1] - anchor[1]) / (guide[0] - anchor[0])
        row = [b for b in right if abs(b[1] - anchor[1] - rise * (b[0] - anchor[0])) < 5]
        area = sum(b[4] for b in row)
        if area > best_area:
            best, best_area = [sum(b[i] * b[4] for b in row) / area for i in (0, 1)], area
    return best


def level(img, box, pose, anchor, right):
    """Rechnet den Streifen so um, als staende der Tisch in Normallage."""
    x, y, slope = pose
    start, end = (on_table(p[0] + box[0], p[1] + box[1]) for p in (anchor, right))
    normal = on_table(x, y)
    turn = np.subtract(on_table(x + 370, y + 370 * slope), normal), end - start
    angle = np.arctan2(*turn[0][::-1]) - np.arctan2(*turn[1][::-1])
    c, s = np.cos(angle), np.sin(angle)
    move = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])
    move[:2, 2] = normal - move[:2, :2] @ start
    into = np.array([[1.0, 0, ANCHOR[0] - x], [0, 1, ANCHOR[1] - y], [0, 0, 1]])
    out_of = np.array([[1.0, 0, box[0]], [0, 1, box[1]], [0, 0, 1]])
    matrix = into @ np.linalg.inv(TO_TABLE) @ move @ TO_TABLE @ out_of
    return cv2.warpPerspective(img, matrix, SIZE, flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def read_near(near):
    """(Tore rechts, Saetze links); einzelne Werte sind None, wenn etwas verdeckt ist."""
    blocks = blobs(green_mask(near))
    anchors = [b for b in blocks if 14 <= b[2] <= 30 and 14 <= b[3] <= 26 and b[4] >= 180 and b[0] < 620]
    # Im Lampenlicht sind die rechten Bloecke teils sehr blass.
    pale = cv2.inRange(cv2.cvtColor(near, cv2.COLOR_BGR2HSV), (40, 40, 121), (85, 255, 255))
    row = [b for b in blobs(pale) if 10 <= b[3] <= 28 and b[4] >= 100]
    best = (None, None)
    for anchor in sorted(anchors)[:4]:
        right = right_point(anchor, row, 255, 490)
        if right is None:
            continue
        flat = level(near, NEAR, NEAR_POSE, anchor, right)
        found = near_goals(flat, *ANCHOR), near_sets(flat, *ANCHOR)
        if found.count(None) < best.count(None):
            best = found
    return best


def near_goals(near, ax, ay):
    """Sieben Bloecke mit einer Luecke: Tore sind die Bloecke rechts davon."""
    x0, y = int(ax + 260), int(ay + 2)
    dark = near[max(0, y - 3):y + 5, x0:x0 + 208].max(2).mean(0) < 75
    runs, start = [], None
    for i, d in enumerate([*dark, False]):
        if d and start is None:
            start = i
        elif not d and start is not None:
            runs.append((i - start, i))
            start = None
    width, end = max(runs, default=(0, 0))
    if not 24 <= width <= 52:
        return None
    # Bei 0 Toren reicht die Luecke bis zum Ende der Schiene, das je nach Licht auch dunkel ist.
    value = (197 - min(end, 199)) / 20.8
    goals = int(round(value))
    return goals if 0 <= goals <= 7 and abs(value - goals) < 0.38 else None


def near_sets(near, ax, ay):
    """Zwei tuerkise Punkte links vom gruenen Block; nach aussen geschoben heisst gewonnen."""
    hsv = cv2.cvtColor(near, cv2.COLOR_BGR2HSV)
    cyan = cv2.inRange(hsv, (76, 60, 90), (100, 255, 255))
    found = [ax - b[0] for b in blobs(cyan) if 15 <= b[4] <= 160 and abs(b[1] - ay) < 8 and 14 < ax - b[0] < 100]
    return int(sum(d > 52 for d in found)) if len(found) == 2 else None


def read_far(far):
    """(Tore links, Saetze rechts); einzelne Werte sind None, wenn etwas verdeckt ist."""
    blocks = [b for b in blobs(green_mask(far)) if 6 <= b[3] <= 15 and 7 <= b[2] <= 40 and b[4] >= 40]
    best = (None, None)
    for anchor in sorted(b for b in blocks if b[2] <= 18):
        right = right_point(anchor, blocks, 120, 310)
        if right is None:
            continue
        flat = level(far, FAR, FAR_POSE, anchor, right)
        ax, ay = ANCHOR
        green = green_mask(flat)
        points = [d[0] for d in dots(flat, green, 2, 60) if abs(d[1] - ay) < 5 and 8 < abs(d[0] - ax) < 62]
        if len(points) < 3:
            continue
        goals = far_goals(flat, ax, ay, points)
        # Ab dem fuenften Tor ist der gruene Block selbst nach links geschoben.
        shift = FAR_MOVE if (goals or 0) >= 5 else 0
        found = goals, far_sets(green, ax + shift, ay)
        if found.count(None) < best.count(None):
            best = found
    return best


FAR_MOVE = 25   # so weit wandert ein hinterer Block bei einem Tor (Pixel)
# Lage der Luecke links vom gruenen Block bei 0, 1 und 2 Toren
FAR_GAPS = ((-92, -61), (-78, -48), (-64, -34))


def far_goals(far, ax, ay, points):
    """Sieben schwarze Bloecke, der fuenfte ist gruen. Tore werden nach links geschoben.

    Nur die Bloecke 3, 4, 6 und 7 haben im Bild sichtbare Punkte. Sind sie alle noch in
    Ruhelage, entscheidet die Lage der schwach helleren Luecke zwischen 0, 1 und 2 Toren.
    """
    if len(points) != 4:
        return None
    row = sorted([*points, ax])
    gaps = [b - a for a, b in zip(row, row[1:])]
    if max(gaps) > 20:
        return gaps.index(max(gaps)) + 3
    x, y = int(round(ax)), int(round(ay))
    if x < 94 or y < 6:
        return None
    # Zeilenweise Mitte statt Mittelwert, damit einzelne helle Pixel nicht stoeren.
    profile = np.median(far[y - 5:y + 2, x - 92:x - 33].astype(np.float32).mean(2), axis=0)
    if profile.max() - profile.min() > 60:
        return None   # Hand oder Kleidung im Bild
    positions = np.arange(-92, -33)
    fits = []
    for left, right in FAR_GAPS:
        inside = (positions >= left + 3) & (positions <= right - 3)
        outside = (positions < left - 1) | (positions > right + 1)
        fits.append(profile[inside].mean() - profile[outside].mean())
    best = int(np.argmax(fits))
    return best if fits[best] > 1.5 and fits[best] - sorted(fits)[1] > 1 else None


def far_sets(green, ax, ay):
    """Zwei gruene Bloecke ganz rechts; nach aussen geschoben heisst gewonnen."""
    y = int(ay + 3)
    strip = green[max(0, y - 2):y + 4, int(ax) + 196:int(ax) + 275].max(0) > 0
    if strip.size < 79:
        return None
    # Ruhelage 210-238, Aussenlage 234-262, gemessen ab dem Anker.
    inner, outer = strip[16:28].mean() > 0.5, strip[47:68].sum() >= 6
    if inner:
        return 1 if outer else 0
    return 2 if outer else None


class Score:
    """Uebernimmt einen Wert erst, wenn er mehrmals hintereinander gelesen wurde."""

    def __init__(self, repeats=3):
        self.repeats, self.value, self._new, self._count = repeats, None, None, 0

    def update(self, reading):
        if reading is None or reading == self.value:
            self._count = 0
        elif reading == self._new:
            self._count += 1
            if self._count >= self.repeats:
                self.value, self._count = reading, 0
        else:
            self._new, self._count = reading, 1
        return self.value


class Match:
    """Tore und Saetze eines Spiels aus den vier Zaehlern, jeweils als [links, rechts].

    Nach einem Satz oder Spiel stellt oft nicht jeder sofort seinen Zaehler zurueck. Solche
    alten Staende gelten als 0, bis sich der Zaehler bewegt.

    Vor einem Spiel wird oft noch eingespielt. Stehen beim Aufruf noch Tore auf den Zaehlern, beginnt
    das Spiel (waiting) erst, wenn ein Torzaehler auf 0 zurueckgestellt wird.
    """

    def __init__(self):
        self.goal_counters, self.set_counters = (Score(), Score()), (Score(), Score())
        self.goals, self.sets = [None, None], [None, None]
        self.old_goals, self.old_sets = [None, None], [None, None]
        self.waiting = False

    def new_match(self):
        for i in (0, 1):
            self._ignore(i, self.goals, self.old_goals, self.goal_counters)
            self._ignore(i, self.sets, self.old_sets, self.set_counters)
        self.waiting = any(counter.value for counter in self.goal_counters)

    @staticmethod
    def _ignore(i, shown, old, counters):
        if shown[i]:
            old[i], shown[i] = counters[i].value, 0

    @staticmethod
    def _apply(readings, shown, old, counters):
        for i, reading in enumerate(readings):
            value = counters[i].update(reading)
            if old[i] is not None and value == old[i]:
                value = 0
            else:
                old[i] = None
            shown[i] = value

    def update(self, goals, sets):
        before = list(self.goals)
        counted = [counter.value for counter in self.goal_counters]
        self._apply(goals, self.goals, self.old_goals, self.goal_counters)
        self._apply(sets, self.sets, self.old_sets, self.set_counters)
        if self.waiting:
            for i in (0, 1):
                self._ignore(i, self.goals, self.old_goals, self.goal_counters)
                if counted[i] and self.goal_counters[i].value == 0:
                    self.waiting = False
            return
        for i in (0, 1):
            # Zurueck auf 0 heisst Satzende. Ein einzelnes Tor zurueck ist nur eine Korrektur.
            if self.goals[i] == 0 and (before[i] or 0) >= (1 if max(v or 0 for v in before) >= 4 else 2):
                self._ignore(1 - i, self.goals, self.old_goals, self.goal_counters)


Reading = namedtuple("Reading", "goals sets")


def preview(frame, reading):
    """Verkleinertes JPEG mit den Suchbereichen: gruen, wenn dort der Torzaehler gelesen wurde, sonst rot."""
    small = cv2.resize(frame, (960, 540), interpolation=cv2.INTER_AREA)
    for (x, y, width, height), goals in ((FAR, reading.goals[0]), (NEAR, reading.goals[1])):
        color = (60, 60, 230) if goals is None else (70, 200, 70)
        cv2.rectangle(small, (x // 2, max(2, y // 2)), ((x + width) // 2, min(537, (y + height) // 2)), color, 3)
    return cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()


def read(frame):
    """Tore und Saetze als (links, rechts) aus einem Bild mit 1920x1080."""
    right_goals, left_sets = read_near(crop(frame, NEAR))
    left_goals, right_sets = read_far(crop(frame, FAR))
    return Reading((left_goals, right_goals), (left_sets, right_sets))
