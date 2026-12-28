"""Liest den Spielstand laufend aus dem OBS-Bild und blendet nach Toren eine Zeitlupe ein."""
import base64
import json
import queue
import threading
import time
from pathlib import Path

from obs import REPLAY_SOURCE, Obs, ObsError

READ_SECONDS = 0.5
RETRY_SECONDS = 10
# Haende verdecken einen Zaehler nur kurz (im Test hoechstens 11 s), erst danach warnen.
MISSING_SECONDS = 30
REPLAY_SPEED_PERCENT = 50
# (Beginn vor dem Ende der Aufnahme, Laenge, davon am Anfang in normalem Tempo) in Sekunden.
# Automatisch endet die Aufnahme kurz nach dem Verschieben des Zaehlers. In den Testspielen fiel der Ball
# meist hoechstens 2,5 s davor, einmal 4,5 s.
REPLAY_AUTO = (6.0, 6.0, 2.5)
# Beim Knopf auf der Steuerseite kommt die Reaktionszeit dazu.
REPLAY_BUTTON = (7.0, 5.0, 0)
# Bewegt sich am Anfang so lange nichts auf dem Tisch, liegt das Tor zu weit zurueck.
STILL_SECONDS = 3
STILL_PERCENT = 1
# So lange wartet eine vorbereitete Zeitlupe hoechstens, z. B. weil eine Hand den Zaehler verdeckt
CONFIRM_SECONDS = 10
# War der Zaehler nach einem Anzeichen laenger verdeckt, gilt erst das naechste Anzeichen
COVERED_SECONDS = 2
# Ausschnitt mit dem Tisch (x, y, Breite, Hoehe bei 1920x1080), mit Platz fuer einen verschobenen Tisch
REPLAY_AREA = (440, 60, 940, 900)
# So gross erscheint sie im Bild. Groesser zu schreiben kostet nur Zeit.
REPLAY_SIZE = (470, 450)


def moved_percent(before, after):
    """Anteil des Spielfelds, auf dem sich zwischen zwei kleinen Bildern etwas bewegt hat."""
    import cv2
    change = cv2.absdiff(before, after)[24:160, 40:150].max(axis=2)
    return (change > 40).mean() * 100


def cut_clip(path, folder, window=REPLAY_AUTO, in_use=None):
    """Schneidet den Moment des Tors in Zeitlupe zurecht und gibt (Datei, Sekunden, Bewegung zu sehen) zurueck.

    OBS kann in einer Aufnahme nur grob springen (oft um mehrere Sekunden daneben), deshalb
    bekommt es einen fertigen Clip.
    """
    import cv2
    video = cv2.VideoCapture(path)
    try:
        fps, count = video.get(cv2.CAP_PROP_FPS), int(video.get(cv2.CAP_PROP_FRAME_COUNT))
        if not fps or count < 1:
            raise ObsError("Die Wiederholung von OBS ist nicht lesbar.")
        start = max(0, count - round(window[0] * fps))
        # Die Aufnahme hat die Ausgabegroesse von OBS, oft 1280x720.
        scale = video.get(cv2.CAP_PROP_FRAME_WIDTH) / 1920
        x, y, width, height = (round(v * scale) for v in REPLAY_AREA)
        # Zwei Namen, weil OBS die zuletzt gezeigte Datei noch geoeffnet hat und sonst haengen bleibt.
        clip = folder / "zeitlupe_a.mp4"
        if in_use and Path(in_use).name == clip.name:
            clip = folder / "zeitlupe_b.mp4"
        slow_fps = fps * REPLAY_SPEED_PERCENT / 100
        folder.mkdir(exist_ok=True)
        out = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"mp4v"), slow_fps, REPLAY_SIZE)
        if not out.isOpened():
            raise ObsError("Der Zeitlupen-Clip konnte nicht geschrieben werden.")
        written, fast, small, moved = 0, round(window[2] * fps), None, False
        frames = queue.Queue()   # Lesen und Schreiben gleichzeitig, das spart rund ein Drittel der Zeit

        def write():
            while (frame := frames.get()) is not None:
                out.write(frame)

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        try:
            video.set(cv2.CAP_PROP_POS_FRAMES, start)
            for number in range(round(window[1] * fps)):
                if not video.grab():
                    break
                # Normales Tempo entsteht durch Weglassen von Bildern.
                keep = number >= fast or number * REPLAY_SPEED_PERCENT % 100 < REPLAY_SPEED_PERCENT
                check = not moved and number < STILL_SECONDS * fps and number % max(1, round(fps / 6)) == 0
                if not keep and not check:
                    continue
                frame = video.retrieve()[1][y:y + height, x:x + width]
                if check:
                    before, small = small, cv2.resize(frame, (188, 180), interpolation=cv2.INTER_AREA)
                    moved = before is not None and moved_percent(before, small) > STILL_PERCENT
                if keep:
                    frames.put(cv2.resize(frame, REPLAY_SIZE))
                    written += 1
        finally:
            frames.put(None)
            writer.join()
            out.release()
    finally:
        video.release()
    if not written:
        raise ObsError("Die Wiederholung von OBS ist leer.")
    return clip.resolve().as_posix(), written / slow_fps, moved


def save_replay(obs):
    """Laesst OBS den Wiederholungspuffer speichern und gibt den Dateipfad zurueck."""
    if not obs.call("GetReplayBufferStatus")["outputActive"]:
        obs.call("StartReplayBuffer")
        raise ObsError("Wiederholungspuffer war aus und wurde gestartet. Ab dem naechsten Tor gibt es eine Zeitlupe.")
    try:
        before = obs.call("GetLastReplayBufferReplay").get("savedReplayPath")
    except ObsError:
        before = None   # noch nie gespeichert
    obs.call("SaveReplayBuffer")
    for _ in range(60):
        time.sleep(0.1)
        try:
            path = obs.call("GetLastReplayBufferReplay").get("savedReplayPath")
        except ObsError:
            continue
        if path and path != before:
            return path
    raise ObsError("OBS hat keine Wiederholung gespeichert.")


def replay_item(obs):
    """Szene und Nummer der Quelle "Zeitlupe"."""
    scene = obs.scene()
    try:
        return scene, obs.call("GetSceneItemId", sceneName=scene, sourceName=REPLAY_SOURCE)["sceneItemId"]
    except ObsError as exc:
        raise ObsError(f'In der OBS-Szene "{scene}" fehlt die Quelle "{REPLAY_SOURCE}". Bitte unten einrichten.') from exc


def show_clip(obs, clip, seconds, stop):
    """Spielt den fertigen Clip in der Quelle "Zeitlupe" ab und blendet sie danach wieder aus."""
    scene, item = replay_item(obs)

    def visible(on):
        obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=on)

    obs.call("SetInputSettings", inputName=REPLAY_SOURCE, inputSettings={
        "is_local_file": True, "local_file": clip, "looping": False,
        "restart_on_activate": False, "speed_percent": 100})
    obs.call("TriggerMediaInputAction", inputName=REPLAY_SOURCE,
             mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")
    for _ in range(40):
        time.sleep(0.05)
        status = obs.call("GetMediaInputStatus", inputName=REPLAY_SOURCE)
        loaded = abs((status.get("mediaDuration") or 0) - seconds * 1000) < 500
        if loaded and 0 < (status.get("mediaCursor") or 0) < 2000:   # laeuft wirklich
            break
    else:
        raise ObsError("OBS konnte die Wiederholung nicht laden.")
    visible(True)
    try:
        stop.wait(max(1, seconds - 0.4))
    finally:
        visible(False)


def place_replay(obs, scene, item):
    """Rechts oben unter dem Turniernamen."""
    obs.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item, sceneItemTransform={
        "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
        "positionX": 1430, "positionY": 150, "scaleX": 1, "scaleY": 1})


def setup_replay(obs):
    """Legt die Quelle "Zeitlupe" rechts oben in der aktuellen Szene an, unsichtbar und nur einmal."""
    scene = obs.scene()
    names = [i["sourceName"] for i in obs.call("GetSceneItemList", sceneName=scene)["sceneItems"]]
    if REPLAY_SOURCE not in names:
        item = obs.call("CreateInput", sceneName=scene, inputName=REPLAY_SOURCE, inputKind="ffmpeg_source",
                        inputSettings={"is_local_file": True, "looping": False}, sceneItemEnabled=False)["sceneItemId"]
        place_replay(obs, scene, item)
        obs.call("SetInputMute", inputName=REPLAY_SOURCE, inputMuted=True)
    if not obs.call("GetReplayBufferStatus")["outputActive"]:
        obs.call("StartReplayBuffer")


class ReplayJob:
    """Eine Zeitlupe, die schon vorbereitet wird, bevor das Tor bestaetigt ist."""

    def __init__(self, window, started=None):
        self.window, self.started = window, started or time.monotonic()
        self.decided, self.stop = threading.Event(), threading.Event()
        self.show, self.thread = False, None

    def decide(self, show):
        if not self.decided.is_set():
            self.show = show
            self.decided.set()


class LiveScore:
    def __init__(self, path):
        self.path = path
        self.recordings_path = path.with_name("zeitlupe_aufnahmen.json")
        try:
            self.recordings = json.loads(self.recordings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.recordings = []
        self.job = self.showing = self.clip = self.sign = self.last_sign = None
        self.show_lock = threading.Lock()
        self.picture = None   # letztes Kamerabild mit seiner Ablesung
        self.settings = {"enabled": False, "replay": False, "password": ""}
        try:
            self.settings.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.lock = threading.Lock()
        self.started_id, self.table_known = None, False
        self.match = self.match_id = None
        self.live = self.match_over = False
        self.set_correction = [0, 0]
        self.error = self.replay_error = ""
        self.seen = {"vorne": None, "hinten": None}
        self.prepare_lock = threading.Lock()
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def configure(self, changes):
        self.settings.update({k: v for k, v in changes.items() if k in self.settings})
        self.path.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        self.wake.set()

    def set_match(self, match_id, live):
        """Vom Proxy bei jedem Abruf gemeldet, ohne Spiel an Tisch 1 mit None.

        Ein neues Spiel beginnt bei 0:0. Nur wenn es bei der ersten Meldung nach dem Start schon laeuft,
        gilt der Stand am Zaehler: dann wurde das Overlay mitten im Spiel gestartet.
        """
        with self.lock:
            if match_id != self.match_id:
                self.match_id, self.set_correction = match_id, [0, 0]
                self.match_over = True
            if live and match_id != self.started_id:
                if self.match and self.table_known:
                    self.match.new_match()
                self.started_id = match_id
            self.table_known = True
            self.match_over = self.match_over or (self.live and not live)
            self.live = live
            if self.match_over and not self.prepare_lock.locked():
                self.match_over = False
                self._delete_recordings()

    def _remember_recordings(self):
        self.recordings_path.write_text(json.dumps(self.recordings), encoding="utf-8")

    def _delete_recordings(self):
        """Loescht nach dem Spiel nur die Aufnahmen, die fuer die Zeitlupe gespeichert wurden."""
        if not self.recordings:
            return
        left = []
        for name in self.recordings:
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:
                left.append(name)   # noch geoeffnet, nach dem naechsten Spiel wieder versuchen
        self.recordings = left
        self._remember_recordings()

    def _sets(self):
        counted = self.match.sets if self.match else [0, 0]
        return [(value or 0) + extra for value, extra in zip(counted, self.set_correction)]

    def change_sets(self, side, delta):
        """Korrektur von Hand, zusaetzlich zum Zaehler am Tisch."""
        with self.lock:
            if self._sets()[side] + delta >= 0:
                self.set_correction[side] += delta

    def start_reading(self):
        with self.lock:
            self.seen = dict.fromkeys(self.seen, time.monotonic())

    def missing_counters(self):
        """Zaehler, die laenger nicht zu finden waren, obwohl Bilder aus OBS ankommen."""
        if not self.settings["enabled"] or self.error:
            return []
        now = time.monotonic()
        return [name for name, seen in self.seen.items() if seen is not None and now - seen > MISSING_SECONDS]

    def status(self):
        with self.lock:
            goals = list(self.match.goals) if self.match else [None, None]
            missing = self.missing_counters()
            ready = self.settings["enabled"] and not self.error and not missing and None not in goals
            return {
                "enabled": self.settings["enabled"], "replay": self.settings["replay"],
                "password_set": bool(self.settings["password"]),
                "visible": ready and self.live, "reading": ready,
                "goals": goals, "sets": self._sets(), "missing": missing,
                "waiting": bool(self.live and self.match and self.match.waiting),
                "error": self.error, "replay_error": self.replay_error,
            }

    def feed(self, reading):
        """Verarbeitet eine Ablesung und gibt zurueck, ob gerade ein Tor gefallen ist.

        Schon beim ersten Anzeichen beginnt die Zeitlupe im Hintergrund, gezeigt wird sie erst nach
        der Bestaetigung.
        """
        with self.lock:
            before = list(self.match.goals)
            # Ein nicht zurueckgestellter Zaehler (old_goals) ist kein Anzeichen fuer ein Tor.
            hint = self.live and not self.match.waiting and any(a is not None and b == a + 1 and b != old for a, b, old
                                     in zip(before, reading.goals, self.match.old_goals))
            self.match.update(*reading)
            for name, value in (("hinten", reading.goals[0]), ("vorne", reading.goals[1])):
                if value is not None:
                    self.seen[name] = time.monotonic()
            goal = self.live and any(a is not None and b is not None and b == a + 1
                                     for a, b in zip(before, self.match.goals))
        if self.settings["replay"]:
            self._follow_goal(hint, goal, None in reading.goals)
        return goal

    def _follow_goal(self, hint, goal, covered):
        """self.sign ist die Zeit, seit der ein neuer Stand am Zaehler zu sehen ist."""
        now = time.monotonic()
        if hint and (self.sign is None or now - self.last_sign > COVERED_SECONDS):
            self.sign = now
            self._start(ReplayJob(REPLAY_AUTO, now))
        elif goal and self.sign is None:   # Zeitlupe wurde gerade erst eingeschaltet
            self._start(ReplayJob(REPLAY_AUTO))
        if hint:
            self.last_sign = now
        if goal:
            self.job.decide(True)
            self.sign = None
        elif not hint and not covered and self.sign is not None:
            self.job.decide(False)   # Fehlalarm, der alte Stand ist wieder zu sehen
            self.sign = None

    def _start(self, job):
        if self.job:
            self.job.decide(False)
        self.job = job
        job.thread = threading.Thread(target=self._replay, args=(job,), daemon=True)
        job.thread.start()

    def replay(self):
        """Zeitlupe per Knopf. Wird gerade eine vorbereitet, passiert nichts."""
        if self.prepare_lock.locked():
            return False
        job = ReplayJob(REPLAY_BUTTON)
        job.decide(True)
        self._start(job)
        return True

    def _replay(self, job):
        obs = None
        try:
            with self.prepare_lock:
                if job.decided.is_set() and not job.show:
                    return
                obs = Obs(self.settings["password"])
                replay_item(obs)
                in_use = self.clip or obs.call(
                    "GetInputSettings", inputName=REPLAY_SOURCE)["inputSettings"].get("local_file")
                begin, *rest = job.window
                begin += time.monotonic() - job.started   # musste sie warten, liegt das Tor weiter zurueck
                recording = save_replay(obs)
                self.recordings.append(recording)
                self._remember_recordings()
                clip, seconds, moved = cut_clip(recording, self.path.parent, (begin, *rest), in_use)
                job.decided.wait(CONFIRM_SECONDS)
                show = job.show and (moved or job.window is REPLAY_BUTTON)
                if show:
                    self.clip = clip
            # Ab hier darf das naechste Tor vorbereitet werden.
            if show:
                if self.showing:
                    self.showing.stop.set()   # das neue Tor loest die laufende Zeitlupe ab
                with self.show_lock:
                    self.showing = job
                    show_clip(obs, clip, seconds, job.stop)
            self.replay_error = ""
        except (ObsError, KeyError) as exc:
            self.replay_error = str(exc)
        finally:
            if obs:
                obs.close()

    def preview(self):
        """Kamerabild mit Suchbereichen fuer die Steuerseite."""
        picture = self.picture
        if not self.settings["enabled"] or self.error or not picture:
            return {"image": None, "error": self.error}
        import scoreboard
        frame, reading = picture
        image = base64.b64encode(scoreboard.preview(frame, reading)).decode()
        return {"image": f"data:image/jpeg;base64,{image}", "error": "",
                "goals": reading.goals, "sets": reading.sets}

    def setup(self):
        obs = Obs(self.settings["password"])
        try:
            setup_replay(obs)
        finally:
            obs.close()

    def _run(self):
        while True:
            self.picture = None
            if not self.settings["enabled"]:
                self.error = ""
                self.wake.wait()
                self.wake.clear()
                continue
            try:
                self._read_loop()
            except ImportError:
                self.error = "Pakete fehlen. Bitte start_overlay.bat neu starten."
            except Exception as exc:   # noqa: BLE001 - die Anzeige darf das Overlay nie mitreissen
                self.error = str(exc) or type(exc).__name__
            self.wake.wait(RETRY_SECONDS)
            self.wake.clear()

    def _read_loop(self):
        # Erst hier laden: ohne eingeschalteten Spielstand braucht das Overlay OpenCV nicht.
        import cv2
        import numpy as np
        import scoreboard
        with self.lock:
            self.match = self.match or scoreboard.Match()
        obs = Obs(self.settings["password"])
        try:
            if self.settings["replay"]:
                try:
                    if not obs.call("GetReplayBufferStatus")["outputActive"]:
                        obs.call("StartReplayBuffer")
                    self.replay_error = ""
                except ObsError:
                    self.replay_error = "Bitte in OBS unter Einstellungen > Ausgabe den Wiederholungspuffer aktivieren."
                try:
                    if not self.show_lock.locked():   # nach einem Abbruch koennte sie noch zu sehen sein
                        scene, item = replay_item(obs)
                        obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=False)
                except ObsError as exc:
                    self.replay_error = self.replay_error or str(exc)
            self.start_reading()
            while self.settings["enabled"]:
                started = time.monotonic()
                frame = cv2.imdecode(np.frombuffer(obs.screenshot(), np.uint8), cv2.IMREAD_COLOR)
                self.error = ""
                reading = scoreboard.read(frame)
                self.picture = frame, reading
                self.feed(reading)
                time.sleep(max(0.05, READ_SECONDS - (time.monotonic() - started)))
        finally:
            obs.close()
