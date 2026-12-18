from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from app.config import STORAGE_STATE_PATH
from app.database import Database

logger = logging.getLogger(__name__)

WEIBO_LOGIN_URL = (
    "https://passport.weibo.com/sso/signin"
    "?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F"
)


class QRLoginManager:
    """On-demand headless Playwright manager for Weibo QR code login & session save.

    Runs Playwright's sync API in a dedicated worker thread so it works cleanly
    under any asyncio event loop (including Windows uvicorn --reload SelectorEventLoop)
    as well as Linux Docker.
    """

    def __init__(self, db: Database, storage_path: Path = STORAGE_STATE_PATH) -> None:
        self.db = db
        self.storage_path = storage_path
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._worker: threading.Thread | None = None

        self.status: str = "idle"  # idle | loading | waiting_scan | success | expired | error
        self.message: str = ""
        self.qr_image_b64: str = ""
        self.updated_at: str = ""

    def get_state(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "qr_image": f"data:image/png;base64,{self.qr_image_b64}" if self.qr_image_b64 else "",
            "updated_at": self.updated_at,
        }

    def _set_state(self, status: str, message: str, qr_b64: str | None = None) -> None:
        self.status = status
        self.message = message
        if qr_b64 is not None:
            self.qr_image_b64 = qr_b64
        self.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    async def start_login(self) -> dict[str, Any]:
        await self.cancel()

        with self._lock:
            self._stop_event = threading.Event()
            self._ready_event = threading.Event()
            self._set_state("loading", "正在启动无头浏览器并加载微博登录二维码...", "")
            self._worker = threading.Thread(
                target=self._run_qr_worker,
                args=(self._stop_event, self._ready_event),
                name="weibo-qr-login",
                daemon=True,
            )
            self._worker.start()

        # Wait up to 35s for QR image capture (or error) without blocking FastAPI event loop
        await asyncio.to_thread(self._ready_event.wait, 35.0)
        return self.get_state()

    def _capture_qr_image(self, page: Page) -> bytes | None:
        qr_selectors = [
            'img[src*="qr.weibo.cn"]',
            'img[src*="qrcode"]',
            'img[src*="qr"]',
            'img[alt*="二维码"]',
            '.LoginCard_qrcode img',
            '[class*="qrcode"] img',
            '[class*="Qrcode"] img',
            'canvas',
        ]
        # Wait up to 15s for the official Weibo QR image to render
        try:
            page.locator('img[src*="qr.weibo.cn"]').first.wait_for(
                state="visible", timeout=15000
            )
            time.sleep(0.5)
        except Exception:
            pass

        for selector in qr_selectors:
            try:
                loc = page.locator(selector).first
                if loc.count() > 0 and loc.is_visible():
                    box = loc.bounding_box()
                    if box and box["width"] >= 80 and box["height"] >= 80:
                        return loc.screenshot(type="png")
            except Exception:
                continue

        for modal_sel in ('[class*="LoginCard"]', '[class*="login"]', '.woo-modal-main'):
            try:
                loc = page.locator(modal_sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc.screenshot(type="png")
            except Exception:
                continue

        return page.screenshot(type="png")

    def _run_qr_worker(
        self, stop_event: threading.Event, ready_event: threading.Event
    ) -> None:
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                        locale="zh-CN",
                    )
                    page = context.new_page()
                    page.goto(WEIBO_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                    time.sleep(2.5)

                    if stop_event.is_set():
                        return

                    # Trigger login dialog if a login button is present
                    for selector in (
                        'button:has-text("登录/注册")',
                        'a:has-text("登录/注册")',
                        'button:has-text("立即登录")',
                    ):
                        try:
                            loc = page.locator(selector).first
                            if loc.count() > 0 and loc.is_visible():
                                loc.click()
                                time.sleep(2.0)
                                break
                        except Exception:
                            continue

                    qr_bytes = self._capture_qr_image(page)
                    if not qr_bytes:
                        self._set_state("error", "未能定位到微博登录二维码，请稍后重试", "")
                        ready_event.set()
                        return

                    b64 = base64.b64encode(qr_bytes).decode("ascii")
                    self._set_state(
                        "waiting_scan",
                        "请使用微博 App 扫描下方二维码并确认登录",
                        b64,
                    )
                    self.db.add_log("INFO", "auth", "已生成微博登录二维码，等待扫码")
                    ready_event.set()

                    # Poll up to 180 seconds for REAL logged-in Weibo session
                    # (Weibo visitor/guest sessions also set SUB=_2Ak..., so we must
                    # require leaving passport.weibo.com + real login cookies).
                    for _ in range(90):
                        if stop_event.is_set():
                            return
                        time.sleep(2.0)
                        if stop_event.is_set():
                            return

                        current_url = (page.url or "").lower()
                        cookies = context.cookies(["https://weibo.com", "https://passport.weibo.com"])
                        cookie_map = {c["name"]: c["value"] for c in cookies}
                        sub_val = cookie_map.get("SUB", "")
                        has_real_cookie = bool(
                            sub_val
                            and (
                                cookie_map.get("SSOLoginState")
                                or cookie_map.get("ALF")
                                or not sub_val.startswith("_2Ak")
                            )
                        )
                        left_login_page = (
                            "weibo.com" in current_url
                            and "passport.weibo.com" not in current_url
                            and "signin" not in current_url
                            and "visitor" not in current_url
                        )

                        if has_real_cookie and left_login_page:
                            time.sleep(2.0)
                            for target_url in ("https://weibo.com/", "https://s.weibo.com/"):
                                try:
                                    page.goto(
                                        target_url,
                                        wait_until="domcontentloaded",
                                        timeout=15000,
                                    )
                                    time.sleep(1.5)
                                except Exception:
                                    pass

                            context.storage_state(path=str(self.storage_path))
                            self.db.update_runtime_state(
                                logged_in=True,
                                paused=False,
                                pause_reason="",
                            )
                            self._set_state(
                                "success",
                                "扫码登录成功，已保存会话并释放浏览器内存！",
                                "",
                            )
                            self.db.add_log("INFO", "auth", "微博扫码登录成功，真实 Cookie 已保存")
                            return

                    self._set_state("expired", "二维码已超时，请重新点击获取二维码", "")
                    self.db.add_log("WARN", "auth", "扫码登录超时")
                finally:
                    browser.close()
        except Exception as exc:
            err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.exception("QR login worker failed")
            self._set_state("error", f"启动扫码登录失败: {err_detail}", "")
            self.db.add_log("ERROR", "auth", f"启动扫码登录失败: {err_detail}")
        finally:
            ready_event.set()

    async def cancel(self) -> None:
        with self._lock:
            self._stop_event.set()
            worker = self._worker
            self._worker = None

        if worker and worker.is_alive():
            await asyncio.to_thread(worker.join, 5.0)

        if self.status in ("loading", "waiting_scan"):
            self._set_state("idle", "已取消扫码", "")

    def import_cookie_string(self, cookie_header: str) -> tuple[bool, str]:
        """Fallback: import raw Cookie header string into storage_state.json."""
        cookies: list[dict[str, Any]] = []
        for part in cookie_header.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            name, value = name.strip(), value.strip()
            if not name:
                continue
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".weibo.com",
                    "path": "/",
                    "httpOnly": False,
                    "secure": True,
                    "sameSite": "Lax",
                }
            )

        names = {c["name"] for c in cookies}
        if "SUB" not in names:
            return False, "Cookie 中缺少关键字段 SUB，请复制完整的微博网页版 Cookie"

        state = {"cookies": cookies, "origins": []}
        self.storage_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.db.update_runtime_state(logged_in=True, paused=False, pause_reason="")
        self.db.add_log("INFO", "auth", "已手动导入微博 Cookie")
        return True, "Cookie 导入成功"
