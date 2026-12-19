"""Themes, layout at every width, keyboard use and accessibility, in a real browser."""

import json
from typing import Any, cast

import pytest
from playwright.sync_api import Browser, Page, expect

from e2e.support import THEMES, URL, WIDTHS, shot, token


def settle(page: Page) -> None:
    """Wait until entrance animations end, so contrast is measured on the final colours. (The page's policy
    forbids the string evaluation that wait_for_function uses, so this polls.)"""
    for _ in range(40):
        if page.evaluate("document.getAnimations().filter(a => a.playState === 'running').length") == 0:
            return
        page.wait_for_timeout(100)


def open_workspace(page: Page, path: str = "") -> None:
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer")
    if path:
        page.goto(f"{URL}/ui/#/{path}")


def test_the_theme_is_applied_before_the_first_paint_and_survives_a_reload(page: Page) -> None:
    page.add_init_script(
        "window.__first = null; new MutationObserver(() => {}).observe(document, {childList: true, subtree: true});"
        "document.addEventListener('readystatechange', () => { if (window.__first === null && document.documentElement.dataset.theme) window.__first = document.documentElement.dataset.theme; });"
    )
    open_workspace(page, "settings")
    page.get_by_role("radio", name="Paper").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "paper"
    page.reload()
    page.wait_for_selector(".view:not([hidden]) h1")
    assert page.evaluate("window.__first") == "paper"  # chosen before scripts and styles had run
    assert page.evaluate("document.documentElement.dataset.mode") == "light"


@pytest.mark.parametrize("theme", THEMES)
def test_every_theme_is_complete_readable_and_accessible(page: Page, theme: str) -> None:
    from axe_playwright_python.sync_playwright import Axe

    # WebKit reports axe-core's own injected style element against the page's policy; no other test, which
    # runs without axe, logs it, so the application itself applies no inline style.
    cast(Any, page).allowed.append("Refused to apply a stylesheet")

    page.add_init_script(f"localStorage.setItem('ere.theme', '{theme}')")
    open_workspace(page)
    assert page.evaluate("document.documentElement.dataset.theme") == theme
    settle(page)
    shot(page, f"theme-{theme}-welcome")
    result = Axe().run(
        page, options={"runOnly": {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]}}
    )
    assert result.violations_count == 0, json.dumps(
        [(v["id"], [n["target"] for n in v["nodes"]][:3]) for v in result.response["violations"]]
    )
    for view in ("library", "settings", "health"):
        page.goto(f"{URL}/ui/#/{view}")
        page.wait_for_selector(".view:not([hidden]) h1")
        settle(page)
        result = Axe().run(
            page, options={"runOnly": {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag22aa"]}}
        )
        assert result.violations_count == 0, f"{theme}/{view}: " + json.dumps(
            [(v["id"], [n["target"] for n in v["nodes"]][:3]) for v in result.response["violations"]]
        )


@pytest.mark.parametrize("width", WIDTHS)
def test_no_width_scrolls_sideways_or_clips_its_controls(
    browser: Browser, reachable: None, width: int
) -> None:
    mobile = width < 768
    context = browser.new_context(
        viewport={"width": width, "height": 900 if width > 500 else 700},
        is_mobile=mobile,
        has_touch=mobile,
        device_scale_factor=2 if mobile else 1,
    )
    page = context.new_page()
    open_workspace(page)
    for view in ("research", "compare", "library", "ingestion", "review", "health", "settings"):
        page.goto(f"{URL}/ui/#/{view}")
        page.wait_for_selector(".view:not([hidden]) h1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (
            f"{view} at {width}px scrolls sideways"
        )
        assert page.evaluate(
            "[...document.querySelectorAll('.view:not([hidden]) button, .view:not([hidden]) a, .view:not([hidden]) input')].every(e => { const r = e.getBoundingClientRect(); return r.width === 0 || (r.left >= -1 && r.right <= window.innerWidth + 1) })"
        ), f"{view} at {width}px clips a control"
        if width in (320, 390, 768, 1440, 2560):
            shot(page, f"w{width}-{view}")
    context.close()


def test_touch_targets_are_at_least_44_pixels_on_a_phone(browser: Browser, reachable: None) -> None:
    context = browser.new_context(viewport={"width": 390, "height": 760}, is_mobile=True, has_touch=True)
    page = context.new_page()
    open_workspace(page)
    small = page.evaluate("""[...document.querySelectorAll('button, a.nav-item, .segmented button, select, input[type=checkbox]')]
        .filter(e => e.offsetParent !== null).map(e => [e, e.getBoundingClientRect()]).filter(([e, r]) => r.width < 44 || r.height < 44)
        .map(([e]) => e.getAttribute('aria-label') || e.textContent.trim().slice(0, 20))""")
    assert small == [], f"under 44 px: {small}"
    context.close()


def test_the_sidebar_is_a_drawer_on_a_phone_and_the_keyboard_can_reach_everything(
    browser: Browser, reachable: None
) -> None:
    context = browser.new_context(viewport={"width": 390, "height": 760}, is_mobile=True, has_touch=True)
    page = context.new_page()
    open_workspace(page)
    expect(page.locator(".sidebar")).to_be_hidden()
    page.get_by_role("button", name="Toggle sidebar").tap()
    expect(page.locator(".sidebar")).to_be_visible()
    shot(page, "mobile-drawer")
    page.get_by_role("link", name="Library").tap()
    expect(page.locator(".sidebar")).to_be_hidden()  # choosing a place closes the drawer
    context.close()


def test_the_command_palette_opens_with_the_shortcut_filters_and_closes_with_escape(signed_in: Page) -> None:
    page = signed_in
    page.keyboard.press("Control+k")
    box = page.get_by_role("combobox", name="Search and commands")
    expect(box).to_be_focused()
    box.fill("emerald")
    page.keyboard.press("Enter")
    assert page.evaluate("document.documentElement.dataset.theme") == "emerald"
    page.keyboard.press("Control+k")
    page.keyboard.press("Escape")
    expect(page.locator(".palette")).to_have_count(0)


def test_reduced_motion_is_respected(browser: Browser, reachable: None) -> None:
    context = browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    open_workspace(page)
    assert page.evaluate("getComputedStyle(document.querySelector('.welcome')).animationDuration") in (
        "0s",
        "1e-05s",
        "0.00001s",
    )
    context.close()
