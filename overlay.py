"""Startet das komplette Overlay in einem Fenster und oeffnet die Steuerseite."""
import logging
import os
import socket
import sys
import threading
import webbrowser

os.chdir(os.path.dirname(os.path.abspath(__file__)))

import proxy  # noqa: E402
import static_server  # noqa: E402

CONTROL_URL = f"http://127.0.0.1:{static_server.PORT}/control.html"


def port_in_use(port):
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def main():
    if port_in_use(proxy.PORT) or port_in_use(static_server.PORT):
        print("Das Overlay laeuft bereits. Die Steuerseite wird geoeffnet.")
        print("Falls sie nicht funktioniert: alle Overlay-Fenster schliessen und neu starten.")
        webbrowser.open(CONTROL_URL)
        return 1

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    static_server.NoCacheStaticHandler.log_message = lambda *args: None
    threading.Thread(target=static_server.run, daemon=True).start()
    threading.Timer(1.5, webbrowser.open, args=(CONTROL_URL,)).start()

    print("Das Overlay laeuft. Dieses Fenster waehrend des Streams offen lassen.")
    print(f"Steuerseite: {CONTROL_URL}")
    proxy.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
