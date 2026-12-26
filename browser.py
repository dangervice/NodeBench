"""Page check in a real browser. Every pool thread owns one Edge instance."""
import sys
import threading
import time

from nodes import HERE, same_site

sys.path.insert(0, str(HERE / "vendor"))
local = threading.local()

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


def get_browser():
    from playwright.sync_api import sync_playwright
    if getattr(local, "driver", None) is None:
        local.driver = sync_playwright().start()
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


def render(proxy, cfg):
    from playwright.sync_api import Error, TimeoutError as BrowserTimeout
    keyword, budget = cfg["keyword"], cfg["browser_timeout"]
    found = {}
    with get_browser().new_context(proxy={"server": proxy}) as context:
        page = context.new_page()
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
                return dict(state="待复核", reason=reason, excerpt=page.evaluate(EXCERPT), **found)
            if verdict == "challenge":
                return dict(state="待复核", reason="疑似验证页或拦截页", refused=True, excerpt=page.evaluate(EXCERPT), **found)
            return dict(state="可用", ms=round((time.monotonic() - start) * 1000), **found)
        except BrowserTimeout:
            return dict(state="待复核", reason=f"浏览器打开超过 {budget} 秒", **found)
        except Error as exc:
            message = str(exc).splitlines()[0][:200]
            return dict(state="不通" if any(code in message for code in DEAD) else "待复核",
                        reason=message, refused="ERR_HTTP_RESPONSE_CODE_FAILURE" in message, **found)
