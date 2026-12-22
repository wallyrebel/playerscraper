import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import top_performers as tp


class CoverageTests(unittest.TestCase):
    def result(self, ok=True, **metrics):
        return tp.SportDateResult(tp.SPORT_CONFIGS[0], "10/26/2026", scoreboard_ok=ok,
                                  error=None if ok else "HTTP 406", metrics={**tp.new_metrics(), **metrics})

    def test_complete_empty_partial_failed_are_distinct(self):
        window = [date(2026, 10, 25), date(2026, 10, 26)]
        for results, state in [([self.result()], "complete"),
                               ([self.result(), self.result(False)], "partial"),
                               ([self.result(False)] * 12, "failed")]:
            self.assertEqual(tp.coverage_state(results), state)
            subject = tp.build_subject(False, [], window, results=results)
            body = tp.build_body([], window, results, 0)
            self.assertIn(state.upper(), body)
            if state == "complete":
                self.assertIn("No New Qualifying", subject)
            else:
                self.assertIn(state.upper(), subject)
                self.assertNotIn("No New Qualifying", subject)
                self.assertNotIn("No new players met", body)

    def test_game_failures_and_caps_are_partial(self):
        for metrics in [{"games_failed": 1}, {"games_capped": 1}]:
            self.assertEqual(tp.coverage_state([self.result(**metrics)]), "partial")

    def test_total_failure_returns_one_and_preserves_ledger_even_when_emailed(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "ledger.json"
            before = json.dumps({"entries": {"existing": {"sent": "unchanged"}}})
            ledger.write_text(before)
            import os
            old = os.getcwd()
            os.chdir(directory)
            try:
                with patch.object(tp, "run_scrape", return_value=([], [self.result(False)] * 12)), \
                     patch.object(tp, "send_email") as send:
                    code = tp.main(["--ledger", str(ledger), "--only-when-new"])
                self.assertEqual(code, 1)
                self.assertEqual(ledger.read_text(), before)
                self.assertIn("FAILED", send.call_args.args[0])
                self.assertEqual(json.loads(Path("run-report.json").read_text())["coverage"], "failed")
            finally:
                os.chdir(old)

    def test_access_denial_not_retried_and_blank_200_is_failure(self):
        for status in [403, 406]:
            page = Mock()
            page.goto.return_value.status = status
            with self.assertRaises(tp.SourceAccessError):
                tp.fetch_scoreboard(page, "https://source.example")
            self.assertEqual(page.goto.call_count, 1)
            page.wait_for_timeout.assert_not_called()
        page = Mock()
        page.goto.return_value.status = 200
        page.content.return_value = "<html>Loading</html>"
        with self.assertRaisesRegex(RuntimeError, "no recognizable"):
            tp.fetch_scoreboard(page, "https://source.example", attempts=1)
        page.content.return_value = "<html>No games scheduled</html>"
        self.assertIn("No games", tp.fetch_scoreboard(page, "https://source.example"))

    def test_game_http_failure_is_not_awaiting_stats(self):
        page = Mock()
        page.goto.return_value.status = 406
        with self.assertRaises(tp.SourceAccessError):
            tp.process_game(page, tp.SPORT_CONFIGS[0], "https://source.example/game", tp.new_metrics())
        self.assertEqual(page.goto.call_count, 1)

    def test_other_date_scoreboard_is_not_complete_empty(self):
        with patch.object(tp, "fetch_scoreboard", return_value="games"), \
             patch.object(tp, "discover_games", return_value=([], {"links_seen": 4, "wrong_sport": 0, "wrong_date": 4, "non_ms": 0})):
            result = tp.process_sport_date(Mock(), tp.SPORT_CONFIGS[0], date(2026, 10, 26), 10)
        self.assertEqual(result.coverage, "failed")
        self.assertIn("only other dates", result.error)

    def test_caught_game_exception_records_partial(self):
        with patch.object(tp, "fetch_scoreboard", return_value="games"), \
             patch.object(tp, "discover_games", return_value=(["game"], {"links_seen": 1, "wrong_sport": 0, "wrong_date": 0, "non_ms": 0})), \
             patch.object(tp, "process_game", side_effect=RuntimeError("HTTP 406")), \
             patch.object(tp, "random_delay"):
            result = tp.process_sport_date(Mock(), tp.SPORT_CONFIGS[0], date(2026, 10, 26), 10)
        self.assertEqual(result.coverage, "partial")
        self.assertEqual(result.metrics["games_failed"], 1)

    BOYS = "https://www.maxpreps.com/ms/basketball/game/meridian-vs-raymond/12-1-2026/?c=b1"
    GIRLS = "https://www.maxpreps.com/ms/basketball/girls/game/meridian-vs-raymond/12-1-2026/?c=g1"
    GIRLS_SOCCER = "https://www.maxpreps.com/ms/soccer/girls/match/caledonia-vs-kosciusko/12-1-2026/?c=s1"

    def test_girls_scoreboards_use_the_girls_path(self):
        urls = {c.key: c.scoreboard_url("12/1/2026") for c in tp.SPORT_CONFIGS}
        base = "https://www.maxpreps.com/ms"
        self.assertEqual(urls["girls-basketball"], f"{base}/basketball/girls/scores/?date=12/1/2026")
        self.assertEqual(urls["girls-soccer"], f"{base}/soccer/girls/scores/?date=12/1/2026")
        self.assertEqual(urls["boys-basketball"], f"{base}/basketball/scores/?date=12/1/2026")
        self.assertEqual(urls["volleyball"], f"{base}/volleyball/scores/?date=12/1/2026")
        self.assertEqual(len(set(urls.values())), len(tp.SPORT_CONFIGS))

    def test_boys_and_girls_games_never_cross_over(self):
        html = f'<a href="{self.BOYS}"></a><a href="{self.GIRLS}"></a><a href="{self.GIRLS_SOCCER}"></a>'
        day = date(2026, 12, 1)
        for key, contest in [("boys-basketball", "b1"), ("girls-basketball", "g1"), ("girls-soccer", "s1")]:
            games, metrics = tp.discover_games(html, day, tp.SPORTS_BY_KEY[key])
            self.assertEqual([tp.contest_id(g) for g in games], [contest], key)
            self.assertEqual(metrics["wrong_sport"], 2)

    def test_boys_board_served_for_girls_is_a_failure(self):
        with patch.object(tp, "fetch_scoreboard", return_value=f'<a href="{self.BOYS}"></a>'), \
             patch.object(tp, "process_game") as process:
            result = tp.process_sport_date(Mock(), tp.SPORTS_BY_KEY["girls-basketball"], date(2026, 12, 1), 10)
        process.assert_not_called()
        self.assertEqual(result.coverage, "failed")
        self.assertIn("different sport or gender", result.error)

    def football_scan(self, requested, title, game_day):
        html = (f"<title>{title}</title>"
                f'"https://www.maxpreps.com/ms/football/game/a-vs-b/{game_day}/?c=f1"')
        with patch.object(tp, "fetch_scoreboard", return_value=html), \
             patch.object(tp, "process_game", return_value=[]), patch.object(tp, "random_delay"):
            return tp.process_sport_date(Mock(), tp.SPORTS_BY_KEY["football"], requested, 10)

    def test_day_without_games_is_complete_when_dates_are_honoured(self):
        title = "MS High School Football Scores | {} Results"
        played = self.football_scan(date(2026, 12, 3), title.format("12/3/2026"), "12-3-2026")
        empty = self.football_scan(date(2026, 12, 1), title.format("12/5/2026"), "12-5-2026")
        tp.confirm_empty_dates([played, empty])
        self.assertEqual([played.coverage, empty.coverage], ["complete", "complete"])

    def test_other_dates_stay_failed_without_proof(self):
        title = "MS High School Football Scores | 12/5/2026 Results"
        empty = self.football_scan(date(2026, 12, 1), title, "12-5-2026")
        tp.confirm_empty_dates([empty])
        self.assertEqual(empty.coverage, "failed")
        played = self.football_scan(date(2026, 12, 3), "", "12-3-2026")
        untitled = self.football_scan(date(2026, 12, 1), "Scores", "12-5-2026")
        tp.confirm_empty_dates([played, untitled])
        self.assertEqual(untitled.coverage, "failed")

    def test_refused_run_stops_asking_and_says_so(self):
        window = [date(2026, 12, d) for d in range(18, 22)]
        configs = [tp.SPORTS_BY_KEY[k] for k in ("football", "boys-basketball", "girls-basketball")]
        with patch.object(tp, "sync_playwright"), \
             patch.object(tp, "fetch_scoreboard", side_effect=tp.SourceAccessError("HTTP 403")) as fetch:
            _, results = tp.run_scrape(window, configs, False, False, 10, True, True)
        self.assertEqual(fetch.call_count, tp.MAX_CONSECUTIVE_REFUSALS)
        self.assertEqual(len(results), 12)
        self.assertEqual(tp.coverage_state(results), "failed")
        self.assertIn("Refused Access", tp.build_subject(False, [], window, results=results))
        self.assertIn("refused the scraper", tp.build_body([], window, results, 0))

    def test_refused_games_stop_and_all_count_as_failed(self):
        games = [f"game{i}" for i in range(10)]
        found = (games, {"links_seen": 10, "wrong_sport": 0, "wrong_date": 0, "non_ms": 0})
        with patch.object(tp, "fetch_scoreboard", return_value="games"), \
             patch.object(tp, "discover_games", return_value=found), \
             patch.object(tp, "process_game", side_effect=tp.SourceAccessError("HTTP 403")) as process, \
             patch.object(tp, "random_delay"):
            result = tp.process_sport_date(Mock(), tp.SPORT_CONFIGS[0], date(2026, 12, 4), 0)
        self.assertEqual(process.call_count, tp.MAX_CONSECUTIVE_REFUSALS)
        self.assertEqual(result.metrics["games_failed"], 10)
        self.assertEqual(result.coverage, "partial")


if __name__ == "__main__":
    unittest.main()
