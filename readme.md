# Kicker Stream Overlay

## Overview

This project provides a browser-based overlay for live streaming foosball (table soccer) tournaments. It integrates with the Kickertool API to display real-time match information in OBS or similar streaming software.

The overlay is optimized for tournaments with:

- Randomized preliminary rounds (DYP / Monster DYP)
- Subsequent knockout stages (A/B brackets)
- Multiple tables (focus on Table 1 as stream table)

Key features:

- Automatic detection of the current match on Table 1
- Live / Upcoming / Result state handling
- Manual override via control interface
- Persistent match history with timer
- OBS-friendly layout with minimal table obstruction

---

**Deutsche Kurzanleitung mit Bildern:** `anleitung.html`, also linked at the top of the control interface (`http://127.0.0.1:8000/anleitung.html`)

---

## Project Structure

```
project-root/
├── Overlay.html              # Main stream overlay (used in OBS browser source)
├── control.html              # Manual control interface (override matches)
├── anleitung.html            # German quick guide for stream operators (printable)
├── anleitung_bilder/         # Screenshots used in the quick guide
├── standings_mini.html       # Mini standings panel
├── standings_full.html       # fullscreen standings panel
├── bracket_mini.html         # Mini bracket panel (KO phase)
├── overlay.py                # Starts backend and webserver in one window
├── live_score.py             # Live score and slow-motion replay through OBS
├── scoreboard.py             # Reads the counters at the table from the camera picture
├── obs.py                    # Small client for the OBS WebSocket server
├── ratings.py                # League data and ratings from rating.tablesoccer.rocks
├── proxy.py                  # Backend proxy (API aggregation + logic)
├── static_server.py          # Local static webserver without browser cache
├── start_overlay.bat         # Windows start script
├── requirements.txt          # Python dependencies
├── .gitignore                # Ignored files and folders
└── overlay_state/            # Last state of the overlay per tournament (ignored)
```

---

## Requirements

- Python 3.9+
- Modern web browser

### Install Python

Download Python from:

[https://www.python.org/downloads/](https://www.python.org/downloads/)

During installation, make sure to enable:

- ✔ "Add Python to PATH"

---

### Install dependencies (Webserver)

For the normal Windows setup, this step is now handled automatically by `start_overlay.bat`.

If you want to install dependencies manually, open a terminal in the project folder and run:

```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

This installs the required packages (including Flask, Flask-Cors and Requests), which are needed for the local backend.

If `requirements.txt` is missing, create it with the following content:

```
flask
flask-cors
requests
python-dotenv
websocket-client
numpy
opencv-python-headless
```

---

## Setup

### 1. Clone repository

```
git clone https://github.com/kpostler/Kickertool_Streaming_Overlay.git
cd Kickertool_Streaming_Overlay
```

---

### 2. Start the overlay

Use the provided batch file:

```
start_overlay.bat
```

This will:

- Detect a working Python interpreter automatically (`python`, `python3`, `py -3`)
- Create a local virtual environment in `.venv` if needed
- Install the packages from `requirements.txt` (only on the first start or after changes)
- Start backend and webserver in a single window (`overlay.py`)
- Open the control interface in your browser

Keep the window open during the stream. Starting it twice only opens the control interface again.

---

### 3. Configure Tournament

Select the tournament from the list in the control interface. The list shows the tournaments of one Kickertool page, set by the environment variable `KICKERTOOL_PAGE` (default `augsburger_kickerkiste`).

Any other tournament can be selected by its URL, e.g.:

```
https://live.kickertool3.de/your_club/tournaments/tio:HBs4AA4Kx90V2/live
```

Paste this link into the control interface (`control.html`).

👉 The overlay will automatically extract the tournament ID.

---


### 4. Configure OBS

Add a **Browser Source**:

- URL:

```
http://127.0.0.1:8000/overlay.html
```

- Recommended resolution:

```
1920x1080
```

---

## Control Interface

The control interface opens automatically when starting via `start_overlay.bat`.

Alternatively:

```
http://127.0.0.1:8000/control.html
```

Features:

- View all currently running matches
- Manually select match for stream
- Override automatic table detection
- Status lamps for tournament, OBS, Table 1 and stream timer
- Show or hide the player info
- Turn live score and slow-motion replay on or off, correct sets by hand
- Warning when the counters cannot be found in the camera picture
- Camera picture with frames that shows whether the table stands in the right place

Use case:

- When Kickertool assigns incorrect table priority
- When production wants to focus on a specific match

---

## Core Logic

### Automatic match selection

Priority order:

1. Manual override (if active)
2. Match currently assigned to Table 1 in Kickertool
3. Last result played on Table 1

Additional behavior:

- For running matches, Kickertool only provides the table in the `activeMatches` list. `match.courts` is filled after the match has ended.
- While Table 1 is free, its last result stays visible. Matches from other tables are never shown automatically.
- A manual override ends automatically as soon as a new match is called on Table 1.

---

### Match states

- `live` → currently running match
- `upcoming` → next scheduled match
- `result` → finished match
- `bye` → no opponent

---

### History tracking

- Tracks played matches with timestamps
- Persists across restarts
- Used for stream timeline and debugging
- Timestamps use the start time from Kickertool, so the polling delay does not matter
- Matches played before the stream timer was started are left out of the YouTube list, except for the last one (`0:00:00`)

---

### Player info

- Tournament rank and win/loss record come from the Kickertool data
- League, team and rating come from `rating.tablesoccer.rocks`. The ranking is loaded once per tournament, as soon as matches exist
- The rating shown is the conservative value (mu - 3 sigma) the ranking is sorted by, with the rank in brackets. Negative values are hidden and only the rank is shown
- Ratings are matched by full name and only for players registered with a federation number

---

### Live score and slow motion (optional)

Both are off by default. They need OBS 28 or newer on the same computer with the WebSocket server enabled (Tools > WebSocket Server Settings). Enter its password in the control interface. The slow motion also needs the replay buffer to be enabled in the OBS output settings.

- Goals and sets are read from the counters at both ends of the Leonhart table. The backend asks OBS for two pictures per second, the camera stays in OBS as it is
- A new value counts after about 1 second, so a hand in front of a counter does not change the score
- If the counters still show old goals when a match is called, the score stays at 0:0 without slow motion until a goal counter is reset to 0. Goals during warm-up are not counted
- The winning goal of a set is usually not moved on the counter and therefore not shown. Sets come from the set counters
- If a counter cannot be found for 30 seconds, the score is hidden and the control interface shows a warning
- After each goal, the last seconds are shown at half speed in the OBS source `Zeitlupe`. It starts at normal speed. If a goal is counted so late that the table was already empty, no slow motion is shown. The control interface can create this source. The replay buffer files saved for this are deleted after each match, other files in that folder are not touched
- The table may stand differently each time: in simulations everything stayed readable up to 6 degrees of rotation and several centimeters of movement. Height, tilt and zoom of the camera must stay the same. Another table or camera angle needs changes in `scoreboard.py`

---

### API polling / caching

- The backend fetches tournament data from `https://api.tournament.io/v1/table_soccer/result/tournaments/{tournament_id}`
- Browser pages may refresh more often locally, but the proxy only calls the external Tournament API at most once every `15` seconds by default
- The last successful API payload is cached in the proxy
- Requests are conditional (`ETag`), so unchanged data is not transferred again
- Finished tournaments are only checked every 5 minutes
- After errors the proxy waits longer with each failed attempt (up to 5 minutes, or longer if the API sends `Retry-After`)
- Without an open overlay or control page, no API requests are made
- If the API temporarily returns bad responses, times out or is unavailable, the proxy keeps serving the last valid payload when available

The polling interval can be adjusted via `TOURNAMENT_API_POLL_INTERVAL`.
The request timeout can be adjusted via `TOURNAMENT_API_TIMEOUT`.

---

## Webserver

The backend runs a local webserver (Flask).
Static files are served by `static_server.py` with disabled browser caching, so overlay changes are picked up more reliably.

Default configuration in this project:

```
http://127.0.0.1:8000
```

If you change the port in `proxy.py`, you must also update the URLs in OBS and your browser.

---

## Tests

```
.venv\Scripts\python.exe -m unittest discover tests
```

---

## Known Issues

- The tournament endpoint used by the proxy is not part of the documented [Tournament.app API](https://tournament.app/manual/api/) and may change or be restricted

## License

This project is licensed under the MIT License.

You are free to use, modify and distribute this software.
