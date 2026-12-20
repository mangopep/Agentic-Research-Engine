"""Browser performance, measured separately from model time. Cold and warm loads, layout stability, a long
conversation, repeated navigation. The long conversation is a labelled fixture, not research content.

Numbers are printed and written to test-logs/e2e-performance.json so a run can be compared; the assertions
are the targets from the delivery plan (LCP 2.5 s, CLS 0.1, no task over 200 ms on load) under the
conditions named in each test."""

import json
import statistics
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page

from e2e.support import ROOT, URL, token

OBSERVE = """
window.__perf = { lcp: 0, cls: 0, longTasks: [], events: [] };
new PerformanceObserver(l => { for (const e of l.getEntries()) window.__perf.lcp = e.startTime; }).observe({type: 'largest-contentful-paint', buffered: true});
new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) window.__perf.cls += e.value; }).observe({type: 'layout-shift', buffered: true});
new PerformanceObserver(l => { for (const e of l.getEntries()) window.__perf.longTasks.push(e.duration); }).observe({type: 'longtask', buffered: true});
new PerformanceObserver(l => { for (const e of l.getEntries()) window.__perf.events.push(e.duration); }).observe({type: 'event', durationThreshold: 16, buffered: true});
"""
REPORT = ROOT.parent / "test-logs" / "e2e-performance.json"


def record(name: str, values: dict[str, Any]) -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(REPORT.read_text()) if REPORT.exists() else {}
    data[name] = values
    REPORT.write_text(json.dumps(data, indent=1))
    print(name, values)


def chromium_only(browser: Browser) -> None:
    if browser.browser_type.name != "chromium":
        pytest.skip("performance observers and CDP throttling are Chromium features")


def load(context: BrowserContext) -> Page:
    page = context.new_page()
    page.add_init_script(OBSERVE)
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer")
    return page


def snapshot(page: Page) -> dict[str, Any]:
    page.wait_for_timeout(500)
    found: dict[str, Any] = page.evaluate(
        "({lcp: __perf.lcp, cls: __perf.cls, longTasks: __perf.longTasks, worstEvent: Math.max(0, ...__perf.events)})"
    )
    return found


def test_cold_and_warm_load_meet_the_targets_on_a_desktop(browser: Browser, reachable: None) -> None:
    chromium_only(browser)
    results: dict[str, Any] = {}
    context = browser.new_context(viewport={"width": 1440, "height": 900})  # empty cache: the cold load
    for label in ("cold", "warm"):  # the second page in the same context finds the files in the cache
        page = load(context)
        m = snapshot(page)
        sizes = page.evaluate("performance.getEntriesByType('resource').map(e => [e.name, e.transferSize])")
        m["files"] = len(sizes)
        m["transfer_kb"] = round(sum(s[1] for s in sizes) / 1024, 1)
        m["longest_task_ms"] = max(m["longTasks"] or [0])
        results[label] = {k: v for k, v in m.items() if k != "longTasks"}
        assert m["lcp"] <= 2500, f"{label} LCP {m['lcp']} ms"
        assert m["cls"] <= 0.1, f"{label} CLS {m['cls']}"
        assert m["longest_task_ms"] <= 200, f"{label}: a task blocked the page for {m['longest_task_ms']} ms"
        page.close()
    record("load-desktop", results)
    context.close()


def test_a_phone_with_a_throttled_cpu_and_network_still_loads_within_the_target(
    browser: Browser, reachable: None
) -> None:
    chromium_only(browser)
    context = browser.new_context(
        viewport={"width": 390, "height": 760}, is_mobile=True, has_touch=True, device_scale_factor=2
    )
    page = context.new_page()
    cdp = context.new_cdp_session(page)
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    cdp.send("Network.enable")
    cdp.send(
        "Network.emulateNetworkConditions",
        {
            "offline": False,
            "latency": 150,
            "downloadThroughput": 1.6 * 1024 * 1024 / 8,
            "uploadThroughput": 750 * 1024 / 8,
        },
    )
    page.add_init_script(OBSERVE)
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer", timeout=30000)
    m = snapshot(page)
    record(
        "load-phone-4xcpu-slow4g",
        {"lcp": m["lcp"], "cls": m["cls"], "longest_task_ms": max(m["longTasks"] or [0])},
    )
    assert m["lcp"] <= 2500, m
    assert m["cls"] <= 0.1, m
    context.close()


def conversation(turns: int) -> dict[str, Any]:
    """A fixture with the shape of stored history. Its text says so: it is never presented as research."""
    claim = {"text": "Fixture sentence for a scroll and memory test. [1]", "citations": [1]}
    cite = {
        "number": 1,
        "chunk_id": "fixture",
        "document_id": "d",
        "external_id": "FIXTURE",
        "title": "Performance fixture",
        "section": "Fixture",
        "page_start": 1,
        "page_end": 1,
        "numbers_unverified": False,
        "quote_allowed": True,
    }
    record_ = {
        "trace_id": "fixture",
        "status": "verified",
        "text": claim["text"],
        "claims": [claim] * 4,
        "citations": [cite],
        "violations": [],
        "attempts": 1,
        "model": "fixture",
        "prompt": "fixture",
        "retrieved": 1,
        "unverified_sources": 0,
        "note": "",
        "seconds": {"total": 1},
        "numbers_caution": False,
    }
    return {
        "id": "fixture-long",
        "kind": "research",
        "title": "Performance fixture (not research)",
        "updated": 1,
        "turns": [{"q": f"Fixture question {i}", "mode": "off", "record": record_} for i in range(turns)],
    }


def test_a_conversation_of_two_thousand_answers_keeps_the_page_small_and_scrolling_smooth(
    browser: Browser, reachable: None
) -> None:
    chromium_only(browser)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page.add_init_script(OBSERVE)
    page.add_init_script(
        f"try {{ localStorage.setItem('ere.history', JSON.stringify([{json.dumps(conversation(2000))}])); }} catch (e) {{}}"
    )
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer")
    stored = page.evaluate("JSON.parse(localStorage.getItem('ere.history') || '[]').length")
    if not stored:
        pytest.skip("this browser would not store a fixture this large")
    page.goto(f"{URL}/ui/#/research/fixture-long")
    page.wait_for_selector(".turn")
    shown = page.locator(".turn").count()
    nodes = page.evaluate("document.getElementsByTagName('*').length")
    assert shown <= 25, f"{shown} answers in the page at once"
    assert nodes < 6000, f"{nodes} DOM nodes"
    page.get_by_role("button", name="Show earlier questions").click()
    assert page.locator(".turn").count() <= 50
    frames = page.evaluate("""() => new Promise(resolve => {
        const times = []; let last = performance.now(); let n = 0;
        const step = now => { times.push(now - last); last = now; window.scrollBy(0, 40); if (++n < 90) requestAnimationFrame(step); else resolve(times.slice(5)); };
        requestAnimationFrame(step); })""")
    p95 = sorted(frames)[int(len(frames) * 0.95)]
    record(
        "scroll-long-conversation",
        {
            "turns_in_page": shown,
            "dom_nodes": nodes,
            "frame_p50_ms": round(statistics.median(frames), 1),
            "frame_p95_ms": round(p95, 1),
            "frames": len(frames),
        },
    )
    assert p95 < 50, (
        f"p95 frame {p95:.1f} ms while scrolling"
    )  # 20 FPS floor; the figure above is the evidence
    context.close()


def test_repeated_navigation_does_not_grow_memory_without_bound(browser: Browser, reachable: None) -> None:
    chromium_only(browser)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = load(context)
    cdp = context.new_cdp_session(page)

    def heap() -> float:
        cdp.send("HeapProfiler.collectGarbage")
        return (
            float(page.evaluate("performance.memory ? performance.memory.usedJSHeapSize : 0")) / 1024 / 1024
        )

    views = ["compare", "library", "ingestion", "review", "health", "settings", "research"]
    for _ in range(3):
        for v in views:
            page.goto(f"{URL}/ui/#/{v}")
            page.wait_for_selector(".view:not([hidden]) h1")
    start = heap()
    for _ in range(25):
        for v in views:
            page.goto(f"{URL}/ui/#/{v}")
            page.wait_for_selector(".view:not([hidden]) h1")
    end = heap()
    listeners = page.evaluate("document.getElementsByTagName('*').length")
    record(
        "navigation-memory",
        {
            "heap_mb_start": round(start, 1),
            "heap_mb_after_175_navigations": round(end, 1),
            "dom_nodes": listeners,
        },
    )
    assert end < start + 10, f"heap grew from {start:.1f} to {end:.1f} MB"
    context.close()
