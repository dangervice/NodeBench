"""Two-round node screening. Runs in its own process and reports changed rows only.

Round 1 (5 s by default): batches of 50 are ranked by entry latency, the fastest 25 go through the
proxy test first and the rest of the reachable ones follow. Anything that fails is only set aside.
Round 2 (7 s by default): the nodes set aside get one more, more patient try before being rejected.
Passing the screening proves little: a node is only "可用" after a real browser opened the page twice,
the second time later and on a fresh core, and only if v2rayN itself is able to run the node.
Some sites refuse automated browsers whatever the node. Such a node is "能连通" instead: the site answered
plain requests twice, and the browser opened CONTROL_PAGE through the node. The page itself stays unproven.
"""
import itertools
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import store
from nodes import ROOT, config_key, identity, is_udp, outbound, same_site, snapshot, v2rayn_custom_dns, v2rayn_uses_singbox
from share import share_link

BATCH_SIZE = 50
FIRST_PICK = BATCH_SIZE // 2
ACTIVE_CORES = 4
QUICK_PATIENCE = 5  # extra seconds for the proxy test in round 2: a new connection takes many round trips
RECHECK_GAP = 60  # seconds between the first page and the recheck
RECHECK_GAP_SINGLE = 10
PREPARATION = ("整理历史记录", "检查本机网络", "检查内核设置", "读取节点列表")
CONTROL_PAGE = "https://www.wikipedia.org/"
FINAL_STATES = {"可用", "能连通", "快测通过", "待复核", "不稳定", "v2rayN 用不了", "不通", "不支持"}
XRAY = ROOT / "bin/Xray/xray.exe"
SINGBOX = ROOT / "bin/sing_box/sing-box.exe"
NETWORK_CHECKS = (("223.5.5.5", 53), ("119.29.29.29", 53), ("1.1.1.1", 443))


def network_ok():
    for endpoint in NETWORK_CHECKS:
        try:
            with socket.create_connection(endpoint, timeout=2):
                return True
        except OSError:
            continue
    return False


class NetworkGuard:
    """Remember when this computer was offline, so nodes are not blamed for it."""

    def __init__(self, check=network_ok, interval=5):
        self.check, self.interval = check, interval
        self.last_bad = 0
        self.last_good = 0
        self.done = threading.Event()

    def probe(self):
        good = self.check()
        if good:
            self.last_good = time.time()
        else:
            self.last_bad = time.time()
        return good

    def run(self):
        while not self.done.wait(self.interval):
            self.probe()

    def was_offline_since(self, started):
        return self.last_bad >= started - self.interval


def connect_ms(address, port, timeout):
    started = time.perf_counter()
    error = OSError("no address")
    for family, kind, proto, _, target in socket.getaddrinfo(address, int(port), type=socket.SOCK_STREAM):
        remaining = timeout - (time.perf_counter() - started)
        if remaining <= 0:
            raise TimeoutError
        with socket.socket(family, kind, proto) as s:
            s.settimeout(remaining)
            try:
                s.connect(target)
                return round((time.perf_counter() - started) * 1000, 1)
            except OSError as exc:
                error = exc
    raise error


class Rejected(Exception):
    pass


class Core:
    """One Xray or sing-box process serving several nodes, each on its own local port."""

    def __init__(self, outbounds, workdir):
        self.lock = threading.Lock()
        self.users = 1
        self.folder = tempfile.TemporaryDirectory(dir=workdir)
        self.process = None
        try:
            holders = [socket.socket() for _ in outbounds]
            try:
                for s in holders:
                    s.bind(("127.0.0.1", 0))
                self.ports = [s.getsockname()[1] for s in holders]
            finally:
                for s in holders:
                    s.close()
            config = Path(self.folder.name) / "config.json"
            config.write_text(json.dumps(core_config(outbounds, self.ports)), encoding="utf8")
            self.log = Path(self.folder.name) / "core.log"
            with self.log.open("wb") as output:
                self.process = subprocess.Popen([core_program(outbounds), "run", "-c", config], stdout=output,
                    stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
            self.wait_ready()
        except BaseException:
            self.close()
            raise

    def wait_ready(self):
        deadline = time.monotonic() + 10
        for port in self.ports:
            while True:
                if self.process.poll() is not None:
                    raise Rejected(explain(self.log.read_bytes()))
                try:
                    with socket.create_connection(("127.0.0.1", port), .2):
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise Rejected("本地内核启动超时")
                    time.sleep(.03)

    def retain(self):
        with self.lock:
            self.users += 1

    def release(self):
        with self.lock:
            self.users -= 1
            finished = self.users == 0
        if finished:
            self.close()

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            self.process.wait()
        try:
            self.folder.cleanup()
        except OSError:
            pass  # The parent removes the whole work directory after the run.


def uses_singbox(out):
    return "type" in out


def core_program(outbounds):
    return SINGBOX if uses_singbox(outbounds[0]) else XRAY


def singbox_config(outbounds, ports):
    dns, rules = [{"type": "local", "tag": "local"}], []
    for k, out in enumerate(outbounds):
        if out["type"] == "wireguard":
            # WireGuard carries IP packets only: resolve names through the tunnel, not locally.
            dns.append({"type": "tcp", "tag": f"d{k}", "server": "1.1.1.1", "detour": f"o{k}"})
            rules.append({"inbound": [f"i{k}"], "action": "resolve", "server": f"d{k}"})
        rules.append({"inbound": [f"i{k}"], "action": "route", "outbound": f"o{k}"})
    tagged = [{**out, "tag": f"o{k}"} for k, out in enumerate(outbounds)]
    return {
        "log": {"level": "error"},
        "dns": {"servers": dns, "final": "local"},
        "inbounds": [{"type": "http", "tag": f"i{k}", "listen": "127.0.0.1", "listen_port": port}
                     for k, port in enumerate(ports)],
        "endpoints": [out for out in tagged if out["type"] == "wireguard"],
        "outbounds": [out for out in tagged if out["type"] != "wireguard"] + [{"type": "block", "tag": "none"}],
        "route": {"rules": rules, "final": "none", "default_domain_resolver": "local"},
    }


def flat(out):
    """Xray 26.12 refuses the nested "vnext"/"servers" form. Saved nodes and node ids keep it, so convert here."""
    settings = dict(out["settings"])
    for name in ("vnext", "servers"):
        if name in settings:
            server = dict(settings.pop(name)[0])
            user = server.pop("users", [{}])[0]
            settings.update(server, **user)
    return {**out, "settings": settings}


def core_config(outbounds, ports):
    if uses_singbox(outbounds[0]):
        return singbox_config(outbounds, ports)
    return {
        "log": {"loglevel": "error"},
        "inbounds": [{"tag": f"i{k}", "listen": "127.0.0.1", "port": port, "protocol": "http"}
                     for k, port in enumerate(ports)],
        "outbounds": [{**flat(out), "tag": f"o{k}"} for k, out in enumerate(outbounds)],
        "routing": {"rules": [{"type": "field", "inboundTag": [f"i{k}"], "outboundTag": f"o{k}"}
                              for k in range(len(ports))]},
    }


def explain(log):
    text = log.lower()
    if b"vless without tls or other encryption" in text:
        return "当前 Xray 拒绝此未加密 VLESS 配置"
    return "内核拒绝配置"


def config_error(out, workdir):
    """Validate one node alone. Returns None if its core accepts it."""
    with tempfile.TemporaryDirectory(dir=workdir) as folder:
        config = Path(folder) / "config.json"
        config.write_text(json.dumps(core_config([out], [1])), encoding="utf8")
        try:
            action = ["check"] if uses_singbox(out) else ["run", "-test"]
            result = subprocess.run([core_program([out]), *action, "-c", config], capture_output=True, timeout=15,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "内核校验超时"
        return None if result.returncode == 0 else explain(result.stdout + result.stderr)


def v2rayn_dns_problem(workdir):
    """v2rayN hands its custom sing-box DNS over unchanged. If the core refuses it, no such node can start."""
    dns = v2rayn_custom_dns()
    if dns is None:
        return None
    with tempfile.TemporaryDirectory(dir=workdir) as folder:
        config = Path(folder) / "config.json"
        config.write_text(json.dumps({"dns": dns}), encoding="utf8")
        try:
            result = subprocess.run([SINGBOX, "check", "-c", config], capture_output=True, timeout=15,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return None
    if b"legacy DNS server" in result.stdout + result.stderr:
        return "节点本身能通，但 v2rayN 里 sing-box 的自定义 DNS 是旧格式，内核无法启动"
    return None


def curl(port, cfg, timeout):
    cmd = ["curl.exe", "-q", "--silent", "--location", "--max-redirs", "5", "--noproxy", "",
           "--proxy", f"http://127.0.0.1:{port}", "--proto", "=http,https", "--max-time", str(timeout),
           "-H", "Accept-Encoding: gzip",  # The body is thrown away: do not let it fill the line.
           "-o", os.devnull, "-w", "%{http_code} %{time_total} %{url_effective}", cfg["url"]]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf8", errors="replace",
                             timeout=timeout + 5, creationflags=subprocess.CREATE_NO_WINDOW)
        status, duration, final = res.stdout.split(" ", 2)
        code, status = res.returncode, int(status) or None
        if code == 28 and status and 200 <= status < 300:
            code = 0  # The site answered; only the rest of a large page did not arrive in time.
        return code, status, round(float(duration) * 1000), final
    except (subprocess.TimeoutExpired, ValueError):
        return 28, None, None, ""


class Item:
    def __init__(self, out, row, link=None):
        self.out, self.row, self.link = out, row, link
        self.endpoint = (row["address"], row["port"])
        self.udp = is_udp(out) if out else False


class Engine:
    def __init__(self, cfg, emit):
        self.cfg, self.emit = cfg, emit
        self.lock = threading.Lock()
        self.dirty, self.links = {}, {}
        self.finished = []
        self.known = set()
        self.info = dict(stage=PREPARATION[0], prep=1, prep_steps=PREPARATION, round_done=0, round_total=0, round=0, raw=0, unique=0, added=0, reused=0, started=time.time(),
                         tcp_done=0, tcp_total=0, quick_done=0, quick_total=0,
                         browser_done=0, browser_total=0, confirm_done=0, confirm_total=0, retry=0)
        self.guard = NetworkGuard()
        self.queue = queue.PriorityQueue()
        self.sequence = itertools.count()
        self.retry = []
        self.started_at = {}
        self.recheck = queue.Queue()
        self.dns_problem = None
        self.error = ""

    # ---- state -------------------------------------------------------------
    def update(self, item, **values):
        with self.lock:
            item.row.update(values)
            self.dirty[item.row["id"]] = item.row

    def count(self, **changes):
        with self.lock:
            for key, amount in changes.items():
                self.info[key] += amount

    def prepare(self, step):
        """Name the preparation step in progress (counted from 1), so the page never looks stuck."""
        with self.lock:
            self.info.update(stage=PREPARATION[step - 1], prep=step)

    def finish(self, item, state, reason=None, **values):
        started = self.started_at.get(item.row["id"], time.time())
        if state in ("不通", "不稳定"):
            if self.guard.last_good < started:
                self.guard.probe()
            if self.guard.was_offline_since(started):
                self.update(item, state="网络中断", reason="测试期间本机网络断开，不计入节点记录")
                return
        self.update(item, state=state, reason=reason, tested_at=time.time(), reused=False, **values)
        if state != "不支持":
            with self.lock:
                self.finished.append(dict(item.row))

    def flush(self, db):
        with self.lock:
            rows = [dict(r) for r in self.dirty.values()]
            self.dirty.clear()
            links, self.links = self.links, {}
            finished, self.finished = self.finished, []
            info = dict(self.info)
        store.record_results(db, self.cfg, finished)
        self.emit(dict(rows=rows, links=links, info=info, error=self.error))

    # ---- node list ---------------------------------------------------------
    def load(self, db):
        """Return new items in test order. Cached and unsupported nodes are reported right away."""
        cfg = self.cfg
        source = snapshot()
        with self.lock:
            self.info["raw"] = len(source)
        favorites, recent = store.candidates(db)
        cached = store.fresh_results(db, cfg) if cfg["scope"] == "all" else {}
        wanted = set(cfg.get("ids") or [])
        words = cfg["filter"].casefold()
        items, entries = [], []

        def add(key, node_key, name, address, port, out, link, reason, saved=False):
            if key in self.known:
                return
            if words not in f"{name} {address}".casefold():
                return
            if cfg["scope"] == "tracked" and node_key not in favorites | recent:
                return
            if cfg["scope"] == "ids" and key not in wanted:
                return
            self.known.add(key)
            row = dict(id=key, node_key=node_key, name=name, address=address, port=port, target=cfg["url"],
                       network=cfg["network"], state="等待入口快测", reason=None,
                       tracked=node_key in favorites, saved=saved, udp=bool(out and is_udp(out)))
            if reason is not None:
                row.update(state="不支持", reason=reason)
            old = cached.get(key)
            if old and reason is None:
                row = {**old, "name": name, "tracked": node_key in favorites, "saved": saved, "reused": True}
            item = Item(out, row, link)
            with self.lock:
                self.dirty[key] = row
                if link:
                    self.links[key] = link
                self.info["reused"] += bool(old and reason is None)
                self.info["saved"] = self.info.get("saved", 0) + saved
            if reason is None and not old:
                items.append((0 if node_key in favorites else 1 if node_key in recent else 2, item))

        for n in source:
            reason = out = link = None
            try:
                out = outbound(n)
                link = share_link(n, out)
            except (ValueError, TypeError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else "节点资料不完整"
            key, node_key = config_key(n, None if reason else out), identity(n)
            if reason is None:
                entries.append((key, node_key, n["remarks"], n["address"], n["port"], link, out))
            add(key, node_key, n["remarks"], n["address"], n["port"], out, link, reason)
        store.record_nodes(db, entries)
        store.record_groups(db, source)
        # Proven and explicitly chosen nodes are tested even if a subscription has dropped them.
        present = {e[1] for e in entries}
        saved = store.stored_nodes(db, (favorites | recent) - present)
        if wanted:
            marks = ",".join("?" * len(wanted))
            saved += db.execute(f"SELECT * FROM nodes WHERE config_key IN ({marks})", list(wanted)).fetchall()
        for r in saved:
            add(r["config_key"], r["node_key"], r["name"], r["address"], r["port"],
                json.loads(r["outbound"]), r["link"], None, saved=r["node_key"] not in present)
        with self.lock:
            self.info["added"] = len(self.known) - self.info["unique"] if self.info["unique"] else 0
            self.info.update(raw=len(source), unique=len(self.known))
        items.sort(key=lambda pair: pair[0])
        return [item for _, item in items]

    # ---- stage 1: entry ----------------------------------------------------
    def entry_batch(self, number, batch, round_no, timeout, pool):
        groups = {}
        for item in batch:
            self.started_at[item.row["id"]] = time.time()
            if item.row.get("tcp_ms") is None and not item.udp:
                self.update(item, state="快测入口", round=round_no, batch=number)
                groups.setdefault(item.endpoint, []).append(item)
            else:
                self.update(item, round=round_no, batch=number)

        def measure(entry):
            endpoint, members = entry
            try:
                result = dict(tcp_ms=connect_ms(*endpoint, timeout), tcp_error=None, state="等待排名")
            except (OSError, ValueError, OverflowError, UnicodeError) as exc:
                result = dict(tcp_ms=None, tcp_error=type(exc).__name__)
            for item in members:
                self.update(item, **result)
            self.count(tcp_done=len(members), round_done=len(members))
        list(pool.map(measure, groups.items()))
        unmeasured = len(batch) - sum(map(len, groups.values()))
        self.count(tcp_done=unmeasured, round_done=unmeasured)
        # UDP nodes have no entry latency; they follow the measured ones.
        alive = sorted((i for i in batch if i.udp or i.row.get("tcp_ms") is not None),
                       key=lambda i: float("inf") if i.udp else i.row["tcp_ms"])
        for item in batch:
            if item not in alive:
                self.failed(item, round_no, "入口连不上")
        for rank, item in enumerate(alive, 1):
            self.update(item, rank=rank, state="等待代理快测" if rank <= FIRST_PICK else "等待代理快测（后半批）")
        self.count(quick_total=len(alive))
        for priority, part in enumerate((alive[:FIRST_PICK], alive[FIRST_PICK:])):
            for singbox in (False, True):
                group = [item for item in part if uses_singbox(item.out) == singbox]
                if group:
                    self.queue.put((priority, next(self.sequence), group))

    def failed(self, item, round_no, reason):
        if round_no == 1:
            self.update(item, state="等待第二轮", reason=reason)
            with self.lock:
                self.retry.append(item)
                self.info["retry"] += 1
        else:
            self.finish(item, "不通", reason)

    # ---- stage 2: through the proxy ----------------------------------------
    def start_core(self, items):
        """Start one core for the group. If it is refused, find and drop the bad configurations."""
        try:
            return Core([i.out for i in items], self.cfg["workdir"]), items
        except Rejected:
            pass
        errors = list(self.curl_pool.map(lambda i: config_error(i.out, self.cfg["workdir"]), items))
        good = []
        for item, error in zip(items, errors):
            if error:
                self.count(quick_done=1)
                self.finish(item, "不支持", error)
            else:
                good.append(item)
        if not good:
            return None, []
        try:
            return Core([i.out for i in good], self.cfg["workdir"]), good
        except Rejected as exc:
            for item in good:
                self.count(quick_done=1)
                self.finish(item, "待复核", str(exc))
            return None, []

    def quick_group(self, items, round_no, timeout):
        for item in items:
            self.update(item, state="启动内核")
        core, items = self.start_core(items)
        if core is None:
            return
        try:
            def test(pair):
                item, port = pair
                self.update(item, state="代理快测")
                code, status, duration, final = curl(port, self.cfg, timeout)
                self.count(quick_done=1)
                self.update(item, http=status, quick=duration, curl=code)
                if code:
                    self.failed(item, round_no, "代理快测超时" if code == 28 else f"代理请求失败（curl {code}）")
                elif self.cfg["mode"] == "quick":
                    if status is None or status >= 400:
                        self.finish(item, "待复核", f"目标返回 HTTP {status}")
                    elif not same_site(self.cfg["url"], final):
                        self.finish(item, "待复核", "跳转到其他主机")
                    else:
                        self.finish(item, "快测通过")
                else:
                    self.update(item, state="等待浏览器", reason=None)
                    self.count(browser_total=1)
                    core.retain()
                    try:
                        self.browser_jobs.append(self.browser_pool.submit(self.browse, item, port, core))
                    except BaseException:
                        core.release()
                        raise
            list(self.curl_pool.map(test, zip(items, core.ports)))
        finally:
            core.release()

    # ---- stage 3: browser --------------------------------------------------
    def browse(self, item, port, core):
        import browser
        try:
            self.update(item, state="浏览器确认")
            result = browser.render(f"http://127.0.0.1:{port}", self.cfg)
            refused = result.get("refused") and 200 <= (item.row.get("http") or 0) < 400
            if result["state"] == "可用" or refused:
                self.update(item, **{**result, "state": "等待复验", "refused": bool(refused)})
                self.count(confirm_total=1)
                self.recheck.put((time.monotonic(), item))
            else:
                self.finish(item, **result)
        except Exception as exc:
            self.finish(item, "待复核", f"浏览器异常 · {type(exc).__name__}")
        finally:
            self.count(browser_done=1)
            core.release()

    # ---- stage 4: recheck --------------------------------------------------
    def recheck_loop(self):
        gap = RECHECK_GAP_SINGLE if self.cfg["scope"] == "ids" else RECHECK_GAP
        jobs = []
        while (entry := self.recheck.get()) is not None:
            passed, item = entry
            time.sleep(max(0, passed + gap - time.monotonic()))
            jobs.append(self.browser_pool.submit(self.confirm, item))
        for job in jobs:
            job.result()

    def confirm(self, item):
        """Open the page once more on a fresh core. Only this makes a node usable."""
        import browser
        try:
            self.started_at[item.row["id"]] = time.time()
            self.update(item, state="复验中")
            core = Core([item.out], self.cfg["workdir"])
            try:
                port = core.ports[0]
                refused = item.row.get("refused")
                code, status, _, final = curl(port, self.cfg, self.cfg["browser_timeout"])
                if code:
                    self.finish(item, "不稳定", "第一次能打开，复验时连不上或太慢", ms=None)
                    return
                if refused and not (200 <= (status or 0) < 400 and same_site(self.cfg["url"], final)):
                    self.finish(item, "待复核", "网站拒绝自动浏览器，普通请求也没有得到正常回应", ms=None)
                    return
                page = {**self.cfg, "url": CONTROL_PAGE, "keyword": ""} if refused else self.cfg
                result = browser.render(f"http://127.0.0.1:{port}", page)
            finally:
                core.release()
            if refused and result["state"] != "可用":
                self.finish(item, "待复核", "网站拒绝自动浏览器，用它打开对照网页也没成功", ms=None)
                return
            if result["state"] != "可用":
                self.finish(item, "不稳定", "第一次能打开，复验时：" + result["reason"], ms=None)
                return
            problem = self.v2rayn_problem(item)
            if problem:
                self.finish(item, "v2rayN 用不了", problem)
            elif refused:
                self.finish(item, "能连通", "网站拒绝自动浏览器，请用自己的浏览器确认", confirmed=True, ms=None)
            else:
                self.finish(item, "可用", confirmed=True, ms=max(result["ms"], item.row["ms"]))
        except Exception as exc:
            self.finish(item, "待复核", f"复验异常 · {type(exc).__name__}", ms=None)
        finally:
            self.count(confirm_done=1)

    def v2rayn_problem(self, item):
        """Why v2rayN could not use a node that works here, or None."""
        out = item.out
        if not uses_singbox(out):
            return None
        if v2rayn_uses_singbox(out):
            return self.dns_problem
        if out.get("tls", {}).get("insecure"):
            # v2rayN runs this one on Xray, which no longer skips certificate checks.
            core = Core([{**out, "tls": {**out["tls"], "insecure": False}}], self.cfg["workdir"])
            try:
                if curl(core.ports[0], self.cfg, self.cfg["retry_timeout"])[0]:
                    return "节点证书无效，v2rayN 会用 Xray 跑它，而 Xray 已不支持跳过证书检查"
            finally:
                core.release()
        return None

    # ---- rounds ------------------------------------------------------------
    def run_round(self, items, round_no, timeout):
        if not items:
            return
        with self.lock:
            self.info.update(stage=f"第 {round_no} 轮快筛", round=round_no, round_timeout=timeout, prep=0,
                             round_done=0, round_total=len(items))
            self.info["tcp_total"] += len(items)
        failures = []

        def consume():
            while True:
                priority, _, group = self.queue.get()
                if group is None:
                    return
                try:
                    self.quick_group(group, round_no, timeout + (QUICK_PATIENCE if round_no == 2 else 0))
                except Exception as exc:
                    failures.append(exc)
        consumers = [threading.Thread(target=consume, daemon=True) for _ in range(ACTIVE_CORES)]
        for thread in consumers:
            thread.start()
        batches = [items[k:k + BATCH_SIZE] for k in range(0, len(items), BATCH_SIZE)]
        width = max(1, self.cfg["tcp_workers"] // BATCH_SIZE)
        try:
            with ThreadPoolExecutor(self.cfg["tcp_workers"]) as sockets, ThreadPoolExecutor(width) as pool:
                list(pool.map(lambda pair: self.entry_batch(pair[0], pair[1], round_no, timeout, sockets),
                              enumerate(batches, 1)))
        finally:
            for _ in consumers:
                self.queue.put((9, next(self.sequence), None))
            for thread in consumers:
                thread.join()
        if failures:
            raise failures[0]

    def run(self, db):
        self.prepare(2)
        if not self.guard.probe():
            self.error = "本机网络不通，未开始测试"
            return
        threading.Thread(target=self.guard.run, daemon=True).start()
        self.browser_jobs = []
        self.browser_pool = ThreadPoolExecutor(self.cfg["browsers"])
        self.curl_pool = ThreadPoolExecutor(self.cfg["workers"])
        self.prepare(3)
        self.dns_problem = v2rayn_dns_problem(self.cfg["workdir"])
        rechecks = ThreadPoolExecutor(1)
        rechecking = rechecks.submit(self.recheck_loop)
        try:
            self.prepare(4)
            if self.cfg["mode"] == "full" and self.cfg["scope"] != "ids":
                import browser
                self.browser_jobs.append(self.browser_pool.submit(browser.prepare, self.cfg))
            items = self.load(db)
            if not self.known:
                self.error = "没有匹配的节点"
                return
            self.run_round(items, 1, self.cfg["timeout"])
            if self.cfg["scope"] == "all":
                self.run_round(self.load(db), 1, self.cfg["timeout"])  # Added while round 1 was running.
            with self.lock:
                retry, self.retry = self.retry, []
            self.run_round(retry, 2, self.cfg["retry_timeout"])
            with self.lock:
                self.info["stage"] = "浏览器确认"
            for job in self.browser_jobs:
                job.result()
            with self.lock:
                self.info["stage"] = "复验"
            self.recheck.put(None)
            rechecking.result()
        finally:
            self.recheck.put(None)
            rechecks.shutdown()
            self.guard.done.set()
            self.curl_pool.shutdown()
            if self.browser_jobs:
                import browser
                browser.close_all(self.browser_pool, self.cfg["browsers"])
            self.browser_pool.shutdown()
            with self.lock:
                self.info.update(stage="完成", finished=time.time())


def worker():
    cfg = json.loads(sys.stdin.buffer.readline())

    def emit(payload):
        sys.stdout.buffer.write(json.dumps(payload).encode("ascii") + b"\n")
        sys.stdout.buffer.flush()

    engine = Engine(cfg, emit)
    done = threading.Event()

    def report():
        with store.open_store() as db:
            while not done.wait(.5):
                engine.flush(db)
            engine.flush(db)

    with store.open_store() as db:
        reporter = threading.Thread(target=report)
        reporter.start()
        try:
            store.prune(db)
            store.import_backups(db)
            engine.run(db)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            engine.error = f"测试执行失败 · {type(exc).__name__}"
        finally:
            done.set()
            reporter.join()


if __name__ == "__main__":
    worker()
