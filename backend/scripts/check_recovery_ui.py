"""Verify browser refresh and server-restart recovery against an isolated fixture app."""

import argparse
import asyncio
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import httpx
from playwright.sync_api import expect, sync_playwright
import uvicorn

from backend.app.main import Settings, create_app
from backend.app.schemas.trips import TripDraft
from backend.app.integrations.fixture import load_city_fixture


class DelayedExtractor:
    def __init__(self, delay):
        self.delay = delay

    async def extract(self, message, current):
        await asyncio.sleep(self.delay)
        return TripDraft(destination="南京", start_date="2027-01-16", days=3,
                         lodging=load_city_fixture("南京")["lodging"]["name"], pace="relaxed")


class LocalServer:
    def __init__(self, database, delay, port=0):
        app = create_app(Settings(db_path=str(database)), initial_model=DelayedExtractor(delay))
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", port))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        config = uvicorn.Config(app, log_level="critical", access_log=False, timeout_graceful_shutdown=0.1)
        self.server = uvicorn.Server(config)
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True)

    def start(self):
        self.thread.start()
        deadline = monotonic() + 10
        with httpx.Client(trust_env=False, timeout=1) as client:
            while monotonic() < deadline:
                try:
                    if client.get(self.url + "/api/health").is_success:
                        return
                except httpx.HTTPError:
                    pass
                sleep(0.05)
        raise AssertionError("Local recovery server failed to start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        self.socket.close()
        assert not self.thread.is_alive(), "Recovery server did not shut down"


def create_and_capture(page, base):
    page.get_by_role("button", name="填入南京三日示例").click()
    with page.expect_request(lambda request: request.url.endswith("/api/agui")) as sent:
        page.get_by_role("button", name="生成行程", exact=True).click()
    operation_id = sent.value.post_data_json["forwardedProps"]["operation_id"]
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = page.request.get(f"{base}/api/operations/{operation_id}")
        if response.ok and response.json()["status"] == "running":
            return operation_id, response.json()
        sleep(0.03)
    raise AssertionError("Operation was not reserved before the delayed workflow")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--captures", type=Path)
    args = parser.parse_args()
    root = Path(".tripflow").resolve()
    assert root.is_relative_to(Path.cwd().resolve())
    root.mkdir(exist_ok=True)
    if args.captures:
        args.captures.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="recovery-", dir=root) as directory:
        database = Path(directory) / "checkpoints.sqlite3"
        server = LocalServer(database, delay=3)
        server.start()
        try:
            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=args.browser, headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1360, "height": 940})
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(server.url)
                    expect(page.locator("#mode-text")).to_have_text("固定地图 · 固定模型")
                    first_id, before = create_and_capture(page, server.url)
                    page.reload()
                    expect(page.locator("#version")).to_have_text("v1", timeout=15000)
                    first = page.request.get(f"{server.url}/api/operations/{first_id}").json()
                    assert first["status"] == "completed"
                    assert first["thread_id"] == before["thread_id"]
                    assert first["run_id"] == before["run_id"]
                    assert len(first["snapshot"]["messages"]) == 2
                    print("Refreshing before the first snapshot recovers one original operation.", flush=True)

                    page.get_by_role("button", name="新建行程").click()
                    second_id, pending = create_and_capture(page, server.url)
                    port = int(server.url.rsplit(":", 1)[1])
                    server.stop()
                    server = LocalServer(database, delay=0, port=port)
                    server.start()
                    page.reload()
                    expect(page.get_by_role("button", name="继续执行", exact=True)).to_be_visible()
                    if args.captures:
                        page.screenshot(path=args.captures / "restart-pending.png", full_page=True)
                    page.get_by_role("button", name="继续执行", exact=True).click()
                    expect(page.locator("#version")).to_have_text("v1", timeout=15000)
                    final = page.request.get(f"{server.url}/api/operations/{second_id}").json()
                    assert final["status"] == "completed"
                    assert final["thread_id"] == pending["thread_id"]
                    assert final["run_id"] == pending["run_id"]
                    assert len(final["snapshot"]["messages"]) == 2
                    assert not errors, errors
                    print("Explicit recovery after a real server restart preserves identities and version.", flush=True)
                finally:
                    browser.close()
        finally:
            server.stop()


if __name__ == "__main__":
    main()
