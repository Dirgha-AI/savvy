"""Scheduler tests: cron parsing, next-run math, store, receipts, refusal paths, CLI."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.schedule_cli import main as schedule_cli  # noqa: E402
from savvy.scheduler import (  # noqa: E402
    CronError, ScheduleExists, ScheduleError, ScheduleNotFound, ScheduleRefused,
    ScheduleStore, ScheduleStoreError, Scheduler, matches, next_after, parse_cron,
)


def utc(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)


def ms(moment):
    return int(moment.timestamp() * 1000)


class CronTests(unittest.TestCase):
    def test_wildcard_and_lists_ranges_steps_names(self):
        every = parse_cron("* * * * *")
        self.assertEqual((every.minutes[0], every.minutes[-1]), (0, 59))
        self.assertTrue(matches(every, utc(2026, 12, 30, 13, 7)))
        expr = parse_cron("*/15 9-17 * jan,dec mon-fri")
        self.assertEqual(expr.minutes, (0, 15, 30, 45))
        self.assertEqual(expr.hours, tuple(range(9, 18)))
        self.assertEqual(expr.months, frozenset({1, 12}))
        self.assertEqual(expr.weekdays, frozenset({1, 2, 3, 4, 5}))
        self.assertTrue(matches(expr, utc(2026, 12, 30, 9, 15)))
        self.assertFalse(matches(expr, utc(2026, 12, 30, 9, 20)))
        self.assertIn(0, parse_cron("0 0 * * 7").weekdays)
        self.assertTrue(matches(parse_cron("0 0 * * 0"), utc(2027, 1, 3, 0, 0)))
        self.assertEqual(parse_cron("0 0 * * 5-7").weekdays, frozenset({0, 5, 6}))
        self.assertEqual(parse_cron("0 0 * * mon-sun").weekdays, frozenset({0, 1, 2, 3, 4, 5, 6}))

    def test_day_fields_combine_with_or_when_both_restricted(self):
        expr = parse_cron("0 0 1 * 1")
        self.assertTrue(matches(expr, utc(2026, 12, 1, 0, 0)))
        self.assertTrue(matches(expr, utc(2026, 12, 7, 0, 0)))
        self.assertFalse(matches(expr, utc(2026, 12, 8, 0, 0)))

    def test_invalid_expressions_fail_closed(self):
        for bad in ("", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
                    "* * * 13 *", "* * * * 8", "5-1 * * * *", "*/0 * * * *", "abc * * * *",
                    "1,,2 * * * *", None):
            with self.subTest(bad=bad), self.assertRaises(CronError):
                parse_cron(bad)

    def test_next_after_rollovers(self):
        expr = parse_cron("*/5 * * * *")
        self.assertEqual(next_after(expr, utc(2026, 12, 30, 9, 0)), utc(2026, 12, 30, 9, 5))
        self.assertEqual(next_after(expr, utc(2026, 12, 30, 9, 4, 59)), utc(2026, 12, 30, 9, 5))
        yearly = parse_cron("30 23 31 12 *")
        self.assertEqual(next_after(yearly, utc(2026, 12, 31, 23, 30)), utc(2027, 12, 31, 23, 30))
        self.assertEqual(next_after(parse_cron("0 0 29 2 *"), utc(2026, 3, 1)), utc(2028, 2, 29))
        self.assertEqual(next_after(parse_cron("0 12 * * *"), datetime(2026, 12, 30, 12, 0)),
                         utc(2026, 12, 31, 12, 0))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "schedules.json"
        self.scheduler = Scheduler(ScheduleStore(self.path))

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_round_trip_private_and_corrupt_fails_closed(self):
        self.assertEqual(self.scheduler.list(), [])
        created = self.scheduler.add("nightly", "0 2 * * *", "open settings",
                                     now_ms=ms(utc(2026, 12, 30, 1)))
        self.assertEqual(created.next_run_ms, ms(utc(2026, 12, 30, 2)))
        reloaded = Scheduler(ScheduleStore(self.path)).list()
        self.assertEqual([s.instruction for s in reloaded], ["open settings"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ScheduleStoreError):
            ScheduleStore(self.path).load()
        self.path.write_text(json.dumps({"version": 99, "schedules": []}), encoding="utf-8")
        with self.assertRaises(ScheduleStoreError):
            ScheduleStore(self.path).load()

    def test_duplicate_bad_inputs_remove_unknown(self):
        self.scheduler.add("nightly", "0 2 * * *", "open settings", now_ms=0)
        with self.assertRaises(ScheduleExists):
            self.scheduler.add("nightly", "0 3 * * *", "other", now_ms=0)
        with self.assertRaises(ScheduleError):
            self.scheduler.add("../escape", "0 2 * * *", "x", now_ms=0)
        with self.assertRaises(CronError):
            self.scheduler.add("ok", "not a cron", "x", now_ms=0)
        with self.assertRaises(ScheduleNotFound):
            self.scheduler.remove("ghost")
        fresh = Scheduler(ScheduleStore(Path(self.tmp.name) / "fresh.json"))
        for bad in ("type password hunter2", "   ", "x" * 2001):
            with self.subTest(bad=bad[:20]), self.assertRaises(ScheduleRefused):
                fresh.add("ok", "0 2 * * *", bad, now_ms=0)
        self.assertEqual(fresh.list(), [])


class TickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ScheduleStore(Path(self.tmp.name) / "schedules.json")
        self.receipts_path = Path(self.tmp.name) / "receipts.jsonl"
        self.scheduler = Scheduler(self.store, receipts=ReceiptLog(self.receipts_path))
        self.scheduler.add("morning", "0 9 * * *", "open mail", now_ms=ms(utc(2026, 12, 30, 8)))
        self.scheduler.add("evening", "0 18 * * *", "close mail", now_ms=ms(utc(2026, 12, 30, 8)))
        self.nine = ms(utc(2026, 12, 30, 9, 0))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_reports_due_without_mutating(self):
        result = self.scheduler.tick(self.nine)
        self.assertEqual([f.schedule_id for f in result.fired], ["morning"])
        self.assertEqual(result.fired[0].outcome, "dry_run")
        self.assertFalse(self.receipts_path.exists())
        self.assertEqual(next(s for s in Scheduler(self.store).list()
                              if s.schedule_id == "morning").run_count, 0)

    def test_runner_executes_once_advances_and_receipts(self):
        seen = []
        result = self.scheduler.tick(self.nine, run=lambda s: seen.append(s.schedule_id))
        self.assertEqual(seen, ["morning"])
        self.assertEqual(result.fired[0].next_run_ms, ms(utc(2026, 12, 31, 9, 0)))
        updated = next(s for s in self.scheduler.list() if s.schedule_id == "morning")
        self.assertEqual((updated.run_count, updated.last_run_ms), (1, self.nine))
        ok, reason = verify(self.receipts_path)
        self.assertTrue(ok, reason)
        raw = self.receipts_path.read_text(encoding="utf-8")
        self.assertNotIn("open mail", raw)
        record = json.loads(raw.splitlines()[0])
        self.assertEqual((record["kind"], record["payload"]["outcome"]), ("schedule.fire", "ok"))
        again = self.scheduler.tick(self.nine, run=lambda s: seen.append(s.schedule_id))
        self.assertEqual(again.fired, ())
        self.assertEqual(seen, ["morning"])

    def test_failed_runner_is_receipted_and_still_advances(self):
        def boom(_schedule):
            exc = RuntimeError("task refused")
            exc.code = "gate_blocked"
            raise exc

        result = self.scheduler.tick(self.nine, run=boom)
        self.assertEqual((result.fired[0].outcome, result.fired[0].error_code),
                         ("error", "gate_blocked"))
        updated = next(s for s in self.scheduler.list() if s.schedule_id == "morning")
        self.assertEqual(updated.next_run_ms, ms(utc(2026, 12, 31, 9, 0)))
        record = json.loads(self.receipts_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["payload"]["error_code"], "gate_blocked")

    def test_disabled_schedule_never_fires(self):
        schedules = self.store.load()
        schedules[0] = type(schedules[0])(**{**schedules[0].to_dict(), "enabled": False})
        self.store.save(schedules)
        self.assertEqual(self.scheduler.tick(self.nine).fired, ())


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_home = os.environ.get("SAVVY_HOME")
        os.environ["SAVVY_HOME"] = self.tmp.name

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("SAVVY_HOME", None)
        else:
            os.environ["SAVVY_HOME"] = self.prev_home
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = schedule_cli(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_add_list_tick_remove_round_trip(self):
        code, out, _ = self.run_cli("add", "daily", "0 9 * * *", "--instruction", "open mail",
                                    "--now", "2026-12-30T08:00:00Z", "--json")
        self.assertEqual((code, json.loads(out)["schedule"]["next_run_ms"]),
                         (0, ms(utc(2026, 12, 30, 9))))
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(len(json.loads(out)["schedules"]), 1)
        code, out, _ = self.run_cli("tick", "--now", "2026-12-30T09:00:00Z", "--json")
        payload = json.loads(out)
        self.assertEqual((code, payload["dry_run"], payload["due"][0]["schedule_id"]),
                         (0, True, "daily"))
        code, out, _ = self.run_cli("remove", "daily", "--json")
        self.assertEqual(json.loads(out)["removed"]["schedule_id"], "daily")
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(json.loads(out)["schedules"], [])

    def test_invalid_cron_returns_one_and_writes_nothing(self):
        code, out, err = self.run_cli("add", "bad", "not a cron", "--instruction", "x")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("invalid_cron", err)
        self.assertFalse((Path(self.tmp.name) / "schedules.json").exists())


if __name__ == "__main__":
    unittest.main()
