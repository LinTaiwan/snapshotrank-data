"""當天最佳的測試（只用標準函式庫）：python3 -m unittest discover tests"""
import contextlib
import datetime as dt
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import collect  # noqa: E402

F = "iphone-free"


def ids(*apps, size=200):
    """一份榜：apps = {App ID: 名次}，其他名次用不同的 App 補滿"""
    want = dict(apps)
    return [str(next((a for a, r in want.items() if r == i), 900000 + i)) for i in range(1, size + 1)]


class BestOfDay(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = self.tmp.name
        self.log = ""

    def tearDown(self):
        self.tmp.cleanup()

    def run_at(self, at, charts, ok=100, fail=0):
        """charts：{(榜, 國): {App ID: 名次}}"""
        results = {}
        for (key, cc), ranks in charts.items():
            results.setdefault(key, {})[cc] = ids(*ranks.items())
        part = {"fetchedAt": at, "results": results, "stats": {"web_ok": ok, "web_fail": fail}}
        now = dt.datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) + dt.timedelta(seconds=60)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = collect.publish([part], self.out, 30, 0, now=now)
        self.log = buf.getvalue()
        return code

    def rank(self, day, app, key=F, cc="tw", root="days"):
        shard = collect.read_shard(os.path.join(self.out, root, day, "apps", f"{app % 256:02x}.txt"))
        return shard.get(str(app), {}).get(key, {}).get(cc)

    def meta(self, day):
        return next(d for d in json.loads(pathlib.Path(self.out, "manifest.json").read_text())["days"] if d["date"] == day)

    def best_days(self):
        root = os.path.join(self.out, "best")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    def snapshot(self):
        return {str(p): p.read_text() for p in pathlib.Path(self.out).rglob("*") if p.is_file()}

    def three_days(self):
        self.run_at("2026-01-01T02:00:00Z", {(F, "tw"): {7: 3}})
        self.run_at("2026-01-01T23:05:48Z", {(F, "tw"): {7: 40}})
        self.run_at("2026-01-02T02:00:00Z", {(F, "tw"): {7: 5}})
        self.run_at("2026-01-02T22:00:00Z", {(F, "tw"): {7: 50}})

    def test_latest_two_days_keep_last_then_best(self):
        self.three_days()
        self.assertEqual((self.rank("2026-01-01", 7), self.rank("2026-01-02", 7)), (40, 50))
        self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 60}})
        # 滿兩天的換成最佳；昨天、今天還是最後一筆
        self.assertEqual([self.rank(f"2026-01-0{d}", 7) for d in (1, 2, 3)], [3, 50, 60])
        self.assertEqual(self.best_days(), ["2026-01-02", "2026-01-03"])
        self.run_at("2026-01-04T00:12:00Z", {(F, "tw"): {7: 70}})
        self.assertEqual([self.rank(f"2026-01-0{d}", 7) for d in (1, 2, 3, 4)], [3, 5, 60, 70])

    def test_two_apps_can_share_a_best_rank(self):
        self.run_at("2026-01-01T02:00:00Z", {(F, "tw"): {7: 1, 8: 2}})
        self.run_at("2026-01-01T04:00:00Z", {(F, "tw"): {8: 1, 7: 2}})
        self.run_at("2026-01-02T02:00:00Z", {(F, "tw"): {}})
        self.run_at("2026-01-03T02:00:00Z", {(F, "tw"): {}})
        self.assertEqual((self.rank("2026-01-01", 7), self.rank("2026-01-01", 8)), (1, 1))

    def test_dropped_off_app_is_in_best_but_not_in_today(self):
        self.run_at("2026-01-01T02:00:00Z", {(F, "tw"): {7: 9}})
        self.run_at("2026-01-01T04:00:00Z", {(F, "tw"): {}})
        self.assertIsNone(self.rank("2026-01-01", 7))
        self.assertEqual(self.rank("2026-01-01", 7, root="best"), 9)

    def test_phones_are_told_one_run_later(self):
        self.three_days()
        self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 60}})
        self.assertEqual(self.meta("2026-01-01")["fetchedAt"], "2026-01-01T23:05:48Z")  # 換好檔，還沒通知
        self.run_at("2026-01-03T00:20:00Z", {(F, "tw"): {7: 60}})
        self.assertEqual(self.meta("2026-01-01")["fetchedAt"], "2026-01-01T23:05:48Z")  # 才 8 分鐘，快取可能還是舊的
        self.run_at("2026-01-03T02:12:00Z", {(F, "tw"): {7: 60}})
        self.assertEqual(self.meta("2026-01-01")["fetchedAt"], "2026-01-01T23:04:48Z")
        self.run_at("2026-01-03T04:12:00Z", {(F, "tw"): {7: 60}})
        self.assertEqual(self.meta("2026-01-01")["fetchedAt"], "2026-01-01T23:04:48Z")  # 只改一次
        self.assertEqual(self.meta("2026-01-02")["fetchedAt"], "2026-01-02T22:00:00Z")

    def test_moved_time_stays_on_the_same_day(self):
        self.run_at("2026-01-01T00:00:30Z", {(F, "tw"): {7: 3}})
        self.run_at("2026-01-02T02:00:00Z", {(F, "tw"): {7: 3}})
        self.run_at("2026-01-03T02:00:00Z", {(F, "tw"): {7: 3}})
        self.run_at("2026-01-03T04:00:00Z", {(F, "tw"): {7: 3}})
        self.assertEqual(self.meta("2026-01-01")["fetchedAt"], "2026-01-01T00:01:30Z")

    def test_missed_chart_keeps_earlier_result_and_best(self):
        self.run_at("2026-01-01T02:00:00Z", {(F, "tw"): {7: 3}, (F, "jp"): {7: 8}})
        self.run_at("2026-01-01T04:00:00Z", {(F, "tw"): {7: 30}})  # jp 這次沒抓到
        self.assertEqual(self.rank("2026-01-01", 7, cc="jp"), 8)
        self.assertEqual(self.rank("2026-01-01", 7, cc="jp", root="best"), 8)
        self.assertEqual(self.rank("2026-01-01", 7, root="best"), 3)

    def test_first_deploy_uses_what_is_already_published(self):
        with mock.patch.object(collect, "update_best"):  # 上線前：沒有 best/
            self.run_at("2026-01-01T02:00:00Z", {(F, "tw"): {7: 3}})
            self.run_at("2026-01-02T02:00:00Z", {(F, "tw"): {7: 4}})
        self.run_at("2026-01-02T04:00:00Z", {(F, "tw"): {7: 44}})
        self.assertEqual(self.rank("2026-01-02", 7, root="best"), 4)
        self.run_at("2026-01-03T02:00:00Z", {(F, "tw"): {7: 50}})
        self.run_at("2026-01-03T04:00:00Z", {(F, "tw"): {7: 50}})
        # 上線前的日子沒有最佳：保持原樣，也不叫手機重抓
        self.assertEqual((self.rank("2026-01-01", 7), self.meta("2026-01-01")["fetchedAt"]), (3, "2026-01-01T02:00:00Z"))
        self.assertNotIn("bestAt", self.meta("2026-01-01"))

    def test_missing_days_still_keep_two_latest_as_last(self):
        self.three_days()
        self.run_at("2026-01-06T02:00:00Z", {(F, "tw"): {7: 60}})  # 停了三天才恢復
        self.assertEqual([self.rank(d, 7) for d in ("2026-01-01", "2026-01-02", "2026-01-06")], [3, 50, 60])

    def test_failed_run_changes_nothing(self):
        self.three_days()
        before = self.snapshot()
        self.assertEqual(self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 1}}, ok=5, fail=95), 1)
        after = self.snapshot()
        self.assertEqual(before, after)

    def test_best_error_does_not_block_today(self):
        self.three_days()
        with mock.patch.object(collect, "merge_min", side_effect=OSError("disk full")):
            self.assertEqual(self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 60}}), 0)
        self.assertIn("::warning::", self.log)
        self.assertEqual([self.rank(f"2026-01-0{d}", 7) for d in (1, 2, 3)], [40, 50, 60])
        self.assertNotIn("bestAt", self.meta("2026-01-01"))
        self.run_at("2026-01-03T02:12:00Z", {(F, "tw"): {7: 61}})  # 下一次就補好了
        self.assertEqual([self.rank(f"2026-01-0{d}", 7) for d in (1, 2, 3)], [3, 50, 61])
        self.assertEqual(self.best_days(), ["2026-01-02", "2026-01-03"])

    def test_interrupted_swap_restores_the_day(self):
        self.three_days()
        real = os.replace
        with mock.patch.object(collect.os, "replace", side_effect=OSError("boom")):
            self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 60}})
        self.assertIs(os.replace, real)
        self.assertEqual(self.rank("2026-01-01", 7), 40)
        self.assertEqual(self.meta("2026-01-01")["shards"], 256)
        self.assertFalse([d for d in self.best_days() if d.startswith(".")])

    def test_damaged_best_never_loses_ranks(self):
        self.three_days()
        apps = os.path.join(self.out, "best", "2026-01-01", "apps")
        for n in range(0, 256, 2):
            pathlib.Path(apps, f"{n:02x}.txt").write_text("garbage\tx\n\n")
        self.run_at("2026-01-03T00:12:00Z", {(F, "tw"): {7: 60}})
        self.assertEqual(collect.count_entries(os.path.join(self.out, "days", "2026-01-01")) >= 200, True)
        self.assertEqual(self.rank("2026-01-01", 7), 3)

    def test_old_days_and_best_are_pruned(self):
        start = dt.date(2026, 1, 1)
        for i in range(34):
            self.run_at(f"{start + dt.timedelta(days=i)}T02:00:00Z", {(F, "tw"): {7: 10}})
        self.assertEqual(len(os.listdir(os.path.join(self.out, "days"))), 30)
        self.assertEqual(self.best_days(), ["2026-02-02", "2026-02-03"])


if __name__ == "__main__":
    unittest.main()
