"""Offline checks: python -B -m unittest test_nodebench"""
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import engine
import nodes
import store
from engine import Engine, Item

CFG = dict(url="https://a.com", keyword="", network="", filter="", mode="full", scope="all", reuse_minutes=30,
           timeout=5, retry_timeout=7, browser_timeout=15, workers=4, tcp_workers=100, browsers=1, workdir=".")


def item(n, **row):
    return Item({"n": n}, dict(id=f"c{n}", node_key=f"k{n}", name=str(n), address=f"h{n}", port=1,
                               state="", reason=None, **row))


def days(pattern, step=1):
    """'1' worked, '0' failed; the last character is the most recent tested day."""
    start = date(2026, 1, 1)
    return {(start + timedelta(k * step)).isoformat(): c == "1" for k, c in enumerate(pattern)}


class Grades(unittest.TestCase):
    def level(self, *args):
        result = store.grade(days(*args))
        return result and result["level"]

    def test_levels(self):
        self.assertIsNone(self.level("000"))
        self.assertEqual(self.level("1"), "新节点")
        self.assertEqual(self.level("1111"), "观察中")
        self.assertEqual(self.level("11111111", 2), "长期稳定")
        self.assertEqual(self.level("1111111", 3), "观察中")   # long span, too few days
        self.assertEqual(self.level("11111111"), "观察中")      # enough days, short span
        self.assertEqual(self.level("1111111100", 2), "已衰退")
        self.assertEqual(self.level("1000"), "已衰退")


class Store(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.folder.name) / "t.db")

    def tearDown(self):
        self.db.close()
        self.folder.cleanup()

    def add(self, n, state, stamp, cfg=CFG):
        store.record_nodes(self.db, [(f"c{n}", f"k{n}", str(n), f"h{n}", 1, "link", {"n": n})])
        store.record_results(self.db, cfg, [dict(id=f"c{n}", node_key=f"k{n}", state=state, tested_at=stamp, quick=100,
                                                  confirmed=state == "可用")])

    def test_reuse(self):
        now = time.time()
        self.add(1, "可用", now - 60)
        self.add(2, "不通", now - 60)
        self.add(3, "可用", now - 31 * 60)
        self.add(4, "快测通过", now - 60)
        self.assertEqual(set(store.fresh_results(self.db, CFG)), {"c1", "c2"})
        self.assertEqual(set(store.fresh_results(self.db, {**CFG, "mode": "quick"})), {"c1", "c2", "c4"})
        for change in (dict(url="https://b.com"), dict(network="x"), dict(keyword="x"), dict(reuse_minutes=0)):
            self.assertEqual(store.fresh_results(self.db, {**CFG, **change}), {})

    def test_stable_is_kept_and_same_day_counts_once(self):
        now = time.time()
        for k in range(8):
            self.add(1, "可用", now - k * 2 * 86400)
        for _ in range(20):
            self.add(2, "可用", now)
        found = {x["node_key"]: x for x in store.tracked(self.db)}
        self.assertEqual((found["k1"]["level"], found["k1"]["favorite"]), ("长期稳定", True))
        self.assertEqual((found["k2"]["good_days"], found["k2"]["favorite"]), (1, False))
        self.assertEqual([r["config_key"] for r in store.stored_nodes(self.db, {"k1"})], ["c1"])
        self.assertEqual(len(store.stored_nodes(self.db, {"k1", "k2"})), 2)
        store.set_favorite(self.db, "k1", -1)  # an explicit removal is respected
        self.assertFalse({x["node_key"]: x for x in store.tracked(self.db)}["k1"]["favorite"])

    def test_stored_nodes_prefers_the_configuration_that_worked_last(self):
        now = time.time()
        for n, state, stamp in ((1, "可用", now - 50), (2, "可用", now - 90), (3, "不通", now)):
            store.record_nodes(self.db, [(f"c{n}", "same", str(n), "h", 1, "link", {"n": n})])
            store.record_results(self.db, CFG, [dict(id=f"c{n}", node_key="same", state=state, tested_at=stamp)])
        self.assertEqual([r["config_key"] for r in store.stored_nodes(self.db, {"same"})], ["c1"])

    def test_proven_nodes_are_retried_after_they_went_down(self):
        now = time.time()
        for n, pattern in ((1, "111000"), (2, "100000")):
            for k, c in enumerate(pattern):
                self.add(n, "可用" if c == "1" else "不通", now - (len(pattern) - k) * 86400)
        self.assertEqual({x["level"] for x in store.tracked(self.db)}, {"已衰退"})
        self.assertEqual(store.candidates(self.db), (set(), {"k1"}))

    def test_node_missing_from_the_subscription_is_tested_and_marked(self):
        self.add(1, "可用", time.time() - 86400)
        eng = Engine({**CFG, "reuse_minutes": 0}, lambda payload: None)
        with mock.patch.object(engine, "snapshot", lambda: []), mock.patch.object(store, "subscriptions", lambda *a: {}):
            items = eng.load(self.db)
        self.assertEqual([(i.row["id"], i.row["saved"]) for i in items], [("c1", True)])
        self.assertEqual(eng.info["saved"], 1)

    def test_subscription_names_survive_removal(self):
        path = Path(self.folder.name) / "v2rayn.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE SubItem(id, remarks)")
        db.execute("INSERT INTO SubItem VALUES('a', 'A'), ('b', 'B')")
        db.commit()
        db.close()
        node = dict(configtype=5, address="h", port=1, id="u")
        source = [dict(node, subid="a"), dict(node, subid="b"), dict(node, address="i", subid="")]
        first, second = nodes.identity(source[0]), nodes.identity(source[2])
        with mock.patch.object(store, "DATABASE", path):
            store.record_groups(self.db, source)
            store.record_groups(self.db, [])
        self.assertEqual(store.groups(self.db), {first: "A、B", second: "手动添加"})

    def test_uncertain_results_do_not_count(self):
        now = time.time()
        self.add(1, "可用", now - 86400)
        self.add(1, "待复核", now)
        self.assertEqual(store.tracked(self.db)[0]["tested_days"], 1)


class Rounds(unittest.TestCase):
    def run_engine(self, items, latency, quick, online=True):
        """latency(n, timeout) and quick(n, timeout) stand in for the network."""
        eng = Engine({**CFG, "mode": "quick"}, lambda payload: None)
        eng.guard.check = lambda: online
        eng.guard.probe()
        eng.curl_pool = engine.ThreadPoolExecutor(4)
        order, lock = [], threading.Lock()

        def fake_connect(address, port, timeout):
            value = latency(int(address[1:]), timeout)
            if value is None:
                raise TimeoutError
            return value

        class FakeCore:
            def __init__(self, outs, workdir):
                self.ports = [o["n"] for o in outs]
                with lock:
                    order.append(self.ports)
            def release(self): pass

        def fake_curl(port, cfg, timeout):
            return (0, 200, 10, cfg["url"]) if quick(port, timeout) else (28, None, None, "")
        with mock.patch.object(engine, "connect_ms", fake_connect), mock.patch.object(engine, "Core", FakeCore), \
                mock.patch.object(engine, "curl", fake_curl), mock.patch.object(engine, "ACTIVE_CORES", 1):
            eng.run_round(items, 1, 5)
            retry, eng.retry = eng.retry, []
            eng.run_round(retry, 2, 7)
        return eng, order, retry

    def test_fastest_25_of_each_50_go_first(self):
        _, order, _ = self.run_engine([item(n) for n in range(50)], lambda n, t: 100 - n, lambda n, t: True)
        self.assertEqual(order, [list(range(49, 24, -1)), list(range(24, -1, -1))])

    def test_second_round_rescues_slow_nodes_and_rejects_dead_ones(self):
        items = [item(n) for n in range(4)]
        # 0 fine; 1 slow entry; 2 slow proxy; 3 dead
        eng, order, retry = self.run_engine(items, lambda n, t: None if n == 3 or (n == 1 and t < 7) else 5,
                                            lambda n, t: n != 2 or t >= 7)
        self.assertEqual([i.row["state"] for i in items], ["快测通过", "快测通过", "快测通过", "不通"])
        self.assertEqual({i.row["name"] for i in retry}, {"1", "2", "3"})
        self.assertEqual(len(eng.finished), 4)
        self.assertEqual((eng.info["tcp_done"], eng.info["tcp_total"]), (7, 7))
        self.assertEqual((eng.info["round_done"], eng.info["round_total"]), (3, 3))
        self.assertNotIn(3, sum(order, []))  # a dead entry never starts a core

    def test_udp_nodes_skip_the_entry_test_and_cores_are_not_mixed(self):
        items = [item(n) for n in range(4)]
        for i in items[2:]:
            i.out["type"], i.udp = "hysteria2", True
        measured = []
        _, order, _ = self.run_engine(items, lambda n, t: measured.append(n) or 5, lambda n, t: True)
        self.assertEqual((sorted(measured), sorted(map(sorted, order))), ([0, 1], [[0, 1], [2, 3]]))
        self.assertEqual({i.row["state"] for i in items}, {"快测通过"})

    def test_offline_failures_are_not_recorded(self):
        items = [item(1)]
        eng, _, _ = self.run_engine(items, lambda n, t: None, lambda n, t: True, online=False)
        self.assertEqual((items[0].row["state"], eng.finished), ("网络中断", []))


class Curl(unittest.TestCase):
    def test_large_page_that_is_still_loading_is_not_a_timeout(self):
        for output, expected in (("200 5.0 https://a.com/", 0), ("301 5.0 https://a.com/", 28), ("000 5.0 https://a.com/", 28)):
            with mock.patch.object(engine.subprocess, "run", return_value=mock.Mock(returncode=28, stdout=output)):
                self.assertEqual(engine.curl(1, CFG, 5)[0], expected)


class Recheck(unittest.TestCase):
    """A green light needs a second page load on a fresh core, and a node v2rayN can run."""

    def confirm(self, second="可用", code=0, out=None, dns_problem=None):
        eng = Engine(CFG, lambda payload: None)
        eng.guard.probe = lambda: True
        eng.guard.last_good = time.time() + 60
        eng.dns_problem = dns_problem
        node = item(1, ms=900)
        node.out = out or {"protocol": "vless"}
        core = mock.Mock(ports=[1])
        result = dict(state=second, ms=1200, reason=None if second == "可用" else "x")
        with mock.patch.object(engine, "Core", return_value=core), mock.patch("browser.render", return_value=result), \
                mock.patch.object(engine, "curl", return_value=(code, 200, 10, "")):
            eng.confirm(node)
        core.release.assert_called()
        return node.row

    def test_states(self):
        good = self.confirm()
        self.assertEqual((good["state"], good["confirmed"], good["ms"]), ("可用", True, 1200))
        self.assertEqual(self.confirm(second="待复核")["state"], "不稳定")
        self.assertEqual(self.confirm(code=28)["state"], "不稳定")
        anytls = {"type": "anytls"}
        self.assertEqual(self.confirm(out=anytls, dns_problem="旧格式")["state"], "v2rayN 用不了")
        self.assertEqual(self.confirm(out=anytls)["state"], "可用")

    def refused(self, http=200, status=200, control="可用"):
        """The target refuses the browser; return the row after the recheck, or after the first try."""
        eng = Engine(CFG, lambda payload: None)
        eng.guard.probe = lambda: True
        eng.guard.last_good = time.time() + 60
        node = item(1, http=http)
        node.out = {"protocol": "vless"}
        opened = []

        def render(proxy, cfg):
            opened.append(cfg["url"])
            return dict(state="待复核", reason="x", refused=True) if cfg["url"] == CFG["url"] else dict(
                state=control, reason="y", ms=5)
        with mock.patch.object(engine, "Core", return_value=mock.Mock(ports=[1])), \
                mock.patch("browser.render", render), \
                mock.patch.object(engine, "curl", return_value=(0, status, 10, CFG["url"])):
            eng.browse(node, 1, mock.Mock())
            if eng.recheck.qsize():
                eng.confirm(node)
        return node.row, opened

    def test_site_that_refuses_browsers(self):
        row, opened = self.refused()
        self.assertEqual((row["state"], opened), ("能连通", [CFG["url"], engine.CONTROL_PAGE]))
        self.assertEqual(self.refused(http=403)[0]["state"], "待复核")
        self.assertEqual(self.refused(status=403)[0]["state"], "待复核")
        self.assertEqual(self.refused(control="待复核")[0]["state"], "待复核")

    def test_first_success_is_not_green_yet(self):
        eng = Engine(CFG, lambda payload: None)
        node = item(1)
        with mock.patch("browser.render", return_value=dict(state="可用", ms=5)):
            eng.browse(node, 1, mock.Mock())
        self.assertEqual((node.row["state"], eng.finished, eng.recheck.qsize()), ("等待复验", [], 1))


if __name__ == "__main__":
    unittest.main()
