"""Exercise the local demo UI with Chromium and the real fixture API."""

import argparse
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def snapshot(page, base):
    thread = parse_qs(urlsplit(page.url).query)["trip"][0]
    response = page.request.get(f"{base}/api/trips/{thread}/state")
    assert response.ok
    return response.json()


def new_demo(page):
    page.get_by_role("button", name="填入南京三日示例").click()
    page.get_by_role("button", name="生成行程", exact=True).click()
    expect(page.locator("#version")).to_have_text("v1")


def take_screenshot(page, directory, name):
    if directory:
        page.screenshot(path=directory / name, full_page=True)


def run_desktop(browser, base, screenshots):
    page = browser.new_page(viewport={"width": 1440, "height": 980})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base)
    page.wait_for_load_state("networkidle")
    expect(page.locator("#mode-text")).to_have_text("固定地图 · 固定模型")
    expect(page.locator("#map-pins .pin")).to_have_count(11)
    take_screenshot(page, screenshots, "ui-home.png")
    new_demo(page)
    original = snapshot(page, base)

    page.locator('[data-day="2"]').click()
    stop = page.locator(".stop-button").first
    stop.click()
    key = stop.get_attribute("data-stop-key")
    expect(page.locator(f'#map-pins [data-stop-key="{key}"]')).to_have_attribute("aria-pressed", "true")

    page.get_by_role("button", name="模拟第 2 天闭馆").click()
    expect(page.locator("#pending-title")).to_contain_text("待确认")
    expect(page.locator("#version")).to_have_text("v1")
    expect(page.locator("#record-list")).to_contain_text("周边搜索")
    expect(page.locator("#record-list")).to_contain_text("规则校验")
    expect(page.locator("#change-details .after")).to_contain_text("六朝博物馆")
    paused = snapshot(page, base)
    assert paused["trip"] == original["trip"]
    page.get_by_role("button", name="查看替代草案").click()
    expect(page.locator("#timeline-list")).to_contain_text("六朝博物馆")
    expect(page.locator("#timeline-list")).not_to_contain_text("南京博物院")
    expect(page.locator("#map-pins .draft")).to_have_count(3)
    take_screenshot(page, screenshots, "ui-pending.png")

    page.reload()
    expect(page.locator("#pending-title")).to_contain_text("待确认")
    assert snapshot(page, base)["run"]["pending"] == paused["run"]["pending"]
    page.get_by_role("button", name="接受调整").click()
    expect(page.locator("#version")).to_have_text("v2")
    expect(page.locator("#session-status")).to_contain_text("已更新第 2 天")
    expect(page.locator("#budget-status")).to_have_text("待确认")
    expect(page.locator("#record-list")).to_contain_text("提交行程")
    final = snapshot(page, base)
    assert final["run"]["status"] == "completed"
    assert final["trip"]["days"][1] != original["trip"]["days"][1]
    for index in (0, 2):
        assert final["trip"]["days"][index] == original["trip"]["days"][index]
    page.reload()
    expect(page.locator("#version")).to_have_text("v2")
    take_screenshot(page, screenshots, "ui-approved.png")

    page.get_by_role("button", name="新建行程").click()
    new_demo(page)
    body = "第2天南京博物院临时闭馆，帮我找个顺路的室内景点"
    page.locator("#message").fill(body)
    with page.expect_request(lambda request: request.method == "POST" and request.url.endswith("/api/agui")) as request:
        page.get_by_role("button", name="生成调整方案").click()
    assert request.value.post_data_json["messages"][-1]["content"] == body
    assert request.value.post_data_json["forwardedProps"]["action"] == "replan"
    expect(page.locator("#pending-title")).to_contain_text("待确认")
    before_reject = snapshot(page, base)
    page.get_by_role("button", name="保留原行程").click()
    expect(page.locator("#session-status")).to_contain_text("保留原行程")
    assert snapshot(page, base)["trip"] == before_reject["trip"]
    assert snapshot(page, base)["version"] == 1

    page.get_by_role("button", name="新建行程").click()
    new_demo(page)
    page.locator("#message").fill("第2天下雨，想早点回酒店")
    page.get_by_role("button", name="生成调整方案").click()
    expect(page.locator("#pending-title")).to_have_text("需要补充信息")
    page.locator("#message").fill("15:00前回来")
    page.get_by_role("button", name="提交补充信息").click()
    expect(page.locator("#version")).to_have_text("v2")
    assert snapshot(page, base)["trip"]["days"][1]["constraints"]["return_by"] == "15:00"
    assert not errors, errors
    page.close()


def run_mobile(browser, base, screenshots):
    page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page.goto(base)
    page.wait_for_load_state("networkidle")
    new_demo(page)
    page.get_by_role("button", name="模拟第 2 天闭馆").click()
    expect(page.locator("#pending-title")).to_contain_text("待确认")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    take_screenshot(page, screenshots, "ui-mobile.png")
    page.close()


def run_failed_basemap(browser, base):
    page = browser.new_page()
    def map_config(route):
        response = route.fetch()
        demo = response.json()
        demo["map"] = {"key": "offline-test-key", "service_host": f"{base}/_AMapService"}
        route.fulfill(json=demo)
    page.route("**/api/demo", map_config)
    page.route("https://webapi.amap.com/**", lambda route: route.abort())
    page.goto(base)
    expect(page.locator("#map-layer")).to_contain_text("底图未加载")
    expect(page.locator("#map-pins .pin")).to_have_count(11)
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--browser", help="Path to an installed Chromium browser")
    parser.add_argument("--screenshots", type=Path, help="Optional screenshot directory")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    base = args.url.rstrip("/")
    with sync_playwright() as playwright:
        options = {"executable_path": args.browser} if args.browser else {}
        browser = playwright.chromium.launch(headless=True, **options)
        try:
            run_desktop(browser, base, args.screenshots)
            run_mobile(browser, base, args.screenshots)
            run_failed_basemap(browser, base)
        finally:
            browser.close()
    print("Passed desktop approvals/rejections, manual replan, clarification, mobile, and basemap fallback.")


if __name__ == "__main__":
    main()
