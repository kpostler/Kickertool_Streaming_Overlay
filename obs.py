"""Kleiner Client fuer die in OBS eingebaute WebSocket-Schnittstelle (Protokoll 5, OBS ab Version 28)."""
import base64
import hashlib
import json
import uuid

import websocket

URL = "ws://127.0.0.1:4455"
REPLAY_SOURCE = "Zeitlupe"


class ObsError(Exception):
    pass


def auth_string(password, salt, challenge):
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()


class Obs:
    def __init__(self, password="", url=URL):
        try:
            self.ws = websocket.create_connection(url, timeout=5)
        except (OSError, websocket.WebSocketException) as exc:
            raise ObsError("OBS ist nicht erreichbar. Laeuft OBS, und ist der WebSocket-Server eingeschaltet?") from exc
        try:
            hello = json.loads(self.ws.recv())["d"]
            identify = {"rpcVersion": 1, "eventSubscriptions": 0}
            if "authentication" in hello:
                auth = hello["authentication"]
                identify["authentication"] = auth_string(password, auth["salt"], auth["challenge"])
            self.ws.send(json.dumps({"op": 1, "d": identify}))
            if json.loads(self.ws.recv())["op"] != 2:
                raise ObsError("OBS hat die Anmeldung abgelehnt.")
        except (OSError, ValueError, KeyError, websocket.WebSocketException) as exc:
            self.close()
            raise ObsError("OBS hat die Anmeldung abgelehnt. Stimmt das WebSocket-Passwort?") from exc

    def close(self):
        try:
            self.ws.close()
        except (OSError, websocket.WebSocketException):
            pass

    def call(self, request, **data):
        request_id = uuid.uuid4().hex
        try:
            self.ws.send(json.dumps({"op": 6, "d": {
                "requestType": request, "requestId": request_id, "requestData": data}}))
            while True:
                message = json.loads(self.ws.recv())
                if message["op"] == 7 and message["d"]["requestId"] == request_id:
                    break
        except (OSError, ValueError, websocket.WebSocketException) as exc:
            raise ObsError("Verbindung zu OBS unterbrochen.") from exc
        status = message["d"]["requestStatus"]
        if not status["result"]:
            raise ObsError(f"{request}: {status.get('comment') or status.get('code')}")
        return message["d"].get("responseData") or {}

    def scene(self):
        answer = self.call("GetCurrentProgramScene")
        return answer.get("sceneName") or answer["currentProgramSceneName"]

    def screenshot(self):
        """Das aktuelle Sendebild als JPEG-Bytes in 1920x1080."""
        answer = self.call("GetSourceScreenshot", sourceName=self.scene(), imageFormat="jpg",
                           imageWidth=1920, imageHeight=1080, imageCompressionQuality=90)
        return base64.b64decode(answer["imageData"].split(",", 1)[1])
