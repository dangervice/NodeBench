"""Local v2rayN node benchmark. start.cmd runs it without a window and opens the page.

It quits by itself once the page has been closed for a while, unless a test or the daily check needs it.
"""
import csv
import ctypes
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, request, send_file

import store
from engine import FINAL_STATES
from nodes import HERE, snapshot
from windows_job import Job

PORT = int(os.environ.get("NODEBENCH_PORT", 8765))
ORIGIN = f"http://127.0.0.1:{PORT}"
APP_VERSION = 5  # index.html asks for a restart if the running program is older.
RESULT_FILE = HERE / "last-run.json"
LOG_FILE = HERE / "nodebench.log"
IDLE_EXIT = int(os.environ.get("NODEBENCH_IDLE", 600))  # Seconds without any request from the page.
SHOWN_BEFORE = ("可用", "能连通")  # Results worth showing until a new test has replaced them.
LIMITS = dict(workers=(30, 1, 64), tcp_workers=(200, 50, 500), timeout=(5, 1, 60), retry_timeout=(7, 1, 90),
              browser_timeout=(40, 1, 90), browsers=(4, 1, 4), reuse_minutes=(30, 0, 10080))
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4_000_000


class State:
    """Rows of the displayed run. Every change gets a version so the page only fetches changes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.rows, self.links, self.versions = {}, {}, {}
        self.version, self.generation = 0, int(time.time() * 1000)
        self.info, self.error, self.cfg = {}, "", {}
        self.job = None
        self.previous = {}  # Good rows of the run before: dict(rows, url, time)
        self.last_request = time.monotonic()

    def merge(self, rows):
        self.version += 1
        for row in rows:
            self.rows[row["id"]] = row
            self.versions[row["id"]] = self.version

    def clear(self):
        good = [{**r, "old": True} for r in self.rows.values() if r["state"] in SHOWN_BEFORE]
        if good:
            self.previous = dict(rows=good, url=self.cfg.get("url"),
                                 time=self.info.get("finished") or self.info.get("started"))
        self.rows, self.links, self.versions = {}, {}, {}
        self.generation += 1

    def stop_unfinished(self):
        self.merge([{**r, "state": "已停止"} for r in self.rows.values() if r["state"] not in FINAL_STATES
                    and r["state"] not in ("已停止", "网络中断")])

    def save(self):
        if not self.rows:
            return
        temporary = RESULT_FILE.with_suffix(".tmp")
        payload = dict(rows=list(self.rows.values()), links=self.links, info=self.info, error=self.error, cfg=self.cfg,
                       previous=self.previous, app=APP_VERSION)
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")
            temporary.replace(RESULT_FILE)
        except OSError as exc:
            print(f"Could not save NodeBench results: {exc}", file=sys.stderr)

    def restore(self):
        try:
            payload = json.loads(RESULT_FILE.read_text(encoding="utf8"))
            rows = payload["rows"]
            self.links, self.info = payload["links"], payload["info"]
            self.error, self.cfg = payload["error"], payload["cfg"]
            self.previous = payload.get("previous") or {}
            if payload.get("app", 0) < 5:  # The old defaults rejected working nodes; do not carry them over.
                for key, old in (("browser_timeout", 15), ("browsers", 2)):
                    if self.cfg.get(key) == old:
                        self.cfg[key] = LIMITS[key][0]
        except (OSError, ValueError, KeyError):
            return
        rows = [{**r, "old": True} for r in rows]  # Until tested again; a new row has no such mark.
        # Results from before the recheck existed were opened only once, so they are not proven.
        self.merge([{**r, "state": "待复核", "reason": "旧标准只打开过一次，需重测"}
                    if r["state"] == "可用" and not r.get("confirmed") else r for r in rows])
        self.stop_unfinished()


state = State()


@app.before_request
def local_only():
    if request.host != f"127.0.0.1:{PORT}" or (request.method == "POST" and
            request.headers.get("Origin") != ORIGIN):
        abort(403)
    state.last_request = time.monotonic()


@app.get("/")
def index():
    return send_file(HERE / "index.html", max_age=0)


@app.get("/state")
def get_state():
    since = request.args.get("since", -1, int)
    with state.lock:
        full = request.args.get("generation", 0, int) != state.generation
        rows = [r for k, r in state.rows.items() if full or state.versions[k] > since]
        return jsonify(app=APP_VERSION, running=state.job is not None, rows=rows, full=full, version=state.version,
                       generation=state.generation, previous=state.previous if full else None, error=state.error, info=state.info,
                       cfg={k: v for k, v in state.cfg.items() if k not in ("workdir", "ids")}, now=time.time())


def parse_config(data):
    if not isinstance(data, dict):
        raise ValueError("设置格式不对")
    cfg = {key: str(data.get(key) or "").strip() for key in ("url", "keyword", "filter", "network")}
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", cfg["url"]):
        cfg["url"] = "https://" + cfg["url"]
    target = urlsplit(cfg["url"])
    if target.scheme not in ("http", "https") or not target.hostname or any(c.isspace() for c in cfg["url"]):
        raise ValueError("目标网址不正确")
    cfg["mode"] = data.get("mode", "full")
    cfg["scope"] = data.get("scope", "all")
    if cfg["mode"] not in ("full", "quick") or cfg["scope"] not in ("all", "tracked", "ids"):
        raise ValueError("测试模式不正确")
    if cfg["mode"] == "quick":
        cfg["keyword"] = ""  # Only a browser can check page text.
    for key, (default, low, high) in LIMITS.items():
        value = data.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} 应在 {low} 到 {high} 之间")
        cfg[key] = value
    ids = data.get("ids") or []
    if not isinstance(ids, list) or len(ids) > 500 or not all(isinstance(x, str) for x in ids):
        raise ValueError("节点选择不正确")
    if cfg["scope"] == "ids":
        if not ids:
            raise ValueError("没有选择节点")
        cfg.update(ids=ids, filter="")
    return cfg


def launch(cfg):
    """Start a run. Returns False if one is already going."""
    with state.lock:
        if state.job is not None:
            return False
        workdir = tempfile.TemporaryDirectory(dir=HERE, prefix="run-", ignore_cleanup_errors=True)
        process = job = None
        try:
            python = Path(sys.executable).with_name("python.exe")  # Not pythonw, which has no output.
            process = subprocess.Popen([python, "-B", str(HERE / "engine.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, creationflags=subprocess.CREATE_NO_WINDOW)
            job = Job(process)
            process.stdin.write(json.dumps({**cfg, "workdir": workdir.name}).encode("ascii") + b"\n")
            process.stdin.close()
        except OSError:
            if job:
                job.terminate()
                job.close()
            elif process:
                process.kill()
            if process:
                process.wait()
                process.stdout.close()
            workdir.cleanup()
            raise
        # A partial test updates the list on screen; a full or differently aimed one replaces it.
        same = all(state.cfg.get(k) == cfg[k] for k in ("url", "keyword", "network"))
        if cfg["scope"] == "all" or not same:
            state.clear()
        state.job, state.cfg, state.error = job, cfg, ""
        state.info = dict(stage="启动中", started=time.time())
    threading.Thread(target=collect, args=(process, job, workdir), daemon=True).start()
    return True


def collect(process, job, workdir):
    last_save = time.monotonic()
    try:
        with process.stdout:
            for line in process.stdout:
                with state.lock:
                    if state.job is not job:
                        continue
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue  # A stopped worker may leave half a line behind.
                with state.lock:
                    if state.job is not job:
                        continue
                    if payload["rows"]:
                        state.merge(payload["rows"])
                    state.links.update(payload["links"])
                    state.info, state.error = payload["info"], payload["error"]
                    if time.monotonic() - last_save >= 15:
                        state.save()
                        last_save = time.monotonic()
    finally:
        code = process.wait()
        with state.lock:
            if state.job is job:
                job.terminate()
                state.job = None
                if code:
                    state.error = f"测试进程异常退出（{code}）"
                state.stop_unfinished()
                state.save()
            job.close()
        workdir.cleanup()


@app.post("/start")
def start():
    try:
        cfg = parse_config(request.get_json())
    except ValueError as exc:
        return str(exc), 400
    try:
        if not launch(cfg):
            return "已有测试在运行", 409
    except OSError as exc:
        return f"无法启动测试进程 · {type(exc).__name__}", 500
    if cfg["scope"] == "all":
        with store.open_store() as db:
            store.set_meta(db, "last_cfg", cfg)
    return jsonify(url=cfg["url"]), 202


@app.post("/stop")
def cancel():
    with state.lock:
        if state.job is not None:
            state.job.terminate()
            state.job = None
            state.info = {**state.info, "stage": "已停止", "finished": time.time()}
            state.stop_unfinished()
            state.save()
    return jsonify(ok=True)


@app.get("/tracked")
def get_tracked():
    with store.open_store() as db:
        listing = store.tracked(db)
        daily = store.get_meta(db, "daily", False)
    for row in listing:
        del row["link"]
    return jsonify(nodes=listing, daily=daily, today=date.today().isoformat())


@app.post("/favorite")
def favorite():
    data = request.get_json()
    key, keep = data["node_key"], bool(data["keep"])
    with store.open_store() as db:
        if not db.execute("SELECT 1 FROM nodes WHERE node_key=?", (key,)).fetchone():
            abort(404)
        store.set_favorite(db, key, 1 if keep else -1)
    with state.lock:
        state.merge([{**r, "tracked": keep} for r in state.rows.values() if r["node_key"] == key])
        for r in state.previous.get("rows", []):
            if r["node_key"] == key:
                r["tracked"] = keep
    return jsonify(ok=True)


@app.get("/groups")
def get_groups():
    """Subscription names, read again each time because v2rayN may have updated or renamed them."""
    with store.open_store() as db:
        try:
            store.record_groups(db, snapshot())
        except sqlite3.Error:
            pass  # v2rayN is busy writing: the names known so far will do.
        return jsonify(store.groups(db))


@app.post("/daily")
def set_daily():
    with store.open_store() as db:
        store.set_meta(db, "daily", bool(request.get_json()["enabled"]))
    return jsonify(ok=True)


@app.post("/links")
def get_links():
    """Share links of the given nodes, one per line."""
    ids = request.get_json()["ids"]
    with state.lock:
        found = {k: state.links[k] for k in ids if k in state.links}
    missing = [k for k in ids if k not in found]
    if missing:
        with store.open_store() as db:
            for key in missing:
                row = db.execute("SELECT link FROM nodes WHERE config_key=?", (key,)).fetchone()
                if row and row["link"]:
                    found[key] = row["link"]
    if not found:
        abort(404)
    return Response("\n".join(found[k] for k in ids if k in found), mimetype="text/plain",
                    headers={"Cache-Control": "no-store"})


@app.get("/export")
def export():
    with state.lock:
        data = [dict(r) for r in state.rows.values() if r["state"] in store.GOOD]
    data.sort(key=lambda r: (r.get("ms") is None, r.get("ms") or r.get("quick") or 0))
    if request.args.get("format") == "csv":
        buf = io.StringIO()
        with store.open_store() as db:
            names = store.groups(db)
        data = [{**r, "subscription": names.get(r["node_key"], "")} for r in data]
        fields = ["name", "subscription", "address", "port", "id", "state", "tcp_ms", "quick", "ms", "http", "browser_http",
                  "target", "network"]
        writer = csv.DictWriter(buf, fields, extrasaction="ignore")
        writer.writeheader()
        for r in data:
            writer.writerow({k: ("'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r"))
                                 else v) for k, v in r.items()})
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=nodes.csv"})
    return jsonify(data)


def daily_check():
    """While the program is open, test the kept and promising nodes once a day if the user enabled it."""
    while True:
        time.sleep(60)
        try:
            with store.open_store() as db:
                cfg = store.get_meta(db, "last_cfg")
                today = date.today().isoformat()
                if not store.get_meta(db, "daily", False) or not cfg or store.get_meta(db, "daily_done") == today:
                    continue
                if not any(store.candidates(db)):
                    continue
                if launch({**cfg, "scope": "tracked", "filter": ""}):
                    store.set_meta(db, "daily_done", today)
        except Exception as exc:
            print(f"daily check: {exc}", file=sys.stderr)


def may_quit(now):
    with state.lock:
        if state.job is not None or now - state.last_request < IDLE_EXIT:
            return False
    with store.open_store() as db:
        return not store.get_meta(db, "daily", False)


def quit_when_unused():
    step = min(30, IDLE_EXIT / 2)
    before = time.monotonic()
    while True:
        time.sleep(step)
        now = time.monotonic()
        if now - before > step + 60:
            state.last_request = now  # The computer was asleep: give the page time to come back.
        before = now
        try:
            if may_quit(now):
                os._exit(0)
        except Exception as exc:
            print(f"idle check: {exc}", file=sys.stderr)


def already_running():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{ORIGIN}/state?since=999999999", timeout=3) as answer:
            return "generation" in json.load(answer)
    except (OSError, ValueError):
        return False


def main():
    if already_running():
        webbrowser.open(ORIGIN)
        return
    if sys.stderr is None:  # Started without a window.
        sys.stdout = sys.stderr = LOG_FILE.open("w", encoding="utf8", buffering=1)
    try:
        state.restore()
        threading.Thread(target=daily_check, daemon=True).start()
        threading.Thread(target=quit_when_unused, daemon=True).start()
        if not os.environ.get("NODEBENCH_NO_PAGE"):
            threading.Timer(1, webbrowser.open, (ORIGIN,)).start()
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        app.run(host="127.0.0.1", port=PORT, threaded=True)
    except (Exception, SystemExit) as exc:
        ctypes.windll.user32.MessageBoxW(None, f"节点测速台无法启动：{exc}", "节点测速台", 0x10)
        raise


if __name__ == "__main__":
    main()
