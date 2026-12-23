"""Liest den Spielstand laufend aus dem OBS-Bild und blendet nach Toren eine Zeitlupe ein."""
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
# (Beginn vor dem Ende der Aufnahme, Laenge) in Sekunden. Automatisch endet die Aufnahme kurz nach dem
# Verschieben des Zaehlers, der Ball fiel in den Testspielen hoechstens 2,5 s davor.
REPLAY_AUTO = (4.0, 4.0)
# Beim Knopf auf der Steuerseite kommt die Reaktionszeit dazu.
REPLAY_BUTTON = (7.0, 5.0)
# So lange darf es vom ersten Anzeichen bis zum bestaetigten Tor dauern
CONFIRM_SECONDS = 2.5
# Ausschnitt mit dem Tisch (x, y, Breite, Hoehe bei 1920x1080), mit Platz fuer einen verschobenen Tisch
REPLAY_AREA = (440, 30, 940, 900)


def cut_clip(path, folder, window=REPLAY_AUTO, in_use=None):
    """Schneidet den Moment des Tors in Zeitlupe zurecht und gibt (Datei, Sekunden) zurueck.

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
        size = REPLAY_AREA[2:]
        # Zwei Namen, weil OBS die zuletzt gezeigte Datei noch geoeffnet hat und sonst haengen bleibt.
        clip = folder / "zeitlupe_a.mp4"
        if in_use and Path(in_use).name == clip.name:
            clip = folder / "zeitlupe_b.mp4"
        slow_fps = fps * REPLAY_SPEED_PERCENT / 100
        folder.mkdir(exist_ok=True)
        out = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"mp4v"), slow_fps, size)
        if not out.isOpened():
            raise ObsError("Der Zeitlupen-Clip konnte nicht geschrieben werden.")
        written = 0
        frames = queue.Queue()   # Lesen und Schreiben gleichzeitig, das spart rund ein Drittel der Zeit

        def write():
            while (frame := frames.get()) is not None:
                out.write(frame if scale == 1 else cv2.resize(frame, size))

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        try:
            video.set(cv2.CAP_PROP_POS_FRAMES, start)
            for _ in range(round(window[1] * fps)):
                ok, frame = video.read()
                if not ok:
                    break
                frames.put(frame[y:y + height, x:x + width].copy())
                written += 1
        finally:
            frames.put(None)
            writer.join()
            out.release()
    finally:
        video.release()
    if not written:
        raise ObsError("Die Wiederholung von OBS ist leer.")
    return clip.resolve().as_posix(), written / slow_fps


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


def show_clip(obs, clip, seconds):
    """Spielt den fertigen Clip in der Quelle "Zeitlupe" ab und blendet sie danach wieder aus."""
    scene, item = replay_item(obs)
    if obs.call("GetSceneItemTransform", sceneName=scene, sceneItemId=item)["sceneItemTransform"]["cropLeft"]:
        place_replay(obs, scene, item)   # noch fuer das ganze Bild eingerichtet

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
        time.sleep(max(1, seconds - 0.4))
    finally:
        visible(False)


def place_replay(obs, scene, item):
    """Rechts oben unter dem Turniernamen, in halber Groesse."""
    obs.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item, sceneItemTransform={
        "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
        "positionX": 1430, "positionY": 150, "scaleX": 0.5, "scaleY": 0.5})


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

    def __init__(self, window):
        self.window, self.started = window, time.monotonic()
        self.confirmed = threading.Event()


class LiveScore:
    def __init__(self, path):
        self.path = path
        self.recordings_path = path.with_name("zeitlupe_aufnahmen.json")
        try:
            self.recordings = json.loads(self.recordings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.recordings = []
        self.job = None
        self.settings = {"enabled": False, "replay": False, "password": ""}
        try:
            self.settings.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.lock = threading.Lock()
        self.match = self.match_id = None
        self.live = self.match_over = False
        self.set_correction = [0, 0]
        self.error = self.replay_error = ""
        self.seen = {"vorne": None, "hinten": None}
        self.replay_running = threading.Lock()
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def configure(self, changes):
        self.settings.update({k: v for k, v in changes.items() if k in self.settings})
        self.path.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        self.wake.set()

    def set_match(self, match_id, live):
        """Vom Proxy bei jedem Abruf gemeldet. Ein neues Spiel beginnt bei 0:0."""
        with self.lock:
            if match_id != self.match_id:
                if self.match and self.match_id is not None:
                    self.match.new_match()
                self.match_id, self.set_correction = match_id, [0, 0]
                self.match_over = True
            self.match_over = self.match_over or (self.live and not live)
            self.live = live
            if self.match_over and not self.replay_running.locked():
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
            self._follow_goal(hint, goal)
        return goal

    def _follow_goal(self, hint, goal):
        job, now = self.job, time.monotonic()
        waiting = job is not None and not job.confirmed.is_set() and now - job.started <= CONFIRM_SECONDS
        if goal and waiting:
            job.confirmed.set()
        elif hint and not goal and not waiting:
            self._start(ReplayJob(REPLAY_AUTO))

    def _start(self, job):
        if not self.replay_running.acquire(blocking=False):
            return False
        self.job = job
        threading.Thread(target=self._replay, args=(job,), daemon=True).start()
        return True

    def replay(self):
        """Zeitlupe per Knopf. Laeuft schon eine, passiert nichts."""
        job = ReplayJob(REPLAY_BUTTON)
        job.confirmed.set()
        return self._start(job)

    def _replay(self, job):
        obs = None
        try:
            obs = Obs(self.settings["password"])
            replay_item(obs)
            in_use = obs.call("GetInputSettings", inputName=REPLAY_SOURCE)["inputSettings"].get("local_file")
            recording = save_replay(obs)
            self.recordings.append(recording)
            self._remember_recordings()
            clip, seconds = cut_clip(recording, self.path.parent, job.window, in_use)
            if job.confirmed.wait(max(0, job.started + CONFIRM_SECONDS - time.monotonic())):
                show_clip(obs, clip, seconds)
            self.replay_error = ""
        except (ObsError, KeyError) as exc:
            self.replay_error = str(exc)
        finally:
            if obs:
                obs.close()
            self.replay_running.release()

    def setup(self):
        obs = Obs(self.settings["password"])
        try:
            setup_replay(obs)
        finally:
            obs.close()

    def _run(self):
        while True:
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
                    if not self.replay_running.locked():   # nach einem Abbruch koennte sie noch zu sehen sein
                        scene, item = replay_item(obs)
                        obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=False)
                except ObsError as exc:
                    self.replay_error = self.replay_error or str(exc)
            self.start_reading()
            while self.settings["enabled"]:
                started = time.monotonic()
                frame = cv2.imdecode(np.frombuffer(obs.screenshot(), np.uint8), cv2.IMREAD_COLOR)
                self.error = ""
                self.feed(scoreboard.read(frame))
                time.sleep(max(0.05, READ_SECONDS - (time.monotonic() - started)))
        finally:
            obs.close()
