import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import proxy  # noqa: E402


def match(match_id, state, courts=None, end=None, winner=None, group="A", round_order=0, entries=("p1", "p2")):
    result = {
        "_id": match_id, "state": state, "groupId": group, "stageId": "ko",
        "roundId": "r1", "roundOrder": round_order, "order": 0, "entries": list(entries),
    }
    if state == "played":
        result.update(courts=courts, endTime=end, winner=winner, points=[1, 0])
    return result


def payload(matches, active=(), state="running"):
    return {
        "tournaments": [{"name": "Test", "state": state}],
        "entries": [{"_id": f"p{i}", "type": "player_name", "name": f"Spieler {i}"} for i in range(1, 5)],
        "courts": [{"_id": "c1", "number": 1}, {"_id": "c2", "number": 2}],
        "stages": [{"_id": "ko", "name": "KO-Runde", "tournamentMode": "elimination"}],
        "groups": [], "rounds": [{"_id": "r1", "name": "FINALS", "nameParams": {"denominator": 8}}],
        "matches": matches,
        "activeMatches": [{"courtId": c, "matchId": m, "announced": a} for c, m, a in active],
    }


def response(status=200, body=None, headers=None):
    res = requests.Response()
    res.status_code = status
    res.headers.update(headers or {})
    res.json = lambda: body
    return res


class ProxyTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(proxy, "save_state")
        patcher.start()
        self.addCleanup(patcher.stop)
        proxy.current_tournament_id = "tio:test"
        proxy.clear_payload_cache()
        proxy.reset_runtime_state()

    def shown(self, data):
        selected = proxy.select_display_match(data)
        return selected.get("match_id"), selected["display_state"]


class SelectionTest(ProxyTest):
    old = match("old", "played", ["c1"], "2026-01-01T10:00:00Z", 0)

    def test_running_match_on_table_1_wins(self):
        data = payload([match("t2", "running"), match("t1", "running", group="B")],
                       [("c2", "t2", True), ("c1", "t1", True)])
        self.assertEqual(self.shown(data), ("t1", "live"))

    def test_result_is_held_while_other_tables_play(self):
        data = payload([self.old, match("t2", "running", round_order=1), match("next", "open", round_order=1)],
                       [("c2", "t2", True)])
        self.assertEqual(self.shown(data), ("old", "result"))

    def test_latest_result_by_end_time(self):
        newer = match("newer", "played", ["c1"], "2026-01-01T11:00:00Z", 1, group="B")
        other = match("other", "played", ["c2"], "2026-01-01T12:00:00Z", 1)
        self.assertEqual(self.shown(payload([newer, self.old, other])), ("newer", "result"))

    def test_assigned_but_not_called_is_upcoming(self):
        data = payload([self.old, match("next", "planned")], [("c1", "next", False)])
        self.assertEqual(self.shown(data), ("next", "upcoming"))

    def test_nothing_known_for_table_1(self):
        self.assertEqual(self.shown(payload([match("t2", "running")], [("c2", "t2", True)])), (None, "none"))

    def test_override_ends_with_next_called_match(self):
        proxy.stream_override.update(match_id="t2", table_match_id="t1")
        matches = [match("t1", "running"), match("t2", "running"), match("new", "running")]
        same = payload(matches, [("c1", "t1", True), ("c2", "t2", True)])
        proxy.expire_stream_override(same)
        self.assertEqual(self.shown(same)[0], "t2")
        changed = payload(matches, [("c1", "new", True), ("c2", "t2", True)])
        proxy.expire_stream_override(changed)
        self.assertEqual(self.shown(changed)[0], "new")

    def test_labels_and_ids(self):
        self.assertEqual(proxy.round_label({"name": "FINALS", "nameParams": {"denominator": 8}}), "1/8 Finale")
        for value in ("tio:Ab1", "https://x/club/tournaments/tio:Ab1/live", "https://x/tio%3AAb1"):
            self.assertEqual(proxy.extract_tournament_id(value), "tio:Ab1")
        self.assertIsNone(proxy.extract_tournament_id("https://x/tournaments/abc"))


class ApiLoadTest(ProxyTest):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        for target, attribute in ((proxy.requests, "get"), (proxy.time, "monotonic")):
            patcher = mock.patch.object(target, attribute)
            setattr(self, attribute, patcher.start())
            self.addCleanup(patcher.stop)
        self.monotonic.side_effect = lambda: self.now

    def test_one_request_per_interval_and_etag(self):
        data = payload([])
        self.get.return_value = response(200, data, {"ETag": "abc"})
        for _ in range(20):
            self.assertIs(proxy.fetch_payload(), data)
        self.assertEqual(self.get.call_count, 1)

        self.now += proxy.API_POLL_INTERVAL_SECONDS
        self.get.return_value = response(304)
        self.assertIs(proxy.fetch_payload(), data)
        self.assertEqual(self.get.call_args.kwargs["headers"]["If-None-Match"], "abc")
        self.assertEqual(self.get.call_count, 2)

    def test_finished_tournament_is_polled_rarely(self):
        self.get.return_value = response(200, payload([], state="finished"))
        proxy.fetch_payload()
        self.now += 299
        proxy.fetch_payload()
        self.assertEqual(self.get.call_count, 1)

    def test_retry_after_is_respected_and_old_data_kept(self):
        data = payload([])
        self.get.return_value = response(200, data)
        proxy.fetch_payload()
        self.now += 15
        self.get.return_value = response(429, headers={"Retry-After": "600"})
        self.assertIs(proxy.fetch_payload(), data)
        self.now += 599
        self.assertIs(proxy.fetch_payload(), data)
        self.assertEqual(self.get.call_count, 2)

    def test_backoff_doubles(self):
        self.get.side_effect = requests.ConnectionError("offline")
        for expected_wait in (15, 30, 60, 120, 240, 300, 300):
            calls = self.get.call_count
            for step in (0, expected_wait - 1):
                self.now += step
                with self.assertRaises(proxy.PayloadUnavailable):
                    proxy.fetch_payload()
            self.assertEqual(self.get.call_count, calls + 1)
            self.now += 1

    def test_without_tournament_no_request(self):
        proxy.current_tournament_id = None
        self.assertEqual(proxy.app.test_client().get("/display_match/1").status_code, 503)
        self.assertEqual(proxy.app.test_client().get("/config").status_code, 200)
        self.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
