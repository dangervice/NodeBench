"""Persistent results and long-lived node tracking."""
import json
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import date

from nodes import DATABASE, HERE, ROOT, identity, snapshot, subscriptions

DB_FILE = HERE / "nodebench.db"
KEEP_DAYS = 90
GOOD = ("可用",)  # Opened in a browser twice; a quick pass alone proves nothing.
BAD = ("不通",)

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes(
  config_key TEXT PRIMARY KEY, node_key TEXT NOT NULL, name TEXT, address TEXT, port INTEGER,
  link TEXT, outbound TEXT, first_seen REAL, last_seen REAL);
CREATE INDEX IF NOT EXISTS nodes_key ON nodes(node_key);
CREATE TABLE IF NOT EXISTS seen(node_key TEXT PRIMARY KEY, first_seen REAL);
CREATE TABLE IF NOT EXISTS groups(node_key TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS favorites(node_key TEXT PRIMARY KEY, state INTEGER, changed REAL);
CREATE TABLE IF NOT EXISTS results(
  config_key TEXT, node_key TEXT, target TEXT, keyword TEXT, network TEXT, ts REAL, day TEXT,
  state TEXT, reason TEXT, tcp_ms REAL, quick INTEGER, ms INTEGER, row TEXT);
CREATE INDEX IF NOT EXISTS results_cache ON results(target, keyword, network, ts);
CREATE INDEX IF NOT EXISTS results_node ON results(node_key, day);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def connect(path=None):
    db = sqlite3.connect(path or DB_FILE, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_meta(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))


def prune(db):
    limit = time.time() - KEEP_DAYS * 86400
    with db:
        db.execute("DELETE FROM results WHERE ts<?", (limit,))
        db.execute("""DELETE FROM nodes WHERE last_seen<? AND node_key NOT IN
                      (SELECT node_key FROM favorites WHERE state=1)""", (limit,))


def import_backups(db):
    """Use v2rayN database backups once, to learn when a node was first seen and which subscription it came from."""
    done = set(get_meta(db, "backups_read", []))
    for path in sorted((ROOT / "guiConfigs/backups").glob("*.db"), key=lambda p: -p.stat().st_mtime):  # newest first
        if path.name in done:
            continue
        try:
            source = snapshot(path)
            keys, groups = {identity(n) for n in source}, subscriptions(source, path)
        except (sqlite3.Error, KeyError):
            continue
        stamp = path.stat().st_mtime
        with db:
            db.executemany("""INSERT INTO seen VALUES(?,?) ON CONFLICT(node_key)
                DO UPDATE SET first_seen=min(first_seen, excluded.first_seen)""", [(k, stamp) for k in keys])
            db.executemany("INSERT OR IGNORE INTO groups VALUES(?,?)", groups.items())
        done.add(path.name)
        set_meta(db, "backups_read", sorted(done))


def record_groups(db, source):
    """Remember where every node comes from, so it is still known after the subscription drops the node."""
    with db:
        db.executemany("INSERT OR REPLACE INTO groups VALUES(?,?)", subscriptions(source, DATABASE).items())


def groups(db):
    return dict(db.execute("SELECT node_key, name FROM groups").fetchall())


def record_nodes(db, entries):
    """entries: (config_key, node_key, name, address, port, link, outbound)"""
    now = time.time()
    with db:
        db.executemany("""INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(config_key) DO UPDATE SET
            name=excluded.name, link=excluded.link, last_seen=excluded.last_seen""",
            [(*e[:6], json.dumps(e[6]), now, now) for e in entries])
        db.executemany("INSERT OR IGNORE INTO seen VALUES(?,?)", [(e[1], now) for e in entries])


def record_results(db, cfg, finished):
    if not finished:
        return
    values = []
    for row in finished:
        stamp = row["tested_at"]
        values.append((row["id"], row["node_key"], cfg["url"], cfg["keyword"], cfg["network"], stamp,
                       date.fromtimestamp(stamp).isoformat(), row["state"], row.get("reason"),
                       row.get("tcp_ms"), row.get("quick"), row.get("ms"), json.dumps(row, ensure_ascii=False)))
    with db:
        db.executemany("INSERT INTO results VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", values)


def fresh_results(db, cfg, now=None):
    """Latest reusable row per exact configuration for the same target, keyword and network."""
    if cfg["reuse_minutes"] <= 0:
        return {}
    since = (now or time.time()) - cfg["reuse_minutes"] * 60
    found = {}
    for r in db.execute("""SELECT config_key, state, row FROM results WHERE target=? AND keyword=? AND network=?
                           AND ts>=? ORDER BY ts""", (cfg["url"], cfg["keyword"], cfg["network"], since)):
        found[r["config_key"]] = r
    # Only rechecked successes and clear failures are reused; anything in between deserves a new test.
    rows = {k: json.loads(r["row"]) for k, r in found.items()}
    return {k: row for k, row in rows.items() if row["state"] == "不通" or row.get("confirmed")
            or cfg["mode"] == "quick" and row["state"] == "快测通过"}


def grade(days, today=None):
    """days: {iso day: True/False}. A day counts once however many tests ran on it."""
    order = sorted(days)
    good = [d for d in order if days[d]]
    if not good:
        return None
    span = (date.fromisoformat(good[-1]) - date.fromisoformat(good[0])).days
    rate = len(good) / len(order)
    failing = len(order) - 1 - order.index(good[-1])  # tested days since it last worked
    if failing >= 3 or (failing >= 2 and span >= 3):
        level = "已衰退"
    elif span >= 14 and len(order) >= 8 and rate >= .85:
        level = "长期稳定"
    elif span >= 3 and len(good) >= 3 and rate >= .5:
        level = "观察中"
    else:
        level = "新节点"
    return dict(level=level, span=span, rate=round(rate, 3), good_days=len(good), tested_days=len(order))


def set_favorite(db, node_key, state):
    with db:
        db.execute("INSERT OR REPLACE INTO favorites VALUES(?,?,?)", (node_key, state, time.time()))


def tracked(db):
    """Every node that ever worked, graded by its daily history. Stable ones are kept automatically."""
    marks = ",".join("?" * len(GOOD + BAD))
    working = "SELECT DISTINCT node_key FROM results WHERE state IN (%s)" % ",".join("?" * len(GOOD))
    history, speed = defaultdict(dict), defaultdict(list)
    for r in db.execute(f"""SELECT node_key, day, max(state IN ({','.join('?' * len(GOOD))})) good,
            avg(CASE WHEN state IN ({','.join('?' * len(GOOD))}) THEN quick END) quick
            FROM results WHERE state IN ({marks}) AND node_key IN ({working})
            GROUP BY node_key, day""", (*GOOD, *GOOD, *GOOD, *BAD, *GOOD)):
        history[r["node_key"]][r["day"]] = bool(r["good"])
        if r["quick"] is not None:
            speed[r["node_key"]].append(r["quick"])
    favorites = {r["node_key"]: r["state"] for r in db.execute("SELECT node_key, state FROM favorites")}
    seen = {r["node_key"]: r["first_seen"] for r in db.execute("SELECT * FROM seen")}
    info = {}
    for r in db.execute("SELECT * FROM nodes ORDER BY last_seen"):
        if r["node_key"] in history or favorites.get(r["node_key"]) == 1:
            info[r["node_key"]] = r
    # Prefer the exact configuration that worked most recently.
    for r in db.execute(f"""SELECT n.*, max(r.ts) FROM results r JOIN nodes n USING(config_key)
            WHERE r.state IN ({','.join('?' * len(GOOD))}) GROUP BY r.node_key""", GOOD):
        info[r["node_key"]] = r
    servers = defaultdict(set)
    for key, r in info.items():
        servers[r["address"]].add(key)
    result = []
    for key, r in info.items():
        days = history.get(key, {})
        rank = grade(days) or dict(level="未验证", span=0, rate=0, good_days=0, tested_days=len(days))
        if rank["level"] == "长期稳定" and key not in favorites:
            set_favorite(db, key, 1)
            favorites[key] = 1
        peers = servers[r["address"]]
        server_days = {d for peer in peers for d, good in history.get(peer, {}).items() if good}
        times = speed.get(key)
        result.append(dict(node_key=key, id=r["config_key"], name=r["name"], address=r["address"], port=r["port"],
            link=r["link"], first_seen=seen.get(key), last_seen=r["last_seen"],
            favorite=favorites.get(key) == 1, days=dict(sorted(days.items())[-60:]),
            quick=round(sum(times) / len(times)) if times else None,
            server_configs=len(peers), server_days=len(server_days), **rank))
    order = {"长期稳定": 0, "观察中": 1, "新节点": 2, "未验证": 3, "已衰退": 4}
    result.sort(key=lambda x: (not x["favorite"], order[x["level"]], -x["good_days"], x["quick"] or 1e9))
    return result


PROVEN_DAYS = 3  # A node that worked on this many days stays worth a try even after it went down.


def candidates(db):
    """(favorite node keys, other node keys that recently or often worked), used to test them first."""
    listing = tracked(db)
    return ({x["node_key"] for x in listing if x["favorite"]},
            {x["node_key"] for x in listing if not x["favorite"] and
             (x["level"] in ("长期稳定", "观察中", "新节点") or x["good_days"] >= PROVEN_DAYS)})


def stored_nodes(db, node_keys):
    """Saved configurations, so a favorite is still tested after its subscription drops it."""
    best = {}
    # Grouped once: a subquery per node scanned all results each time and took minutes.
    for r in db.execute("""SELECT n.* FROM nodes n LEFT JOIN
            (SELECT config_key, max(ts) good FROM results WHERE state=? GROUP BY config_key) g
            ON g.config_key=n.config_key ORDER BY g.good, n.last_seen""", GOOD):
        if r["node_key"] in node_keys:
            best[r["node_key"]] = r
    return list(best.values())


def open_store(path=None):
    return closing(connect(path))
