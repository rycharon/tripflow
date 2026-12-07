"""Run the expanded local TripFlow product's user-facing acceptance scenarios."""

import argparse
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def initial_plan(page, city):
    page.get_by_role("button", name=f"填入{city}三日示例").click()
    page.get_by_role("button", name="生成行程", exact=True).click()
    expect(page.locator("#version")).to_have_text("v1", timeout=40000)


def trip_state(page, base):
    thread = parse_qs(urlsplit(page.url).query)["trip"][0]
    return page.request.get(f"{base}/api/trips/{thread}/state").json()


def extended(browser, base, captures):
    page = browser.new_page(viewport={"width": 1440, "height": 970})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base)
    expect(page.locator("#mode-text")).to_have_text("固定地图 · 固定模型")
    initial_plan(page, "苏州")
    expect(page.locator("#trip-title")).to_have_text("苏州 3 日行程")
    expect(page.locator("#trip-period")).to_contain_text("公交地铁")
    assert trip_state(page, base)["trip"]["intent"]["transport_mode"] == "transit"
    print("Suzhou transit planning passed.", flush=True)

    page.get_by_role("button", name="新建行程").click()
    initial_plan(page, "南京")
    before = trip_state(page, base)
    page.locator('[data-day="3"]').click()
    page.locator("#move-stop").select_option("美龄宫")
    page.locator("#move-day").select_option("1")
    page.get_by_role("button", name="跨日调整").click()
    expect(page.locator("#pending-title")).to_contain_text("跨日调整")
    expect(page.locator('[data-day="1"]')).to_have_attribute("data-affected", "true")
    expect(page.locator('[data-day="3"]')).to_have_attribute("data-affected", "true")
    page.locator('[data-day="1"]').click()
    expect(page.locator("#change-details .after")).to_contain_text("美龄宫")
    if captures:
        page.screenshot(path=captures / "cross-day.png", full_page=True)
    paused = trip_state(page, base)
    page.reload()
    expect(page.locator("#pending-title")).to_contain_text("跨日调整")
    assert trip_state(page, base)["run"]["pending"] == paused["run"]["pending"]
    page.get_by_role("button", name="接受调整").click()
    expect(page.locator("#version")).to_have_text("v2")
    after = trip_state(page, base)
    assert after["trip"]["days"][1] == before["trip"]["days"][1]
    assert any(s["name"] == "美龄宫" for s in after["trip"]["days"][0]["stops"])
    assert all(s["name"] != "美龄宫" for s in after["trip"]["days"][2]["stops"])
    print("Cross-day approval and recovery passed.", flush=True)

    page.get_by_role("button", name="开启监控").click()
    expect(page.get_by_role("button", name="关闭监控")).to_be_visible()
    expect(page.locator("#weather-list")).to_contain_text("第 2 天 · 小雨")
    page.reload()
    expect(page.get_by_role("button", name="关闭监控")).to_be_visible()
    expect(page.locator("#weather-list")).to_contain_text("第 2 天 · 小雨")
    page.get_by_role("button", name="关闭监控").click()
    expect(page.get_by_role("button", name="开启监控")).to_be_visible()

    page.locator('[data-day="2"]').click()
    page.locator("#delay-minutes").fill("90")
    page.get_by_role("button", name="报告延误").click()
    expect(page.locator("#version")).to_have_text("v3")
    delayed = trip_state(page, base)
    assert delayed["trip"]["days"][1]["constraints"]["start_at"] == "10:30"
    print("Weather watch and delayed planning passed.", flush=True)

    section = page.locator("#travel-services")
    for category, expected in (("lodging", "余量待核实"), ("transport", "12306"),
                               ("attractions", "南京博物院")):
        section.locator(f'[data-service="{category}"]').click()
        section.get_by_role("button", name="查询", exact=True).click()
        expect(section.locator("#service-results")).to_contain_text(expected)
    section.get_by_role("button", name="预订沙箱").click()
    section.get_by_role("button", name="创建沙箱订单").click()
    expect(section.locator("#service-results")).to_contain_text("待确认")
    section.get_by_role("button", name="确认预订").click()
    expect(section.locator("#service-results")).to_contain_text("已预订")
    section.get_by_role("button", name="模拟支付").click()
    expect(section.locator("#service-results")).to_contain_text("已模拟支付")
    page.reload()
    section.get_by_role("button", name="预订沙箱").click()
    expect(section.locator("#service-results")).to_contain_text("已模拟支付")
    section.get_by_role("button", name="模拟退款").click()
    expect(section.locator("#service-results")).to_contain_text("已模拟退款")
    if captures:
        section.screenshot(path=captures / "travel-sandbox.png")
    assert not errors, errors
    print("Travel lookup and sandbox checkout passed.", flush=True)
    page.close()


def copilot(browser, base):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base)
    initial_plan(page, "南京")
    before = trip_state(page, base)
    page.goto(f"{base}/copilot?trip={before['thread_id']}")
    expect(page.locator("#version")).to_have_text("v1")
    assert "/copilot" not in page.url
    page.locator("#message").fill("第2天南京博物院闭馆了，请找室内替代")
    page.get_by_role("button", name="生成调整方案").click()
    expect(page.get_by_role("button", name="接受调整")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="接受调整")).to_be_visible()
    page.get_by_role("button", name="接受调整").click()
    expect(page.locator("#version")).to_have_text("v2")
    final = trip_state(page, base)
    assert final["thread_id"] == before["thread_id"]
    assert final["trip"]["days"][0] == before["trip"]["days"][0]
    assert final["trip"]["days"][2] == before["trip"]["days"][2]
    expect(page.locator(".conversation-history")).to_contain_text("闭馆")
    assert not errors, errors
    print("CopilotKit and AG-UI use the same persisted trip.", flush=True)
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--captures", type=Path)
    parser.add_argument("--main-only", action="store_true")
    args = parser.parse_args()
    if args.captures:
        args.captures.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=args.browser, headless=True)
        try:
            extended(browser, args.url, args.captures)
            if not args.main_only:
                copilot(browser, args.url)
            mobile = browser.new_page(viewport={"width": 390, "height": 800}, is_mobile=True, has_touch=True)
            mobile.goto(args.url)
            expect(mobile.get_by_role("heading", name="出行服务")).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
