"""Offline checks: python -B -m unittest test_app"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


def row(n, state, **more):
    return dict(id=f"c{n}", node_key=f"k{n}", state=state, **more)


class Previous(unittest.TestCase):
    def setUp(self):
        self.state = app.State()
        self.state.cfg, self.state.info = dict(url="https://a.com"), dict(stage="完成", started=1, finished=2)
        self.state.merge([row(1, "可用", confirmed=True), row(2, "不通"), row(3, "能连通")])

    def test_good_rows_stay_as_old_when_a_new_run_starts(self):
        self.state.clear()
        before = self.state.previous
        self.assertEqual(([r["id"] for r in before["rows"]], before["url"], before["time"]), (["c1", "c3"], "https://a.com", 2))
        self.assertTrue(all(r["old"] for r in before["rows"]))
        self.assertEqual(self.state.rows, {})
        self.state.merge([row(2, "不通")])
        self.state.clear()  # nothing good this time: keep what was known
        self.assertIs(self.state.previous, before)

    def test_old_defaults_are_not_carried_over(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(app, "RESULT_FILE", Path(folder) / "last-run.json"):
            for version, expected in ((4, 40), (app.APP_VERSION, 15)):
                self.state.cfg["browser_timeout"] = 15
                with mock.patch.object(app, "APP_VERSION", version):
                    self.state.save()
                restored = app.State()
                restored.restore()
                self.assertEqual(restored.cfg["browser_timeout"], expected)

    def test_restored_rows_are_old_until_tested_again(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(app, "RESULT_FILE", Path(folder) / "last-run.json"):
            self.state.save()
            restored = app.State()
            restored.restore()
        self.assertEqual({r["state"] for r in restored.rows.values()}, {"可用", "不通", "能连通"})
        self.assertTrue(all(r["old"] for r in restored.rows.values()))
        restored.merge([row(1, "可用")])
        self.assertNotIn("old", restored.rows["c1"])


class Quit(unittest.TestCase):
    def test_only_when_unused(self):
        def quits(job=None, idle=app.IDLE_EXIT + 1, daily=False):
            state = app.State()
            state.job, state.last_request = job, 1000
            with mock.patch.object(app, "state", state), mock.patch.object(app.store, "open_store"), \
                    mock.patch.object(app.store, "get_meta", return_value=daily):
                return app.may_quit(1000 + idle)
        self.assertTrue(quits())
        self.assertFalse(quits(job=object()))
        self.assertFalse(quits(idle=5))
        self.assertFalse(quits(daily=True))


if __name__ == "__main__":
    unittest.main()
