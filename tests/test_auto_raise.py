"""基準精度の自動引き上げの試験。通信はしない。  実行: python -m unittest discover tests"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build


def chart(i):
    return (f"{i:040x}", "Standard", "Hard")


class AutoRaise(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = {k: getattr(build, k) for k in
                      ("OUT_DIR", "FOCUS_DIR", "PRACTICE_FILE", "RAISE_LOG", "RAISE_STATE")}
        build.OUT_DIR, build.FOCUS_DIR = root / "playlists", root / "focus"
        build.OUT_DIR.mkdir(), build.FOCUS_DIR.mkdir()
        build.PRACTICE_FILE = root / "practice.txt"
        build.RAISE_LOG, build.RAISE_STATE = root / "raises.md", root / "state.json"
        self.source("src", 100)
        self.config("p_a  src  94  4  beatleader  +1\n")
        self.state(100)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(build, k, v)
        self.tmp.cleanup()

    def source(self, name, n, folder=None, **extra):
        songs = [{"hash": chart(i)[0], "difficulties": [{"characteristic": "Standard", "name": "Hard", **extra}]}
                 for i in range(n)]
        ((folder or build.OUT_DIR) / f"{name}.bplist").write_text(json.dumps({"songs": songs}), encoding="utf-8")

    def config(self, text):
        build.PRACTICE_FILE.write_text("# 見出し\n" + text, encoding="utf-8")

    def state(self, total, **extra):
        build.RAISE_STATE.write_text(json.dumps({"p_a": {"total": total, **extra}}), encoding="utf-8")

    def scores(self, cleared, acc=94.5, site="beatleader"):
        return {site: {chart(i): acc for i in range(cleared)}}

    def thr(self):
        return build.raise_rows()["p_a"]

    def test_raises_at_80_percent(self):
        self.assertEqual(build.auto_raise(self.scores(80)), ["BL★4を95%に"])
        self.assertEqual(self.thr(), 95)
        self.assertIn("94% → 95%", build.RAISE_LOG.read_text(encoding="utf-8"))
        self.assertTrue(build.PRACTICE_FILE.read_text(encoding="utf-8").startswith("# 見出し\np_a  src  95  4"))

    def test_holds_below_80(self):
        self.assertEqual(build.auto_raise(self.scores(79)), [])
        self.assertEqual(self.thr(), 94)
        self.assertFalse(build.RAISE_LOG.exists())

    def test_exactly_threshold_is_not_cleared(self):
        self.assertEqual(build.auto_raise(self.scores(100, acc=94.0)), [])

    def test_one_step_only_then_waits(self):
        s = self.scores(100, acc=98.5)
        self.assertTrue(build.auto_raise(s))
        self.assertEqual(build.auto_raise(s), [])     # 直後の実行では続けて上げない
        self.assertEqual(self.thr(), 95)
        old = (datetime.now(build.JST) - timedelta(hours=21)).isoformat()
        self.state(100, raised_at=old)
        self.assertTrue(build.auto_raise(s))
        self.assertEqual(self.thr(), 96)

    def test_no_scores(self):
        self.assertEqual(build.auto_raise({}), [])
        self.assertEqual(build.auto_raise({"beatleader": {}}), [])

    def test_total_changed_waits_one_run(self):
        self.state(300)                               # 元リストが 300 → 100 に縮んだ
        self.assertEqual(build.auto_raise(self.scores(90)), [])
        self.assertTrue(build.auto_raise(self.scores(90)))

    def test_first_run_and_broken_state(self):
        build.RAISE_STATE.unlink()
        self.assertEqual(build.auto_raise(self.scores(90)), [])
        build.RAISE_STATE.write_text("{", encoding="utf-8")
        self.assertEqual(build.auto_raise(self.scores(90)), [])

    def test_missing_source(self):
        self.config("p_a  src,none  94  4  beatleader  +1\n")
        self.assertEqual(build.auto_raise(self.scores(100)), [])

    def test_broken_accuracy(self):
        self.assertEqual(build.auto_raise(self.scores(100, acc=9450.0)), [])

    def test_few_broken_records_count_as_uncleared(self):
        s = self.scores(80)                           # ちょうど8割
        keys = list(s["beatleader"])
        s["beatleader"][keys[0]] = 130.0              # 1件だけ壊れている → 未クリア扱いで79/100
        self.assertEqual(build.auto_raise(s), [])
        s = self.scores(81)
        s["beatleader"][keys[0]] = 130.0              # 除いても80/100
        self.assertEqual(build.auto_raise(s), ["BL★4を95%に"])

    def test_cap(self):
        self.config("p_a  src  99  4  beatleader  +1\n")
        self.assertEqual(build.auto_raise(self.scores(100, acc=99.9)), [])

    def test_rows_without_mark_are_untouched(self):
        self.config("p_a  src  80  6  beatleader\n")
        self.assertEqual(build.auto_raise(self.scores(100)), [])

    def test_followers(self):
        self.source("foc", 100, build.FOCUS_DIR)
        self.source("rec", 100, build.FOCUS_DIR, _thr=94)
        self.config("p_a  src  94  4  beatleader  +1\n"
                    "p_f  foc  =p_a  4重点  beatleader\n"
                    "p_r  rec  auto  推薦  beatleader\n")
        s = self.scores(80)
        floors = build.star_floors("beatleader")
        self.assertEqual(len(build.select_songs("p_r", ["rec"], None, "beatleader", s, floors)[0]), 20)
        build.auto_raise(s)
        self.assertEqual({r[0]: r[2] for r in build.read_practice()}, {"p_a": 95, "p_f": 95, "p_r": None})
        floors = build.star_floors("beatleader")
        self.assertEqual(len(build.select_songs("p_r", ["rec"], None, "beatleader", s, floors)[0]), 100)


if __name__ == "__main__":
    unittest.main()
