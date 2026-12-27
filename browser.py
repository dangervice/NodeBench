"""Page check in a real browser. Every pool thread owns one Edge instance.

Each node gets a clean browser profile, but scripts, styles and fonts are shared between nodes, as they are in
the browser people really use. Without that every node had to download megabytes of them again (YouTube: 32 s
instead of 4 s), and working nodes were rejected as too slow. The page itself always comes through the node.
"""
import re
import subprocess
import sys
import threading
import time
from urllib.request import getproxies

from nodes import HERE, same_site

sys.path.insert(0, str(HERE / "vendor"))
local = threading.local()
STUCK_AFTER = 20  # Seconds past its budget before a page is considered frozen.

CLASSIFY = r"""keyword => {
    const normalize = text => text.replace(/\s+/gu, ' ').trim().toLowerCase();
    const title = normalize(document.title);
    const text = normalize(document.body?.innerText || '');
    if (/^(just a moment|attention required|access denied|request blocked|verify you are human)\b/u.test(title)
        || document.querySelector('#challenge-form, #cf-challenge-running')
        || (text.length < 1500 && /verify (that )?you are (a )?human|验证您是真人|checking your browser before accessing/u.test(text))) {
        return 'challenge';
    }
    if (!document.body?.getClientRects().length) return '';
    if (keyword) return text.includes(normalize(keyword)) ? 'ready' : '';
    if (text) return 'ready';
    const visibleMedia = [...document.querySelectorAll('img, video, canvas, svg')].some(element => {
        const rect = element.getBoundingClientRect();
        return rect.width >= 64 && rect.height >= 48 &&
            getComputedStyle(element).visibility === 'visible' &&
            (!(element instanceof HTMLImageElement) || element.naturalWidth > 0);
    });
    return visibleMedia ? 'ready' : '';
}"""
EXCERPT = "() => (document.body?.innerText || '').slice(0, 160)"
REFUSED = (401, 403, 429)  # The site answered, but does not want this browser.
DEAD = ("ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_REFUSED",
        "ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_CONNECTION_FAILED")


class SharedFiles:
    """Files the site itself allows to be cached, kept for the length of one run."""
    KINDS = ("script", "stylesheet", "font")
    LIMIT = 200_000_000

    def __init__(self):
        self.lock = threading.Lock()
        self.files, self.size = {}, 0

    def allowed(self, headers):
        rule = headers.get("cache-control", "").lower()
        age = re.search(r"max-age=(\d+)", rule)
        return bool(age and int(age[1]) >= 3600) and not re.search(r"no-store|no-cache|private", rule)

    def keep(self, request):
        if request.method != "GET" or request.resource_type not in self.KINDS or request.url in self.files:
            return
        try:
            response = request.response()
            if response is None or response.status != 200 or not self.allowed(response.headers):
                return
            body = response.body()
        except Exception:
            return  # The page was closed meanwhile; another node will bring this file.
        headers = {k: v for k, v in response.headers.items() if k not in ("content-encoding", "content-length")}
        with self.lock:
            if request.url not in self.files and self.size + len(body) <= self.LIMIT:
                self.files[request.url] = dict(status=200, headers=headers, body=body)
                self.size += len(body)


shared = SharedFiles()


def get_browser():
    from playwright.sync_api import sync_playwright
    if getattr(local, "driver", None) is None:
        manager = sync_playwright()
        local.driver = manager.start()
        local.pid = manager._client._transport._proc.pid
        local.browser = None
    if local.browser is None or not local.browser.is_connected():
        local.browser = local.driver.chromium.launch(
            channel="msedge", proxy={"server": "http://127.0.0.1:9"}, timeout=20000)
    return local.browser


def close():
    driver, browser = getattr(local, "driver", None), getattr(local, "browser", None)
    local.driver = local.browser = None
    try:
        if browser is not None:
            browser.close()
    finally:
        if driver is not None:
            driver.stop()


def close_all(pool, size):
    """Playwright objects must be closed by the thread that made them, so visit every thread."""
    barrier = threading.Barrier(size)

    def visit():
        try:
            barrier.wait(30)
        except threading.BrokenBarrierError:
            pass
        close()
    for job in [pool.submit(visit) for _ in range(size)]:
        try:
            job.result()
        except Exception as exc:
            print(f"browser close: {exc}", file=sys.stderr)


def prepare(cfg):
    """Fetch the shared files over the connection this computer already uses, before the first node needs them."""
    proxy = getproxies().get("http")
    if proxy:
        try:
            open_page(proxy, cfg, cfg["browser_timeout"])
        except Exception as exc:
            print(f"shared files: {exc}", file=sys.stderr)  # Only an optimisation: the nodes can fetch them too.


def render(proxy, cfg):
    known = len(shared.files)
    result, late, missing = open_page(proxy, cfg, cfg["browser_timeout"])
    if late and missing and len(shared.files) > known:
        # It spent its time on files every visitor has already. Those are here now, so judge the node itself.
        result = open_page(proxy, cfg, cfg["browser_timeout"])[0]
    return result


def open_page(proxy, cfg, budget):
    """Return (result, whether it ran out of time, how many shareable files were not at hand).

    Reading from a frozen page has no time limit of its own and would hold up the whole run for ever, so the
    browser is ended from outside, and the page gets one more try in a new one.
    """
    for _ in range(2):
        get_browser()
        pid, fired = local.pid, threading.Event()

        def end():
            fired.set()
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        watchdog = threading.Timer(budget + STUCK_AFTER, end)
        watchdog.daemon = True
        watchdog.start()
        try:
            result = load_page(proxy, cfg, budget)
        except Exception:
            if not fired.is_set():
                raise
        finally:
            watchdog.cancel()
        if not fired.is_set():
            return result
        try:
            close()
        except Exception:
            pass  # It is gone already.
    return dict(state="待复核", reason="网页让浏览器卡死了"), False, 0


def load_page(proxy, cfg, budget):
    missing = 0

    def serve(route):
        nonlocal missing
        request = route.request
        known = shared.files.get(request.url) if request.method == "GET" else None
        if known:
            route.fulfill(**known)
            return
        missing += request.resource_type in shared.KINDS
        route.continue_()
    with get_browser().new_context(proxy={"server": proxy}, service_workers="block") as context:
        context.route("**/*", serve)
        context.on("requestfinished", shared.keep)
        result = check_page(context, cfg, budget)
        try:
            context.unroute_all(behavior="ignoreErrors")
        except Exception:
            pass  # A crashed page needs no cleaning up; the result stands.
    late = result.pop("late", False)
    return result, late, missing


def check_page(context, cfg, budget):
    from playwright.sync_api import Error, TimeoutError as BrowserTimeout
    keyword, found, answered = cfg["keyword"], {}, []
    page = context.new_page()
    page.on("response", lambda r: answered.append(r.status) if r.request.is_navigation_request() else None)
    start = time.monotonic()
    try:
        resp = page.goto(cfg["url"], wait_until="domcontentloaded", timeout=budget * 1000)
        found = dict(browser_http=resp.status if resp else None, title=page.title()[:160])
        if not resp or resp.status >= 400:
            return dict(state="待复核", reason="目标响应异常",
                        refused=bool(resp and resp.status in REFUSED), **found)
        if not same_site(cfg["url"], page.url):
            return dict(state="待复核", reason="跳转到其他主机", **found)
        remaining = max(1, int((budget - (time.monotonic() - start)) * 1000))
        try:
            verdict = page.evaluate(CLASSIFY, keyword) or page.wait_for_function(
                CLASSIFY, arg=keyword, timeout=remaining, polling=100).json_value()
        except BrowserTimeout:
            reason = "预期内容未出现" if keyword else "页面未渲染可见内容"
            return dict(state="待复核", reason=reason, late=True, excerpt=page.evaluate(EXCERPT), **found)
        if verdict == "challenge":
            return dict(state="待复核", reason="疑似验证页或拦截页", refused=True, excerpt=page.evaluate(EXCERPT), **found)
        return dict(state="可用", ms=round((time.monotonic() - start) * 1000), **found)
    except BrowserTimeout:
        reason = "网页已有回应，但" if 200 in answered else ""
        return dict(state="待复核", reason=f"{reason}浏览器打开超过 {budget} 秒", late=True, **found)
    except Error as exc:
        message = str(exc).splitlines()[0][:200]
        return dict(state="不通" if any(code in message for code in DEAD) else "待复核",
                    reason=message, refused="ERR_HTTP_RESPONSE_CODE_FAILURE" in message, **found)
