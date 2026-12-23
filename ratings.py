"""Ligadaten und Doppel-Ratings von rating.tablesoccer.rocks."""
import json
import math
import re
import threading
import time
import unicodedata

import requests

BASE_URL = "https://rating.tablesoccer.rocks/api/v1"
HEADERS = {"Accept": "application/json", "User-Agent": "Kickertool-Streaming-Overlay/1.0"}
PAGE_SIZE = 200
RETRY_SECONDS = 600
# Leistungsstreuung pro Spieler im TrueSkill-Modell (Standardwert 25 / 6).
BETA = 25 / 6
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def normalize_name(name):
    text = unicodedata.normalize("NFC", str(name)).lower().translate(UMLAUTS)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(sorted(re.findall(r"[a-z]+", text)))


def win_chance(team_a, team_b):
    """Gewinnwahrscheinlichkeit von Team A in Prozent; None, wenn ein Rating fehlt."""
    players = [*team_a, *team_b]
    if not team_a or not team_b or not all(players):
        return None
    variance = sum(p["sigma"] ** 2 + BETA ** 2 for p in players)
    difference = sum(p["mu"] for p in team_a) - sum(p["mu"] for p in team_b)
    return round(50 * (1 + math.erf(difference / math.sqrt(2 * variance))))


def conservative_rating(player):
    """Konservativer Erwartungswert (mu - 3 sigma), nach dem die Rangliste sortiert ist."""
    return round(player["mu"] - 3 * player["sigma"], 1) if player else None


class Ratings:
    """
    Laedt die komplette Rangliste einmal pro Turnier (rund drei Abfragen) im
    Hintergrund, damit die Anzeige nie auf die Rating-Seite warten muss.
    """

    def __init__(self, path):
        self.path = path
        self.tournament_id = None
        self.players = {}
        self.error = ""
        self._next_attempt = 0.0
        self._lock = threading.Lock()
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.tournament_id, self.players = saved["tournament_id"], saved["players"]
        except (OSError, ValueError, KeyError):
            pass

    def find(self, name):
        return self.players.get(normalize_name(name))

    def ensure_loaded(self, tournament_id):
        with self._lock:
            if self.tournament_id == tournament_id or time.monotonic() < self._next_attempt:
                return
            self._next_attempt = time.monotonic() + RETRY_SECONDS
        threading.Thread(target=self.load, args=(tournament_id,), daemon=True).start()

    def load(self, tournament_id):
        try:
            players = self._download()
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            self.error = str(exc)
            return
        self.players, self.tournament_id, self.error = players, tournament_id, ""
        self._next_attempt = 0.0
        self.path.write_text(
            json.dumps({"tournament_id": tournament_id, "players": players}, ensure_ascii=False), encoding="utf-8"
        )

    def _get(self, path, **params):
        response = requests.get(f"{BASE_URL}/{path}", params=params, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return response.json()

    def _download(self):
        season = self._get("site-meta")["stats"]["activePlayersSeason"]
        rows, total = [], 1
        while len(rows) < total:
            page = self._get("rankings/players", season=season, discipline="double",
                             active_only="false", limit=PAGE_SIZE, offset=len(rows))
            if not page["rows"]:
                break
            rows += page["rows"]
            total = page["total"]

        players, duplicates = {}, set()
        for row in rows:
            key = normalize_name(row["name"])
            if key in players:
                duplicates.add(key)
            players[key] = {
                "rating_rank": row["rank"], "mu": row["mu"], "sigma": row["sigma"],
                "league": row.get("leagueName"), "team": row.get("teamDisplayName") or row.get("teamName"),
            }
        # Gleiche Namen lassen sich nicht sicher zuordnen, also lieber nichts anzeigen.
        return {key: value for key, value in players.items() if key not in duplicates}
