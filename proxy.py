
from flask import Flask, jsonify, request, Response, send_file
from flask_cors import CORS
import os
import requests
import time
import json
import re
from datetime import datetime
from pathlib import Path
from threading import Lock
from urllib.parse import unquote, urlsplit

from live_score import LiveScore
from obs import ObsError
from ratings import Ratings, conservative_rating, win_chance

PORT = 5000
STREAM_TABLE_NUMBER = 1
API_TEMPLATE = "https://api.tournament.io/v1/table_soccer/result/tournaments/{tournament_id}"
ORGANIZER_PAGE = os.getenv("KICKERTOOL_PAGE", "augsburger_kickerkiste")
ORGANIZER_URL = f"https://api.tournament.io/v1/table_soccer/result/page/{ORGANIZER_PAGE}"
TOURNAMENT_LIST_SECONDS = 300
TOURNAMENT_LIST_LENGTH = 6
REQUEST_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Kickertool-Streaming-Overlay/1.0",
}

try:
    API_REQUEST_TIMEOUT_SECONDS = max(1.0, float(os.getenv("TOURNAMENT_API_TIMEOUT", "15")))
except ValueError:
    API_REQUEST_TIMEOUT_SECONDS = 15.0

try:
    API_POLL_INTERVAL_SECONDS = max(5, int(os.getenv("TOURNAMENT_API_POLL_INTERVAL", "15")))
except ValueError:
    API_POLL_INTERVAL_SECONDS = 15

# Beendete Turniere aendern sich kaum noch und werden nur selten abgefragt.
FINISHED_POLL_INTERVAL_SECONDS = 300
# Obergrenze fuer die Wartezeit nach Fehlern (verdoppelt sich pro Fehlversuch).
MAX_BACKOFF_SECONDS = 300

SAVE_DIR = Path("overlay_state")
SAVE_DIR.mkdir(exist_ok=True)
CONFIG_PATH = SAVE_DIR / "config.json"

app = Flask(__name__)
CORS(app)

overlay_state = {"swapped": False, "player_info": True}
ratings = Ratings(SAVE_DIR / "ratings.json")
live_score = LiveScore(SAVE_DIR / "spielstand.json")
tournament_list = {"items": [], "next_attempt": 0.0, "error": ""}
tournament_list_lock = Lock()
# Letzter Abruf durch das Overlay, getrennt nach OBS und normalem Browser.
overlay_seen = {"obs": None, "browser": None}
stream_state = {
    "stream_offset_seconds": 0.0,
    "timer_running": False,
    "timer_started_at_unix": None,
}

table1_history = []
history_index_by_match_id = {}
current_tournament_id = None
# table_match_id: Match, das beim Setzen des Overrides auf dem Streamtisch lief.
stream_override = {"match_id": None, "table_match_id": None}
payload_cache_lock = Lock()
# Sorgt dafuer, dass immer nur ein API-Abruf gleichzeitig laeuft.
payload_fetch_lock = Lock()
payload_cache = {
    "tournament_id": None,
    "payload": None,
    "etag": None,
    "next_attempt_monotonic": None,
    "failures": 0,
    "last_success_monotonic": None,
    "last_error": "",
    "served_stale": False,
}


def now_ts():
    return time.time()


def current_elapsed_seconds():
    offset = float(stream_state.get("stream_offset_seconds", 0.0) or 0.0)
    if stream_state.get("timer_running") and stream_state.get("timer_started_at_unix"):
        return int(offset + (now_ts() - float(stream_state["timer_started_at_unix"])))
    return int(offset)


def timer_used():
    return bool(stream_state.get("timer_running") or stream_state.get("stream_offset_seconds"))


def match_timestamp_seconds(start_time):
    """
    Streamzeit des Spielbeginns. Der Proxy sieht ein neues Match erst beim naechsten
    API-Abruf; diese Verzoegerung wird anhand der Startzeit aus Kickertool abgezogen.
    Bei groesserem Abstand (z. B. spaeter manuell gewaehlt) zaehlt der jetzige Moment.
    """
    elapsed = current_elapsed_seconds()
    if not stream_state.get("timer_running"):
        return elapsed
    try:
        delay = now_ts() - datetime.fromisoformat(str(start_time).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return elapsed
    if not 0 <= delay <= API_POLL_INTERVAL_SECONDS + 15:
        return elapsed
    return max(int(stream_state.get("stream_offset_seconds") or 0), int(elapsed - delay))


def build_api_url(tournament_id: str) -> str:
    return API_TEMPLATE.format(tournament_id=tournament_id)


def extract_tournament_id(value: str):
    if not value:
        return None
    value = unquote(value.strip())
    match = re.search(r"(tio:[A-Za-z0-9]+)", value)
    return match.group(1) if match else None


def clear_payload_cache():
    with payload_cache_lock:
        payload_cache.update({
            "tournament_id": None,
            "payload": None,
            "etag": None,
            "next_attempt_monotonic": None,
            "failures": 0,
            "last_success_monotonic": None,
            "last_error": "",
            "served_stale": False,
        })


def cached_payload_matches_current_tournament():
    return (
        payload_cache.get("payload") is not None
        and payload_cache.get("tournament_id") == current_tournament_id
    )


def payload_cache_age_seconds():
    last_success_monotonic = payload_cache.get("last_success_monotonic")
    if last_success_monotonic is None:
        return None
    return max(0.0, time.monotonic() - float(last_success_monotonic))


def poll_interval_seconds(payload):
    tournament = (payload.get("tournaments") or [{}])[0]
    if str(tournament.get("state", "")).lower() == "finished":
        return max(API_POLL_INTERVAL_SECONDS, FINISHED_POLL_INTERVAL_SECONDS)
    return API_POLL_INTERVAL_SECONDS


def error_backoff_seconds(failures, response):
    """Wartezeit nach einem Fehler: Retry-After der API beachten, sonst verdoppeln."""
    status = response.status_code if response is not None else None
    if status in {401, 403, 404}:
        return MAX_BACKOFF_SECONDS
    delay = min(MAX_BACKOFF_SECONDS, API_POLL_INTERVAL_SECONDS * 2 ** min(failures - 1, 10))
    try:
        retry_after = float(response.headers.get("Retry-After", 0)) if response is not None else 0
    except ValueError:
        retry_after = 0
    return max(delay, retry_after)


def format_elapsed(seconds_total):
    seconds_total = max(0, int(seconds_total))
    h = seconds_total // 3600
    m = (seconds_total % 3600) // 60
    s = seconds_total % 60
    return f"{h}:{m:02d}:{s:02d}"


def build_map(items):
    return {item["_id"]: item for item in (items or []) if "_id" in item}


def get_match_id(match):
    if not isinstance(match, dict):
        return None
    return match.get("_id") or match.get("id")


def player_label(entry):
    if not entry:
        return "—"
    etype = entry.get("type")
    if etype == "player":
        return " ".join(
            p for p in [str(entry.get("firstName", "")).strip(), str(entry.get("lastName", "")).strip()] if p
        ) or entry.get("_id", "—")
    if etype == "player_name":
        return entry.get("name", entry.get("_id", "—"))
    return entry.get("name", entry.get("_id", "—"))


def team_label(side, entry_map):
    if side is None:
        return "—"
    if isinstance(side, str):
        entry = entry_map.get(side)
        if not entry:
            return side
        if entry.get("type") == "team" and isinstance(entry.get("players"), list):
            return " / ".join(player_label(entry_map.get(pid)) for pid in entry["players"])
        return player_label(entry)
    if isinstance(side, list):
        return " / ".join(player_label(entry_map.get(pid)) for pid in side)
    return "—"


def round_label(round_obj):
    if not round_obj:
        return "Aktuelle Runde"
    name = round_obj.get("name")
    params = round_obj.get("nameParams") or {}
    if name == "FINALS":
        d = params.get("denominator")
        return "Finale" if d == 1 else f"1/{d} Finale"
    if name == "THIRD_PLACE":
        return "Spiel um Platz 3"
    idx = round_obj.get("index")
    if idx is not None and not name:
        return f"Vorrunde {int(idx) + 1}"
    return name or "Aktuelle Runde"


def stage_group_name(stage_obj):
    if not stage_obj:
        return "Sonstiges"
    stage_name = str(stage_obj.get("name", "")).strip().lower()
    tournament_mode = str(stage_obj.get("tournamentMode", "")).lower()

    if "elimination" in tournament_mode or stage_name.startswith("ko"):
        return "KO Runde"
    if "preliminary" in stage_name or "vorrunde" in stage_name or tournament_mode in {"monster_dyp", "swiss"}:
        return "Vorrunde"
    return "Sonstiges"


def get_effective_state(match):
    raw_state = str(match.get("state", "")).lower()
    has_result = bool(isinstance(match.get("result"), list) and len(match.get("result")) > 0)
    has_points = bool(isinstance(match.get("points"), list) and len(match.get("points")) > 0)
    has_winner = isinstance(match.get("winner"), int) or isinstance(match.get("winnerIndex"), int)
    has_end_time = bool(match.get("endTime"))

    if raw_state in {"running", "live", "active", "started"}:
        return "live"
    if raw_state in {"open", "planned", "paused", "pending", "announced", "called"}:
        return "upcoming"
    if raw_state == "played":
        if not has_result and not has_points and not has_winner:
            return "live"
        if not has_end_time and not has_winner and not has_points:
            return "live"
        return "result"
    if raw_state == "bye":
        return "bye"
    return "unknown"


def get_court(data, court_number):
    for court in data.get("courts", []):
        try:
            if int(court.get("number", -1)) == int(court_number):
                return court
        except Exception:
            pass
    return None


def normalize_match(match, payload, table_number=None, source_reason=None):
    entry_map = build_map(payload.get("entries"))
    round_map = build_map(payload.get("rounds"))
    stage_map = build_map(payload.get("stages"))

    round_obj = round_map.get(match.get("roundId"))
    stage_obj = stage_map.get(match.get("stageId"))
    entries = match.get("entries", [])

    team_a = team_label(entries[0] if len(entries) > 0 else None, entry_map)
    team_b = team_label(entries[1] if len(entries) > 1 else None, entry_map)

    winner = match.get("winner")
    if not isinstance(winner, int):
        winner = match.get("winnerIndex")

    draw = False
    if get_effective_state(match) == "result" and winner not in (0, 1):
        draw = True

    return {
        "found": True,
        "table_number": table_number,
        "tournament_name": (payload.get("tournaments") or [{}])[0].get("name", "Turnier"),
        "tournament_id": current_tournament_id,
        "match_id": get_match_id(match),
        "display_state": get_effective_state(match),
        "round_label": round_label(round_obj),
        "section_label": stage_group_name(stage_obj),
        "team_a": team_a,
        "team_b": team_b,
        "winner": winner if winner in (0, 1) else None,
        "draw": draw,
        "source_reason": source_reason,
        "raw_state": match.get("state"),
        "group_id": match.get("groupId"),
        "stage_id": match.get("stageId"),
        "round_id": match.get("roundId"),
        "round_order": match.get("roundOrder"),
        "order": match.get("order"),
        "start_time": match.get("startTime"),
        "end_time": match.get("endTime"),
    }


def sort_live_candidates(matches):
    priority = {"live": 1, "upcoming": 2, "result": 4, "bye": 6, "unknown": 9}

    def key(m):
        eff = get_effective_state(m)
        return (
            priority.get(eff, 9),
            int(m.get("roundOrder", 9999) if m.get("roundOrder") is not None else 9999),
            int(m.get("order", 9999) if m.get("order") is not None else 9999),
            str(m.get("startTime") or ""),
        )

    return sorted(matches, key=key)


def active_assignment(payload, table_number):
    """
    Aktuelle Belegung eines Tisches.

    Kickertool traegt den Tisch erst nach Spielende in match["courts"] ein. Bei
    laufenden Spielen steht er nur in der Liste "activeMatches".
    """
    court = get_court(payload, table_number)
    if not court:
        return None
    for assignment in payload.get("activeMatches") or []:
        if assignment.get("courtId") == court.get("_id") and assignment.get("matchId"):
            return assignment
    return None


def called_match_id(payload, table_number):
    """ID des Matches, das auf dem Tisch wirklich aufgerufen ist."""
    assignment = active_assignment(payload, table_number)
    return assignment["matchId"] if assignment and assignment.get("announced") else None


def latest_table_result(payload, table_number):
    court = get_court(payload, table_number)
    if not court:
        return None
    results = [
        m for m in payload.get("matches", [])
        if get_effective_state(m) == "result" and court.get("_id") in (m.get("courts") or [])
    ]
    # endTime ist ein ISO-Zeitstempel in UTC und damit direkt sortierbar.
    return max(results, key=lambda m: str(m.get("endTime") or ""), default=None)


def select_display_match(payload, table_number=1):
    matches_by_id = {get_match_id(m): m for m in payload.get("matches", [])}

    # 1) Manuelle Auswahl
    if int(table_number) == STREAM_TABLE_NUMBER:
        override_match = matches_by_id.get(stream_override.get("match_id"))
        if override_match is not None:
            return normalize_match(override_match, payload, table_number, "manual_override")

    # 2) Match, das dem Tisch gerade zugewiesen ist
    assignment = active_assignment(payload, table_number)
    if assignment and assignment["matchId"] in matches_by_id:
        reason = "table_called" if assignment.get("announced") else "table_assigned"
        return normalize_match(matches_by_id[assignment["matchId"]], payload, table_number, reason)

    # 3) Tisch ist frei: letztes Ergebnis dieses Tisches halten
    result = latest_table_result(payload, table_number)
    if result is not None:
        return normalize_match(result, payload, table_number, "table_result")

    return {
        "found": False,
        "table_number": table_number,
        "tournament_name": (payload.get("tournaments") or [{}])[0].get("name", "Turnier"),
        "tournament_id": current_tournament_id,
        "display_state": "none",
        "source_reason": "no_match",
    }


def expire_stream_override(payload):
    """Manuelle Auswahl beenden, sobald auf dem Streamtisch ein neues Match aufgerufen wird."""
    if not stream_override.get("match_id"):
        return
    called = called_match_id(payload, STREAM_TABLE_NUMBER)
    if called and called != stream_override.get("table_match_id"):
        stream_override.update({"match_id": None, "table_match_id": None})
        save_state(current_tournament_id)


def serialize_state():
    return {
        "overlay_state": overlay_state,
        "stream_state": stream_state,
        "table1_history": table1_history,
        "stream_override": stream_override,
    }


def rebuild_history_index():
    global history_index_by_match_id
    history_index_by_match_id = {}
    for idx, item in enumerate(table1_history):
        mid = item.get("match_id")
        if mid:
            history_index_by_match_id[mid] = idx


def tournament_save_path(tournament_id):
    safe = tournament_id.replace(":", "_").replace("/", "_")
    return SAVE_DIR / f"{safe}.json"


def save_state(tournament_id):
    if not tournament_id:
        return
    tournament_save_path(tournament_id).write_text(
        json.dumps(serialize_state(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def reset_runtime_state():
    global table1_history
    overlay_state.update({"swapped": False, "player_info": True})
    stream_override.update({"match_id": None, "table_match_id": None})
    stream_state["stream_offset_seconds"] = 0.0
    stream_state["timer_running"] = False
    stream_state["timer_started_at_unix"] = None
    table1_history = []
    rebuild_history_index()


def load_state(tournament_id):
    global table1_history
    reset_runtime_state()
    if not tournament_id:
        return

    path = tournament_save_path(tournament_id)
    if not path.exists():
        return

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        overlay_state["swapped"] = bool(data.get("overlay_state", {}).get("swapped", False))

        overlay_state["player_info"] = bool(data.get("overlay_state", {}).get("player_info", True))

        saved_stream = data.get("stream_state", {})
        stream_state["stream_offset_seconds"] = float(saved_stream.get("stream_offset_seconds", 0.0) or 0.0)
        stream_state["timer_running"] = bool(saved_stream.get("timer_running", False))
        stream_state["timer_started_at_unix"] = saved_stream.get("timer_started_at_unix", None)

        table1_history = list(data.get("table1_history", []) or [])
        saved_override = data.get("stream_override", {}) or {}
        stream_override["match_id"] = saved_override.get("match_id")
        stream_override["table_match_id"] = saved_override.get("table_match_id")
        rebuild_history_index()
    except Exception:
        reset_runtime_state()


def load_global_config():
    global current_tournament_id
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            tid = data.get("current_tournament_id")
            if tid:
                current_tournament_id = tid
                return
        except Exception:
            pass
    current_tournament_id = None


def save_global_config():
    CONFIG_PATH.write_text(
        json.dumps({"current_tournament_id": current_tournament_id}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def switch_tournament(tournament_id):
    global current_tournament_id
    current_tournament_id = tournament_id
    clear_payload_cache()
    save_global_config()
    load_state(tournament_id)


def get_current_api_url():
    return build_api_url(current_tournament_id) if current_tournament_id else ""


def get_payload_cache_status():
    with payload_cache_lock:
        age_seconds = payload_cache_age_seconds()
        return {
            "has_data": cached_payload_matches_current_tournament(),
            "age_seconds": None if age_seconds is None else int(age_seconds),
            "served_stale": bool(payload_cache.get("served_stale")),
            "last_error": payload_cache.get("last_error", ""),
        }


def side_player_ids(side, entry_map):
    if isinstance(side, list):
        return [pid for pid in side if pid]
    entry = entry_map.get(side) or {}
    if entry.get("type") == "team":
        return entry.get("players") or []
    return [side] if side else []


def tournament_stats(payload):
    """Vorrundenplatz und Bilanz (alle Runden) je Spieler."""
    entry_map = build_map(payload.get("entries"))
    preliminary_stages = {
        s["_id"] for s in payload.get("stages") or [] if stage_group_name(s) == "Vorrunde"
    }
    stats = {}

    def player(pid):
        return stats.setdefault(pid, {"rank": None, "won": 0, "lost": 0, "draw": 0})

    for standing in payload.get("standings") or []:
        if standing.get("stageId") in preliminary_stages and standing.get("matches"):
            for pid in side_player_ids(standing.get("entryId"), entry_map):
                player(pid)["rank"] = standing.get("rank")

    for match in payload.get("matches") or []:
        sides = match.get("entries") or []
        if get_effective_state(match) != "result" or len(sides) < 2:
            continue
        winner, _ = winner_draw_info(match)
        for index, side in enumerate(sides[:2]):
            key = "draw" if winner is None else "won" if winner == index else "lost"
            for pid in side_player_ids(side, entry_map):
                player(pid)[key] += 1
    return stats


def add_player_info(display, payload):
    match = next((m for m in payload.get("matches", []) if get_match_id(m) == display.get("match_id")), None)
    if match is None:
        return display
    entry_map = build_map(payload.get("entries"))
    stats = tournament_stats(payload)
    teams = []
    for side in (match.get("entries") or [])[:2]:
        team = []
        for pid in side_player_ids(side, entry_map):
            entry = entry_map.get(pid) or {}
            # Nur Spieler mit Verbandsnummer; frei eingetippte Namen koennten jemand anderes sein.
            rating = ratings.find(player_label(entry)) if entry.get("type") == "player" else None
            team.append((player_label(entry), stats.get(pid) or {}, rating))
        teams.append(team)

    display["players"] = [[
        {
            "name": name, "rank": stat.get("rank"),
            "won": stat.get("won", 0), "lost": stat.get("lost", 0), "draw": stat.get("draw", 0),
            "rating": conservative_rating(rating),
            **{k: (rating or {}).get(k) for k in ("rating_rank", "league", "team")},
        } for name, stat, rating in team
    ] for team in teams]
    display["win_chance_a"] = win_chance(*[[r for _, _, r in team] for team in teams]) if len(teams) == 2 else None
    return display


class PayloadUnavailable(RuntimeError):
    pass


def cached_payload_if_waiting():
    """(Payload, fertig): fertig=True, solange noch kein neuer API-Abruf faellig ist."""
    with payload_cache_lock:
        same_tournament = payload_cache["tournament_id"] == current_tournament_id
        cached = payload_cache["payload"] if same_tournament else None
        next_attempt = payload_cache["next_attempt_monotonic"] if same_tournament else None
        if next_attempt is None or time.monotonic() >= next_attempt:
            return cached, False
        if cached is None:
            raise PayloadUnavailable(payload_cache["last_error"])
        return cached, True


def fetch_payload():
    """
    Turnierdaten liefern und die API dabei so wenig wie moeglich belasten.

    Alle Browser-Seiten teilen sich einen Cache. Die API wird hoechstens einmal pro
    Intervall gefragt, per ETag nur bei Aenderungen neu uebertragen und nach Fehlern
    zunehmend seltener. Ohne geoeffnete Seite gibt es keine Abrufe.
    """
    if not current_tournament_id:
        raise PayloadUnavailable("Kein Turnier ausgewaehlt")

    cached, done = cached_payload_if_waiting()
    if done:
        return cached

    # Laeuft schon ein Abruf, reicht der bisherige Stand. Gewartet wird nur ohne Daten.
    if not payload_fetch_lock.acquire(blocking=cached is None):
        return cached
    try:
        cached, done = cached_payload_if_waiting()
        if done:
            return cached
        return request_payload(current_tournament_id, cached)
    finally:
        payload_fetch_lock.release()


def request_payload(tournament_id, cached):
    headers = dict(REQUEST_HEADERS)
    if cached is not None and payload_cache["etag"]:
        headers["If-None-Match"] = payload_cache["etag"]

    response = None
    try:
        response = requests.get(
            build_api_url(tournament_id), headers=headers, timeout=API_REQUEST_TIMEOUT_SECONDS
        )
        response.raise_for_status()
        payload = cached if response.status_code == 304 else response.json()
        etag = response.headers.get("ETag") or (payload_cache["etag"] if payload is cached else None)
    except (requests.RequestException, ValueError) as exc:
        with payload_cache_lock:
            if tournament_id == current_tournament_id:
                failures = payload_cache["failures"] + 1
                payload_cache.update({
                    "tournament_id": tournament_id,
                    "failures": failures,
                    "next_attempt_monotonic": time.monotonic() + error_backoff_seconds(failures, response),
                    "last_error": str(exc),
                    "served_stale": cached is not None,
                })
        if cached is not None:
            return cached
        raise PayloadUnavailable(str(exc)) from exc

    with payload_cache_lock:
        # Wurde waehrend des Abrufs das Turnier gewechselt, gehoert die Antwort zum alten.
        if tournament_id != current_tournament_id:
            raise PayloadUnavailable("Turnier wurde gewechselt")
        now = time.monotonic()
        payload_cache.update({
            "tournament_id": tournament_id,
            "payload": payload,
            "etag": etag,
            "next_attempt_monotonic": now + poll_interval_seconds(payload),
            "failures": 0,
            "last_success_monotonic": now,
            "last_error": "",
            "served_stale": False,
        })
    expire_stream_override(payload)
    return payload


@app.errorhandler(PayloadUnavailable)
def handle_payload_unavailable(exc):
    return jsonify({"ok": False, "error": str(exc)}), 503


def register_stream_history(display_match):
    if display_match.get("table_number") != 1:
        return
    if display_match.get("display_state") != "live":
        return

    match_id = display_match.get("match_id")
    if not match_id:
        return

    # Important: keep the original timestamp stable once the match was first seen.
    if match_id in history_index_by_match_id:
        return

    item = {
        "match_id": match_id,
        "section_label": display_match.get("section_label", "Sonstiges"),
        "round_label": display_match.get("round_label", "Aktuelle Runde"),
        "team_a": display_match.get("team_a", "—"),
        "team_b": display_match.get("team_b", "—"),
        "winner": None,
        "draw": False,
        "timestamp_seconds": match_timestamp_seconds(display_match.get("start_time")),
        "before_timer": not timer_used(),
    }

    table1_history.append(item)
    history_index_by_match_id[match_id] = len(table1_history) - 1

    if current_tournament_id:
        save_state(current_tournament_id)


def build_history_text():
    groups = {"Vorrunde": [], "KO Runde": [], "Sonstiges": []}

    # Spiele von vor dem Timerstart sind nicht im Video. Nur das letzte davon kann beim
    # Start noch gelaufen sein und bleibt als 0:00:00 stehen.
    items = table1_history
    if timer_used():
        before = [item for item in items if item.get("before_timer")]
        items = before[-1:] + [item for item in items if not item.get("before_timer")]

    for item in items:
        section = item.get("section_label", "Sonstiges")
        if section not in groups:
            groups[section] = []

        groups[section].append(
            f'{format_elapsed(item["timestamp_seconds"])} {item["round_label"]} ( {item["team_a"]} vs. {item["team_b"]} )'
        )

    parts = []
    for section in ["Vorrunde", "KO Runde", "Sonstiges"]:
        lines = groups.get(section, [])
        if not lines:
            continue
        parts.append(f"{section}:")
        parts.append("")
        parts.extend(lines)
        parts.append("")

    return "\n".join(parts).strip()


LOCAL_HOSTS = {"127.0.0.1", "localhost"}
CHANGING_PATHS = ("/toggle_swap", "/set_swap/", "/timer/", "/history/reset")


@app.before_request
def reject_foreign_changes():
    """
    Fremde Webseiten im selben Browser duerfen nichts veraendern. Direkte Aufrufe
    (Adresszeile, Stream Deck, curl) senden keinen cross-site-Header und gehen weiter.
    """
    changing = request.method == "POST" or request.path.startswith(CHANGING_PATHS)
    if not changing or request.headers.get("Sec-Fetch-Site") != "cross-site":
        return None
    if urlsplit(request.headers.get("Origin", "")).hostname in LOCAL_HOSTS:
        return None
    return jsonify({"ok": False, "error": "Zugriff von fremder Webseite abgelehnt"}), 403


@app.route("/config", methods=["GET"])
def get_config():
    cache_status = get_payload_cache_status()
    return jsonify({
        "tournament_id": current_tournament_id,
        "api_url": get_current_api_url(),
        "api_poll_interval_seconds": API_POLL_INTERVAL_SECONDS,
        "api_request_timeout_seconds": API_REQUEST_TIMEOUT_SECONDS,
        "payload_cache": cache_status,
        "stream_override_match_id": stream_override.get("match_id"),
    })


@app.route("/config/tournament", methods=["POST"])
def set_tournament():
    payload = request.get_json(silent=True) or {}
    value = str(payload.get("value", "")).strip()

    tournament_id = extract_tournament_id(value)
    if not tournament_id:
        return jsonify({"ok": False, "error": "Keine gültige Tournament-ID gefunden"}), 400

    switch_tournament(tournament_id)

    return jsonify({
        "ok": True,
        "tournament_id": current_tournament_id,
        "api_url": get_current_api_url(),
    })


@app.route("/data")
def data():
    payload = fetch_payload()
    return jsonify(payload)


@app.route("/display_match/<int:table_number>")
def display_match(table_number):
    payload = fetch_payload()
    match = select_display_match(payload, table_number=table_number)

    if table_number == 1:
        live = bool(match.get("found")) and match.get("display_state") == "live"
        live_score.set_match(match.get("match_id"), live)
        overlay_seen["obs" if "OBS/" in request.headers.get("User-Agent", "") else "browser"] = time.monotonic()

    if table_number == 1 and match.get("found"):
        register_stream_history(match)
        if payload.get("matches"):
            ratings.ensure_loaded(current_tournament_id)
        match = add_player_info(match, payload)

    return jsonify(match)


@app.route("/state")
def state():
    return jsonify({
        **overlay_state,
        "elapsed_seconds": current_elapsed_seconds(),
        "elapsed_formatted": format_elapsed(current_elapsed_seconds()),
        "timer_running": stream_state.get("timer_running", False),
        "tournament_id": current_tournament_id,
    })


@app.route("/toggle_swap", methods=["GET", "POST"])
def toggle_swap():
    overlay_state["swapped"] = not overlay_state["swapped"]
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify(overlay_state)


@app.route("/set_swap/<value>", methods=["GET", "POST"])
def set_swap(value):
    overlay_state["swapped"] = value.lower() in ["1", "true", "yes", "on"]
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify(overlay_state)


@app.route("/player_info/<value>", methods=["POST"])
def set_player_info(value):
    overlay_state["player_info"] = value.lower() in ["1", "true", "yes", "on"]
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify(overlay_state)


@app.route("/timer/start", methods=["GET", "POST"])
def timer_start():
    if not stream_state["timer_running"]:
        stream_state["timer_running"] = True
        stream_state["timer_started_at_unix"] = now_ts()
        if current_tournament_id:
            save_state(current_tournament_id)
    return jsonify({"ok": True, "elapsed_seconds": current_elapsed_seconds()})


@app.route("/timer/stop", methods=["GET", "POST"])
def timer_stop():
    if stream_state["timer_running"] and stream_state["timer_started_at_unix"]:
        stream_state["stream_offset_seconds"] = current_elapsed_seconds()
        stream_state["timer_running"] = False
        stream_state["timer_started_at_unix"] = None
        if current_tournament_id:
            save_state(current_tournament_id)
    return jsonify({"ok": True, "elapsed_seconds": current_elapsed_seconds()})


@app.route("/timer/reset", methods=["GET", "POST"])
def timer_reset():
    stream_state["stream_offset_seconds"] = 0.0
    stream_state["timer_running"] = False
    stream_state["timer_started_at_unix"] = None
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify({"ok": True, "elapsed_seconds": 0})



def winner_draw_info(match):
    winner = match.get("winner")
    if not isinstance(winner, int):
        winner = match.get("winnerIndex")
    draw = False
    if get_effective_state(match) == "result" and winner not in (0, 1):
        draw = True
    return winner if winner in (0, 1) else None, draw


def build_bracket_match(match, payload, highlight_match_id=None):
    entry_map = build_map(payload.get("entries"))
    round_map = build_map(payload.get("rounds"))
    entries = match.get("entries") or []

    team_a = team_label(entries[0] if len(entries) > 0 else None, entry_map)
    team_b = team_label(entries[1] if len(entries) > 1 else None, entry_map)
    winner, draw = winner_draw_info(match)
    round_obj = round_map.get(match.get("roundId"))

    return {
        "match_id": get_match_id(match),
        "team_a": team_a,
        "team_b": team_b,
        "display_state": get_effective_state(match),
        "winner": winner,
        "draw": draw,
        "round_label": round_label(round_obj),
        "round_order": match.get("roundOrder"),
        "order": match.get("order"),
        "highlight": get_match_id(match) == highlight_match_id,
    }


def build_bracket_mini_payload(payload):
    display = select_display_match(payload, table_number=1)

    result = {
        "visible": False,
        "tournament_name": (payload.get("tournaments") or [{}])[0].get("name", "Turnier"),
        "field_label": "",
        "title": "KO Runde",
        "reason": "",
        "sections": [],
        "highlight_match_id": None,
    }

    if not display.get("found"):
        result["reason"] = "no_display_match"
        return result

    if display.get("section_label") != "KO Runde":
        result["reason"] = "not_ko_round"
        return result

    if display.get("display_state") == "live":
        result["reason"] = "hidden_during_live"
        return result

    current_group_id = display.get("group_id")
    current_round_order = display.get("round_order")
    current_match_id = display.get("match_id")

    if current_group_id is None or current_round_order is None:
        result["reason"] = "missing_group_or_round"
        return result

    groups_map = build_map(payload.get("groups"))
    field_group = groups_map.get(current_group_id) or {}
    field_label = field_group.get("name", "KO Feld")

    group_matches = [m for m in payload.get("matches", []) if m.get("groupId") == current_group_id]
    if not group_matches:
        result["reason"] = "no_group_matches"
        return result

    group_round_orders = sorted({
        int(m.get("roundOrder")) for m in group_matches if m.get("roundOrder") is not None
    })
    max_round_order = max(group_round_orders) if group_round_orders else int(current_round_order)

    if int(current_round_order) == max_round_order and max_round_order > 0:
        round_orders_to_show = [max_round_order - 1, max_round_order]
    else:
        round_orders_to_show = [int(current_round_order)]

    round_orders_to_show = [ro for ro in round_orders_to_show if ro in group_round_orders]
    round_map = build_map(payload.get("rounds"))
    sections = []

    for ro in round_orders_to_show:
        round_matches = sorted(
            [m for m in group_matches if m.get("roundOrder") is not None and int(m["roundOrder"]) == ro],
            key=lambda m: int(m.get("order", 9999) if m.get("order") is not None else 9999),
        )
        if not round_matches:
            continue

        round_label_text = round_label(round_map.get(round_matches[0].get("roundId")))
        sections.append({
            "round_label": round_label_text,
            "matches": [build_bracket_match(m, payload, highlight_match_id=current_match_id) for m in round_matches],
        })

    result["visible"] = len(sections) > 0
    result["field_label"] = field_label
    result["title"] = "KO Runde"
    result["reason"] = "ok" if result["visible"] else "no_sections"
    result["sections"] = sections
    result["highlight_match_id"] = current_match_id
    return result


@app.route("/bracket_mini")
def bracket_mini():
    payload = fetch_payload()
    return jsonify(build_bracket_mini_payload(payload))




def build_live_candidates_payload(payload):
    entry_map = build_map(payload.get("entries"))
    round_map = build_map(payload.get("rounds"))
    court_map = build_map(payload.get("courts"))
    court_by_match_id = {
        a.get("matchId"): court_map.get(a.get("courtId")) for a in payload.get("activeMatches") or []
    }

    # KO-Spiele, deren Teams noch nicht feststehen, sind nicht auswaehlbar.
    candidates = [
        m for m in payload.get("matches", [])
        if get_effective_state(m) in {"live", "upcoming"}
        and len(m.get("entries") or []) >= 2 and all(m["entries"][:2])
    ]
    candidates = sort_live_candidates(candidates)

    items = []
    for m in candidates:
        entries = m.get("entries", [])
        court = court_by_match_id.get(get_match_id(m))
        court_labels = [f'Tisch {court.get("number", "?")}'] if court else []
        items.append({
            "match_id": get_match_id(m),
            "display_state": get_effective_state(m),
            "round_label": round_label(round_map.get(m.get("roundId"))),
            "team_a": team_label(entries[0] if len(entries) > 0 else None, entry_map),
            "team_b": team_label(entries[1] if len(entries) > 1 else None, entry_map),
            "court_labels": court_labels,
            "group_id": m.get("groupId"),
            "round_order": m.get("roundOrder"),
            "order": m.get("order"),
            "start_time": m.get("startTime"),
            "is_override": get_match_id(m) == stream_override.get("match_id"),
        })

    return {
        "override_match_id": stream_override.get("match_id"),
        "items": items,
    }


@app.route("/stream_override", methods=["GET"])
def get_stream_override():
    return jsonify({"match_id": stream_override.get("match_id")})


@app.route("/stream_override", methods=["POST"])
def set_stream_override():
    payload = request.get_json(silent=True) or {}
    match_id = payload.get("match_id")
    with payload_cache_lock:
        cached = payload_cache["payload"] if cached_payload_matches_current_tournament() else None
    stream_override["match_id"] = str(match_id).strip() if match_id else None
    stream_override["table_match_id"] = called_match_id(cached, STREAM_TABLE_NUMBER) if cached else None
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify({"ok": True, "match_id": stream_override.get("match_id")})


@app.route("/stream_override/clear", methods=["POST"])
def clear_stream_override():
    stream_override.update({"match_id": None, "table_match_id": None})
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify({"ok": True, "match_id": None})


def load_tournament_list():
    """Turniere der Vereinsseite, neueste zuerst. Fehler lassen die alte Liste stehen."""
    with tournament_list_lock:
        if time.monotonic() < tournament_list["next_attempt"]:
            return tournament_list["items"]
        tournament_list["next_attempt"] = time.monotonic() + TOURNAMENT_LIST_SECONDS
        try:
            response = requests.get(ORGANIZER_URL, headers=REQUEST_HEADERS, timeout=API_REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            items = [t for t in response.json().get("tournaments") or [] if t.get("_id") and t.get("date")]
            tournament_list["items"] = sorted(items, key=lambda t: t["date"], reverse=True)
            tournament_list["error"] = ""
        except (requests.RequestException, ValueError) as exc:
            tournament_list["error"] = str(exc)
        return tournament_list["items"]


@app.route("/tournaments")
def tournaments():
    today = datetime.now().date()
    items = []
    for t in load_tournament_list():
        day = datetime.fromisoformat(t["date"].replace("Z", "+00:00")).astimezone().date()
        items.append({
            "id": t["_id"], "name": t.get("name"), "state": t.get("state"), "date": day.isoformat(),
            "today": day == today, "active": t["_id"] == current_tournament_id,
        })
    # Bereits angelegte kuenftige Turniere duerfen das heutige nicht aus der Liste draengen.
    items.sort(key=lambda t: not t["today"])
    return jsonify({"items": items[:TOURNAMENT_LIST_LENGTH], "error": tournament_list["error"]})


@app.route("/status")
def status():
    def seen(kind):
        return overlay_seen[kind] is not None and time.monotonic() - overlay_seen[kind] < 10

    result = {
        "tournament": None, "error": "", "table": None, "timer_used": timer_used(),
        "overlay": "obs" if seen("obs") else "browser" if seen("browser") else None,
        "ratings_loaded": ratings.tournament_id is not None and ratings.tournament_id == current_tournament_id,
        "ratings_error": ratings.error, "player_info": overlay_state["player_info"],
    }
    try:
        payload = fetch_payload()
    except PayloadUnavailable as exc:
        result["error"] = str(exc)
        return jsonify(result)
    cache = get_payload_cache_status()
    result["tournament"] = {
        "name": (payload.get("tournaments") or [{}])[0].get("name"),
        "age_seconds": cache["age_seconds"], "stale": cache["served_stale"],
    }
    match = select_display_match(payload, STREAM_TABLE_NUMBER)
    if match["found"]:
        result["table"] = {k: match[k] for k in ("display_state", "team_a", "team_b", "source_reason")}
    return jsonify(result)


@app.route("/score", methods=["GET"])
def get_score():
    return jsonify(live_score.status())


@app.route("/score/settings", methods=["POST"])
def set_score_settings():
    body = request.get_json(silent=True) or {}
    live_score.configure({
        **{k: bool(body[k]) for k in ("enabled", "replay") if k in body},
        **({"password": str(body["password"])} if "password" in body else {}),
    })
    return jsonify(live_score.status())


@app.route("/score/sets/<int:side>/<action>", methods=["POST"])
def set_score_sets(side, action):
    if side not in (0, 1) or action not in ("plus", "minus"):
        return jsonify({"ok": False}), 404
    live_score.change_sets(side, 1 if action == "plus" else -1)
    return jsonify(live_score.status())


@app.route("/score/replay", methods=["POST"])
def score_replay():
    return jsonify({"ok": live_score.replay()})


@app.route("/score/preview", methods=["POST"])
def score_preview():
    # POST, damit fremde Webseiten das Kamerabild nicht abrufen koennen
    return jsonify(live_score.preview())


@app.route("/score/setup_replay", methods=["POST"])
def score_setup_replay():
    try:
        live_score.setup()
    except (ObsError, KeyError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True})


@app.route("/live_candidates")
def live_candidates():
    payload = fetch_payload()
    return jsonify(build_live_candidates_payload(payload))


@app.route("/history_text")
def history_text():
    return Response(build_history_text(), mimetype="text/plain; charset=utf-8")


@app.route("/history/reset", methods=["GET", "POST"])
def history_reset():
    global table1_history
    table1_history = []
    rebuild_history_index()
    if current_tournament_id:
        save_state(current_tournament_id)
    return jsonify({"ok": True})


@app.route("/history/export")
def history_export():
    if not current_tournament_id:
        return Response(build_history_text(), mimetype="text/plain; charset=utf-8")

    path = tournament_save_path(current_tournament_id)
    if not path.exists():
        path.write_text(
            json.dumps(serialize_state(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return send_file(path, as_attachment=True, download_name=path.name, mimetype="application/json")

@app.route("/debug/display_match_logic/<int:table_number>")
def debug_display_match_logic(table_number):
    payload = fetch_payload()
    result = latest_table_result(payload, table_number)

    return jsonify({
        "court": get_court(payload, table_number),
        "active_assignment": active_assignment(payload, table_number),
        "active_matches": payload.get("activeMatches"),
        "latest_result": None if result is None else {
            k: result.get(k) for k in ("_id", "state", "startTime", "endTime", "courts")
        },
        "stream_override": stream_override,
        "selected": select_display_match(payload, table_number),
    })


def run():
    load_global_config()
    load_state(current_tournament_id)
    live_score.start()
    app.run(host="127.0.0.1", port=PORT, threaded=True)


if __name__ == "__main__":
    run()
