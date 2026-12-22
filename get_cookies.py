import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
import uuid
import re
import tempfile
import shutil
import threading
from typing import Any
import httpx
from openpyxl import Workbook
from playwright.async_api import Browser, Playwright, TimeoutError as PlaywrightTimeoutError, async_playwright
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv(
    "SUPABASE_SERVICE_ROLE_KEY",
    os.getenv("SUPABASE_KEY", os.getenv("SUPABASE_ANON_KEY", "")),
).strip()
KEEP_ALIVE_HOST = os.getenv("KEEP_ALIVE_HOST", "0.0.0.0").strip()
KEEP_ALIVE_PORT = int(os.getenv("PORT", os.getenv("KEEP_ALIVE_PORT", "8080")))
MAX_CONCURRENT_LOGINS = int(os.getenv("MAX_CONCURRENT_LOGINS", "6"))
MAX_BATCH_CONCURRENCY = int(os.getenv("MAX_BATCH_CONCURRENCY", "4"))
PROXY_SERVER = os.getenv("PROXY_SERVER", "").strip()
PROXY_USERNAME = os.getenv("PROXY_USERNAME", "").strip()
PROXY_PASSWORD = os.getenv("PROXY_PASSWORD", "").strip()

BTN_GET_KEYBOARD = "Get Keyboard"
BTN_GET_FILE = "Get File"
BTN_SAVE_PASSWORD = "Save Password"
BTN_USE_SAVED_PW = "Use Saved Password"
BTN_CLEAR_PW = "Clear Saved Password"

BTN_PLATFORM_FB = "FB"
BTN_PLATFORM_IG = "IG"
BTN_MAIN_MENU = "Main Menu"
BTN_SWITCH_PLATFORM = "Switch Platform"
BTN_CANCEL = "Cancel"
MAX_LOGIN_ATTEMPTS = int(os.getenv("MAX_LOGIN_ATTEMPTS", "2"))

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_GET_KEYBOARD, BTN_GET_FILE],
        [BTN_SAVE_PASSWORD, BTN_CLEAR_PW],
    ],
    resize_keyboard=True,
)

PLATFORM_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_PLATFORM_FB, BTN_PLATFORM_IG],
        [BTN_MAIN_MENU],
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
)

EXTRACT_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_SWITCH_PLATFORM, BTN_MAIN_MENU],
        [BTN_GET_FILE],
    ],
    resize_keyboard=True,
)

ASK_PLATFORM, ASK_LOGIN, ASK_PASSWORD, ASK_NEW_SAVED_PW = range(4)

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-A165F) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Mobile Safari/537.36"
)

COOKIE_ORDER = ["datr", "sb", "ps_l", "ps_n", "m_pixel_ratio", "wd", "c_user", "fr", "xs"]

_http_client: httpx.AsyncClient | None = None
_playwright: Playwright | None = None
_browser: Browser | None = None
_browser_lock = asyncio.Lock()
_login_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOGINS)
_user_export_locks: dict[int, asyncio.Lock] = {}


def parse_login_identifiers(raw_text: str) -> list[str]:
    """Extract phone numbers / emails / UIDs from forwarded notes (ignores titles/headers/labels)."""
    items: list[str] = []
    seen: set[str] = set()
    ignore_prefixes = (
        "title:", "note:", "notes:", "header:", "subject:", "forwarded",
        "list:", "numbers:", "phones:", "accounts:", "fb:", "ig:",
    )
    for line in (raw_text or "").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if any(low.startswith(p) for p in ignore_prefixes):
            continue
        # Strip common bullet/numbering prefixes like "1. ", "- ", "* "
        cleaned = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s*", "", cleaned).strip()
        if not cleaned:
            continue
        parts = re.split(r"[;,\s]+", cleaned)
        for part in parts:
            token = part.strip().strip("`").strip("()[]{}").strip()
            if not token:
                continue
            # Keep emails, phone numbers (+digits or 6+ digits), or numeric UIDs
            is_email = "@" in token and "." in token
            digits_only = re.sub(r"\D", "", token)
            is_phone_or_uid = len(digits_only) >= 6 and re.fullmatch(r"[+\d\-().]+", token) is not None
            if not (is_email or is_phone_or_uid):
                continue
            norm = digits_only if (is_phone_or_uid and not is_email) else token
            if norm not in seen:
                seen.add(norm)
                items.append(token)
    return items


def _build_proxy_config() -> dict[str, str] | None:
    if not PROXY_SERVER:
        return None
    cfg: dict[str, str] = {"server": PROXY_SERVER}
    if PROXY_USERNAME:
        cfg["username"] = PROXY_USERNAME
    if PROXY_PASSWORD:
        cfg["password"] = PROXY_PASSWORD
    return cfg


def _get_user_export_lock(tg_user_id: int) -> asyncio.Lock:
    lock = _user_export_locks.get(tg_user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_export_locks[tg_user_id] = lock
    return lock


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=12.0,
            limits=httpx.Limits(max_keepalive_connections=30, max_connections=80),
        )
    return _http_client


async def get_shared_browser(headless: bool = True) -> Browser:
    global _playwright, _browser
    async with _browser_lock:
        if _playwright is None:
            _playwright = await async_playwright().start()
        if _browser is None or not _browser.is_connected():
            _browser = await _playwright.chromium.launch(
                headless=headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-default-apps",
                    "--disable-sync",
                    "--no-first-run",
                    "--disable-features=TranslateUI,BlinkGenPropertyTrees",
                    "--mute-audio",
                ],
            )
        return _browser


async def shutdown_shared_resources(app: Application) -> None:
    global _http_client, _playwright, _browser
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None
    if _browser is not None:
        try:
            await _browser.close()
        except Exception:
            pass
        _browser = None
    if _playwright is not None:
        try:
            await _playwright.stop()
        except Exception:
            pass
        _playwright = None


class _KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"OK - Cookie Extractor alive"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


def keep_alive(host: str = KEEP_ALIVE_HOST, port: int = KEEP_ALIVE_PORT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), _KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="keep-alive-http")
    thread.start()
    return server


def _supabase_headers(prefer: str = "return=representation") -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def _ensure_supabase_configured() -> None:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError(
            "Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY / SUPABASE_KEY environment variable."
        )


async def ensure_user_row(tg_user_id: int) -> None:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_users?on_conflict=tg_user_id"
    payload = {
        "tg_user_id": tg_user_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    client = get_http_client()
    resp = await client.post(
        url,
        headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
        json=payload,
    )
    resp.raise_for_status()


async def get_saved_password(tg_user_id: int) -> str:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_users"
    params = {"tg_user_id": f"eq.{tg_user_id}", "select": "saved_password", "limit": "1"}
    client = get_http_client()
    resp = await client.get(url, headers=_supabase_headers(), params=params)
    resp.raise_for_status()
    rows = resp.json()
    if rows and isinstance(rows, list):
        return str(rows[0].get("saved_password") or "").strip()
    return ""


async def set_saved_password(tg_user_id: int, password: str | None) -> None:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_users?on_conflict=tg_user_id"
    payload = {
        "tg_user_id": tg_user_id,
        "saved_password": password,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    client = get_http_client()
    resp = await client.post(
        url,
        headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
        json=payload,
    )
    resp.raise_for_status()


async def upsert_cookie_account(
    tg_user_id: int,
    fb_user_id: str,
    password: str,
    cookie_string: str,
    platform: str = "fb",
) -> int:
    _ensure_supabase_configured()
    platform_norm = (platform or "fb").strip().lower()
    client = get_http_client()
    payload = {
        "tg_user_id": tg_user_id,
        "fb_user_id": fb_user_id,
        "password": password,
        "cookie_string": cookie_string,
        "platform": platform_norm,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts?on_conflict=tg_user_id,platform,fb_user_id"
    resp = await client.post(
        url,
        headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
        json=payload,
    )
    if resp.status_code >= 400:
        # Fallback for legacy schemas without platform composite conflict key
        legacy_payload = {k: v for k, v in payload.items() if k != "platform"}
        legacy_url = f"{SUPABASE_URL}/rest/v1/cookie_accounts?on_conflict=tg_user_id,fb_user_id"
        resp = await client.post(
            legacy_url,
            headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
            json=legacy_payload,
        )
    resp.raise_for_status()

    count_url = f"{SUPABASE_URL}/rest/v1/cookie_accounts"
    headers = {
        **_supabase_headers("count=exact"),
        "Range": "0-0",
    }
    count_resp = await client.get(
        count_url,
        headers=headers,
        params={"tg_user_id": f"eq.{tg_user_id}", "select": "id"},
    )
    count_resp.raise_for_status()
    content_range = count_resp.headers.get("content-range", "")
    if "/" in content_range:
        total_part = content_range.split("/", 1)[1].strip()
        if total_part.isdigit():
            return int(total_part)
    rows = count_resp.json()
    return len(rows) if isinstance(rows, list) else 0


async def list_cookie_accounts(tg_user_id: int) -> list[dict[str, Any]]:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts"
    params = {
        "tg_user_id": f"eq.{tg_user_id}",
        "select": "id,platform,fb_user_id,password,cookie_string,updated_at",
        "order": "id.asc",
    }
    client = get_http_client()
    resp = await client.get(url, headers=_supabase_headers(), params=params)
    if resp.status_code >= 400:
        legacy_params = {
            "tg_user_id": f"eq.{tg_user_id}",
            "select": "id,fb_user_id,password,cookie_string,updated_at",
            "order": "id.asc",
        }
        resp = await client.get(url, headers=_supabase_headers(), params=legacy_params)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        return []
    for row in data:
        if not row.get("platform"):
            row["platform"] = "fb"
    return data


async def count_cookie_accounts(tg_user_id: int) -> int:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts"
    headers = {
        **_supabase_headers("count=exact"),
        "Range": "0-0",
    }
    client = get_http_client()
    resp = await client.get(
        url,
        headers=headers,
        params={"tg_user_id": f"eq.{tg_user_id}", "select": "id"},
    )
    resp.raise_for_status()
    content_range = resp.headers.get("content-range", "")
    if "/" in content_range:
        total_part = content_range.split("/", 1)[1].strip()
        if total_part.isdigit():
            return int(total_part)
    rows = resp.json()
    return len(rows) if isinstance(rows, list) else 0


async def delete_cookie_accounts(tg_user_id: int, row_ids: list[Any] | None = None) -> None:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts"
    params: dict[str, str] = {"tg_user_id": f"eq.{tg_user_id}"}
    if row_ids:
        clean_ids = ",".join(str(rid) for rid in row_ids if rid is not None)
        if clean_ids:
            params["id"] = f"in.({clean_ids})"
    client = get_http_client()
    resp = await client.delete(
        url,
        headers=_supabase_headers("return=minimal"),
        params=params,
    )
    resp.raise_for_status()


def _populate_cookie_sheet(ws, rows: list[dict[str, Any]]) -> None:
    ws.append(["User ID", "Password", "Full Cookies"])
    for acc in rows:
        ws.append([
            str(acc.get("fb_user_id") or ""),
            str(acc.get("password") or ""),
            str(acc.get("cookie_string") or ""),
        ])
    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 24
    ws.column_dimensions["C"].width = 85


def build_excel_bytes(accounts: list[dict[str, Any]]) -> BytesIO:
    fb_rows = [a for a in accounts if (a.get("platform") or "fb").lower() != "ig"]
    ig_rows = [a for a in accounts if (a.get("platform") or "fb").lower() == "ig"]

    wb = Workbook()
    ws_fb = wb.active
    ws_fb.title = "FB Cookies"
    _populate_cookie_sheet(ws_fb, fb_rows)

    ws_ig = wb.create_sheet(title="IG Cookies")
    _populate_cookie_sheet(ws_ig, ig_rows)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def format_cookie_string(cookies: list[dict]) -> str:
    cookie_map = {c["name"]: c["value"] for c in cookies}
    merged = {
        "ps_l": "1",
        "ps_n": "1",
        "m_pixel_ratio": "2.8125",
        "wd": "384x832",
        **cookie_map,
    }
    ordered = [k for k in COOKIE_ORDER if k in merged] + [
        k for k in merged if k not in COOKIE_ORDER
    ]
    return "; ".join(f"{k}={merged[k]}" for k in ordered)


def extract_user_id(cookies: list[dict], fallback_login: str) -> str:
    for c in cookies:
        if c.get("name") == "c_user" and str(c.get("value", "")).strip():
            return str(c["value"]).strip()
    digits = "".join(ch for ch in fallback_login if ch.isdigit())
    return digits if digits else fallback_login.strip()


def _md_code(val: str) -> str:
    clean = str(val or "").replace("`", "'")
    return f"`{clean}`"


async def _dismiss_modal_if_present(page, timeout_ms: int = 800) -> None:
    for _ in range(2):
        dialog = page.locator("div[role='dialog'][aria-modal='true']").first
        try:
            if await dialog.count() == 0 or not await dialog.is_visible(timeout=150):
                return
        except Exception:
            return

        close_candidates = dialog.locator(
            "button[aria-label*='Close' i], "
            "button[aria-label*='Dismiss' i], "
            "div[role='button'][aria-label*='Close' i], "
            "button:has-text('Not now'), "
            "button:has-text('Decline'), "
            "button:has-text('Cancel')"
        )
        clicked_close = False
        try:
            count = await close_candidates.count()
            for i in range(count):
                btn = close_candidates.nth(i)
                try:
                    if await btn.is_visible(timeout=120):
                        await btn.click(timeout=900)
                        await dialog.wait_for(state="hidden", timeout=timeout_ms)
                        clicked_close = True
                        break
                except Exception:
                    continue
        except Exception:
            pass

        if not clicked_close:
            try:
                await page.keyboard.press("Escape")
                await dialog.wait_for(state="hidden", timeout=700)
            except Exception:
                pass


async def clear_chromium_context_data(context, page=None) -> None:
    """Clear cookies, web storage, IndexedDB, cache, and CDP browsing data after extraction."""
    try:
        await context.clear_cookies()
    except Exception:
        pass
    if page is not None:
        try:
            await page.evaluate(
                """() => {
                    try { localStorage.clear(); } catch (e) {}
                    try { sessionStorage.clear(); } catch (e) {}
                    try {
                        if (window.indexedDB && indexedDB.databases) {
                            indexedDB.databases().then(dbs => {
                                (dbs || []).forEach(db => {
                                    if (db && db.name) {
                                        try { indexedDB.deleteDatabase(db.name); } catch (e) {}
                                    }
                                });
                            });
                        }
                    } catch (e) {}
                    try {
                        if (window.caches && caches.keys) {
                            caches.keys().then(keys => keys.forEach(k => caches.delete(k)));
                        }
                    } catch (e) {}
                }"""
            )
        except Exception:
            pass
        try:
            cdp = await context.new_cdp_session(page)
            try:
                await cdp.send("Network.clearBrowserCache")
                await cdp.send("Network.clearBrowserCookies")
                await cdp.send("Storage.clearDataForOrigin", {
                    "origin": "*",
                    "storageTypes": "all",
                })
            finally:
                try:
                    await cdp.detach()
                except Exception:
                    pass
        except Exception:
            pass


def cleanup_chromium_temp_dirs(profile_dir: str | None = None) -> None:
    """Remove only the specific task's temporary Chromium directory (safe under concurrency)."""
    if profile_dir and os.path.isdir(profile_dir):
        try:
            shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception:
            pass


async def fetch_fb_cookies(email: str, password: str, headless: bool = True) -> dict:
    task_tmp = os.path.join(tempfile.gettempdir(), f"fb_ctx_{uuid.uuid4().hex}")
    os.makedirs(task_tmp, exist_ok=True)
    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        proxy_cfg = _build_proxy_config()
        context = await browser.new_context(
            user_agent=MOBILE_UA,
            viewport={"width": 384, "height": 832},
            device_scale_factor=2.8125,
            is_mobile=True,
            has_touch=True,
            locale="en-US",
            service_workers="block",
            proxy=proxy_cfg,
        )

        blocked_substrings = (
            "google-analytics",
            "googletagmanager",
            "doubleclick",
            "fbevents",
            "pixel",
            "analytics",
            "logging",
            "/tr/",
            "/gen_204",
        )

        async def route_handler(route):
            req = route.request
            if req.resource_type in {"image", "media", "font", "stylesheet"}:
                await route.abort()
                return
            url_lower = req.url.lower()
            if any(b in url_lower for b in blocked_substrings):
                await route.abort()
                return
            await route.continue_()

        await context.route("**/*", route_handler)
        page = await context.new_page()
        page.set_default_timeout(5000)

        auth_posts: list[str] = []

        def _on_response(resp):
            try:
                req = resp.request
                if req.method == "POST":
                    u = req.url.lower()
                    if any(skip in u for skip in ("wbloks/log", "/a/bz", "gen_204", "/tr/")):
                        return
                    if "login" in u or "auth" in u or "authenticate" in u:
                        auth_posts.append(f"{resp.status}:{req.url.split('?')[0][-45:]}")
            except Exception:
                pass

        page.on("response", _on_response)

        async def _click_skip_if_app_wall() -> None:
            for sel in (
                "a:has-text('Skip')",
                "button:has-text('Skip')",
                "div[role='button']:has-text('Skip')",
                "button[data-cookiebanner='accept_button']",
                "button:has-text('Allow all cookies')",
                "button:has-text('Accept All')",
            ):
                loc = page.locator(sel).first
                try:
                    if await loc.is_visible(timeout=250):
                        await loc.click(timeout=1000)
                        await asyncio.sleep(0.3)
                except Exception:
                    pass

        try:
            start_urls = [
                "https://mbasic.facebook.com/login/",
                "https://m.facebook.com/login/",
            ]
            loaded = False
            for start_url in start_urls:
                try:
                    await page.goto(start_url, wait_until="domcontentloaded", timeout=12000)
                    await _click_skip_if_app_wall()
                    await _dismiss_modal_if_present(page)
                    email_check = page.locator(
                        "input[name='email'], input#m_login_email, input[type='email'], input[name='username']"
                    ).first
                    if await email_check.count() > 0:
                        loaded = True
                        break
                except Exception:
                    continue

            if not loaded:
                await page.goto("https://m.facebook.com/", wait_until="domcontentloaded", timeout=12000)
                await _click_skip_if_app_wall()
                await _dismiss_modal_if_present(page)

            email_box = page.locator(
                "input[name='email'], input#m_login_email, input[aria-label*='Mobile number' i], input[type='email']"
            ).filter(has_not=page.locator("[role='dialog'] input")).first
            pass_box = page.locator(
                "input[name='pass'], input#m_login_password, input[type='password']"
            ).filter(has_not=page.locator("[role='dialog'] input")).first

            await email_box.wait_for(state="visible", timeout=7000)
            await email_box.fill(email)
            await pass_box.fill(password)

            await _dismiss_modal_if_present(page)

            login_btn = page.locator(
                "button[name='login'], "
                "input[name='login'], "
                "button[type='submit'], "
                "input[type='submit'], "
                "button:has-text('Log in'), "
                "div[role='button']:has-text('Log in')"
            ).filter(
                has_not=page.locator('img[src^="data:image/gif"]')
            ).filter(
                has_not=page.locator("[role='dialog'] [role='button'], [role='dialog'] button")
            ).first

            await login_btn.wait_for(state="visible", timeout=7000)
            await login_btn.scroll_into_view_if_needed(timeout=2000)
            await _dismiss_modal_if_present(page)
            try:
                await login_btn.click(timeout=3500)
            except PlaywrightTimeoutError:
                await _dismiss_modal_if_present(page)
                try:
                    await login_btn.click(timeout=2500)
                except Exception:
                    await pass_box.press("Enter")

            cookies: list[dict] = []
            for _ in range(55):
                cookies = await context.cookies()
                names = {c["name"] for c in cookies}
                if "c_user" in names and "xs" in names:
                    break
                cur_url = (page.url or "").lower()
                if "/checkpoint" in cur_url or "login_error" in cur_url or "recover" in cur_url:
                    break
                if "download" in cur_url or "app_wall" in cur_url:
                    await _click_skip_if_app_wall()
                if "wtsid=rdr_" in cur_url and auth_posts and ("c_user" in names or "checkpoint" in cur_url):
                    await asyncio.sleep(0.5)
                    cookies = await context.cookies()
                    break
                await asyncio.sleep(0.12)

            names = {c["name"] for c in cookies}
            has_session = "c_user" in names and "xs" in names
            c_user_val = next((str(c.get("value", "")).strip() for c in cookies if c.get("name") == "c_user" and str(c.get("value", "")).strip()), "")
            detail_url = page.url
            if not has_session:
                post_info = f"posts={','.join(auth_posts[-2:])}" if auth_posts else "posts=NONE"
                try:
                    body_txt = " ".join((await page.inner_text("body")).split())
                    detail_url = f"{page.url} | {post_info} | {body_txt[:95]}"
                except Exception:
                    detail_url = f"{page.url} | {post_info}"
            return {
                "url": detail_url,
                "has_session": has_session,
                "found_uid": c_user_val,
                "fb_user_id": c_user_val or extract_user_id(cookies, email),
                "cookie_string": format_cookie_string(cookies) if has_session else "",
            }
        finally:
            await clear_chromium_context_data(context, page)
            try:
                await page.close()
            except Exception:
                pass
            await context.close()
            cleanup_chromium_temp_dirs(task_tmp)


def format_ig_cookie_string(cookies: list[dict]) -> str:
    cookie_map = {c["name"]: c["value"] for c in cookies if c.get("name")}
    order = ["mid", "ig_did", "csrftoken", "ds_user_id", "sessionid", "rur"]
    ordered_keys = [k for k in order if k in cookie_map] + [
        k for k in cookie_map if k not in order
    ]
    return "; ".join(f"{k}={cookie_map[k]}" for k in ordered_keys)


def extract_ig_user_id(cookies: list[dict], fallback_login: str) -> str:
    for c in cookies:
        if c.get("name") == "ds_user_id" and str(c.get("value", "")).strip():
            return str(c["value"]).strip()
    digits = "".join(ch for ch in fallback_login if ch.isdigit())
    return digits if digits else fallback_login.strip()


async def fetch_ig_cookies(username: str, password: str, headless: bool = True) -> dict:
    task_tmp = os.path.join(tempfile.gettempdir(), f"ig_ctx_{uuid.uuid4().hex}")
    os.makedirs(task_tmp, exist_ok=True)
    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        proxy_cfg = _build_proxy_config()
        context = await browser.new_context(
            user_agent=MOBILE_UA,
            viewport={"width": 384, "height": 832},
            device_scale_factor=2.8125,
            is_mobile=True,
            has_touch=True,
            locale="en-US",
            service_workers="block",
            proxy=proxy_cfg,
        )

        blocked_substrings = (
            "google-analytics",
            "googletagmanager",
            "doubleclick",
            "fbevents",
            "pixel",
            "analytics",
            "logging",
            "/tr/",
            "/gen_204",
        )

        async def route_handler(route):
            req = route.request
            if req.resource_type in {"image", "media", "font", "stylesheet"}:
                await route.abort()
                return
            url_lower = req.url.lower()
            if any(b in url_lower for b in blocked_substrings):
                await route.abort()
                return
            await route.continue_()

        await context.route("**/*", route_handler)
        page = await context.new_page()
        page.set_default_timeout(6000)

        try:
            await page.goto("https://www.instagram.com/accounts/login/", wait_until="domcontentloaded", timeout=15000)

            cookie_btns = page.locator(
                "button:has-text('Allow all cookies'), "
                "button:has-text('Accept All'), "
                "button:has-text('Decline optional cookies')"
            ).first
            try:
                if await cookie_btns.is_visible(timeout=600):
                    await cookie_btns.click(timeout=1200)
            except PlaywrightTimeoutError:
                pass

            user_box = page.locator(
                "input[name='username'], input[aria-label*='username' i], input[aria-label*='phone' i]"
            ).first
            pass_box = page.locator(
                "input[name='password'], input[type='password']"
            ).first

            await user_box.wait_for(state="visible", timeout=8000)
            await user_box.fill(username)
            await pass_box.fill(password)

            submit_btn = page.locator(
                "button[type='submit'], button:has-text('Log in')"
            ).first
            try:
                await submit_btn.click(timeout=3500)
            except Exception:
                await pass_box.press("Enter")

            cookies: list[dict] = []
            for _ in range(60):
                cookies = await context.cookies()
                names = {c["name"] for c in cookies}
                if "sessionid" in names:
                    break
                cur_url = (page.url or "").lower()
                if "challenge" in cur_url or "two_factor" in cur_url or "checkpoint" in cur_url:
                    break
                await asyncio.sleep(0.15)

            names = {c["name"] for c in cookies}
            has_session = "sessionid" in names
            ds_uid_val = next((str(c.get("value", "")).strip() for c in cookies if c.get("name") == "ds_user_id" and str(c.get("value", "")).strip()), "")
            return {
                "url": page.url,
                "has_session": has_session,
                "found_uid": ds_uid_val,
                "fb_user_id": ds_uid_val or extract_ig_user_id(cookies, username),
                "cookie_string": format_ig_cookie_string(cookies) if has_session else "",
            }
        finally:
            await clear_chromium_context_data(context, page)
            try:
                await page.close()
            except Exception:
                pass
            await context.close()
            cleanup_chromium_temp_dirs(task_tmp)


async def send_or_edit_result(
    status_msg,
    update: Update,
    text: str,
    parse_mode: str | None = None,
) -> None:
    try:
        await status_msg.edit_text(text, parse_mode=parse_mode)
    except Exception:
        try:
            if parse_mode:
                await status_msg.edit_text(text)
                return
        except Exception:
            pass
        if update.effective_message:
            try:
                await update.effective_message.reply_text(
                    text,
                    reply_markup=MAIN_KEYBOARD,
                    parse_mode=parse_mode,
                )
            except Exception:
                await update.effective_message.reply_text(text, reply_markup=MAIN_KEYBOARD)


def _classify_failure_reason(url_or_err: str) -> str:
    low = (url_or_err or "").lower()
    if not low:
        return "no_response"
    if "checkpoint" in low or "two_factor" in low or "challenge" in low:
        return "checkpoint/2fa"
    if "recover" in low or "identify" in low:
        return "account_recovery"
    if "wtsid=rdr_" in low:
        return "redirect_bounce_or_auth_reject"
    if "login_error" in low or "error" in low:
        return "login_error"
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if "net::" in low or "err_" in low or "connection" in low:
        return "network_error"
    return "no_session_cookie"


async def _process_single_identifier(
    update: Update,
    email: str,
    password: str,
    platform_norm: str,
) -> None:
    label = "IG" if platform_norm == "ig" else "FB"
    failed_list = context_failed_list = None
    status_msg = await update.effective_message.reply_text(
        f"Logging in ({label}) for {email} (attempt 1/{MAX_LOGIN_ATTEMPTS})...",
        reply_markup=EXTRACT_KEYBOARD,
    )

    last_result: dict[str, Any] = {"url": "", "has_session": False, "found_uid": "", "fb_user_id": email, "cookie_string": ""}
    found_uid_early = ""

    for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
        if attempt > 1:
            try:
                await status_msg.edit_text(
                    f"Retrying ({label}) for {email} (attempt {attempt}/{MAX_LOGIN_ATTEMPTS})...",
                )
            except Exception:
                pass
        try:
            if platform_norm == "ig":
                result = await fetch_ig_cookies(username=email, password=password, headless=True)
            else:
                result = await fetch_fb_cookies(email=email, password=password, headless=True)
            last_result = result
            if result.get("found_uid"):
                found_uid_early = str(result["found_uid"]).strip()
            if result.get("has_session") and result.get("cookie_string"):
                tg_user_id = update.effective_user.id if update.effective_user else 0
                total_in_file = await upsert_cookie_account(
                    tg_user_id=tg_user_id,
                    fb_user_id=found_uid_early or result["fb_user_id"],
                    password=password,
                    cookie_string=result["cookie_string"],
                    platform=platform_norm,
                )
                uid_md = _md_code(found_uid_early or result["fb_user_id"])
                cookie_md = _md_code(result["cookie_string"])
                msg = (
                    f"Logged in ({label}) & saved to Supabase\n"
                    f"Total IDs in file: {total_in_file}\n"
                    f"User ID: {uid_md}\n\n"
                    f"Full Cookie:\n{cookie_md}"
                )
                await send_or_edit_result(status_msg, update, msg, parse_mode="Markdown")
                return
            # Stop retrying immediately if user ID was found or FB bounced with wtsid/checkpoint/recover
            cur_low = str(result.get("url") or "").lower()
            if found_uid_early or any(k in cur_low for k in ("wtsid=rdr_", "/checkpoint", "recover", "two_factor")):
                break
        except Exception as exc:
            last_result = {"url": str(exc), "has_session": False, "found_uid": found_uid_early, "fb_user_id": found_uid_early or email, "cookie_string": ""}

        if attempt < MAX_LOGIN_ATTEMPTS:
            await asyncio.sleep(1.5)

    # Save failed identifier in user_data for reference
    try:
        failed_list = getattr(update, "_failed_cache", None)
    except Exception:
        failed_list = None
    _ = failed_list, context_failed_list
    reason = _classify_failure_reason(str(last_result.get("url") or ""))
    uid_line = f"\nDetected UID: {_md_code(found_uid_early)}" if found_uid_early else ""
    url_val = str(last_result.get("url") or "").strip()
    url_line = f"\nFinal URL/Detail: {_md_code(url_val[:180])}" if url_val else ""
    await send_or_edit_result(
        status_msg,
        update,
        (
            f"We could not find cookie for this phone number ({email}), please retry after a while.\n"
            f"Reason: `{reason}` (attempts: {MAX_LOGIN_ATTEMPTS})"
            f"{uid_line}{url_line}"
        ),
        parse_mode="Markdown",
    )


async def run_and_save_cookies(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    email: str,
    password: str,
    platform: str = "fb",
) -> None:
    platform_norm = (platform or "fb").strip().lower()
    label = "IG" if platform_norm == "ig" else "FB"
    identifiers = parse_login_identifiers(email) or [email.strip()]
    failed_store: list[dict[str, str]] = context.user_data.setdefault("failed_logins", [])
    seen_failed = {(f.get("platform"), f.get("identifier")) for f in failed_store if isinstance(f, dict)}
    failed_lock = asyncio.Lock()
    batch_sem = asyncio.Semaphore(MAX_BATCH_CONCURRENCY)
    succeeded: list[str] = []
    failed: list[str] = []
    stats_lock = asyncio.Lock()

    async def _worker(ident: str) -> None:
        async with batch_sem:
            before_accounts = set()
            tg_user_id = update.effective_user.id if update.effective_user else 0
            try:
                existing = await list_cookie_accounts(tg_user_id)
                before_accounts = {
                    (str(a.get("platform") or "fb").lower(), str(a.get("fb_user_id") or ""))
                    for a in existing
                }
            except Exception:
                pass

            await _process_single_identifier(update, ident, password, platform_norm)

            saved_ok = False
            try:
                after = await list_cookie_accounts(tg_user_id)
                after_pairs = {
                    (str(a.get("platform") or "fb").lower(), str(a.get("fb_user_id") or ""))
                    for a in after
                }
                new_pairs = after_pairs - before_accounts
                saved_ok = bool(new_pairs) or any(
                    (a.get("platform") or "fb").lower() == platform_norm
                    and (str(a.get("fb_user_id") or "") == ident or ident in str(a.get("cookie_string") or ""))
                    for a in after
                )
            except Exception:
                saved_ok = False

            async with stats_lock:
                if saved_ok:
                    succeeded.append(ident)
                else:
                    failed.append(ident)
                    async with failed_lock:
                        key = (platform_norm, ident)
                        if key not in seen_failed:
                            seen_failed.add(key)
                            failed_store.append({"platform": platform_norm, "identifier": ident})

    await asyncio.gather(*(_worker(ident) for ident in identifiers), return_exceptions=True)

    if len(identifiers) > 1 and update.effective_message:
        summary_lines = [
            f"Batch complete ({label}) - {len(succeeded)}/{len(identifiers)} saved",
        ]
        if failed:
            summary_lines.append("Failed / retry later: " + ", ".join(failed[:15]))
            if len(failed) > 15:
                summary_lines.append(f"...and {len(failed) - 15} more")
        await update.effective_message.reply_text(
            "\n".join(summary_lines),
            reply_markup=EXTRACT_KEYBOARD,
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    try:
        await ensure_user_row(update.effective_user.id)
        has_pw = bool(await get_saved_password(update.effective_user.id))
    except Exception:
        has_pw = False

    pw_status = "Saved in Supabase" if has_pw else "Not set"
    await update.message.reply_text(
        f"Cookie Extractor ready! Use the buttons below:\n"
        f"• {BTN_GET_KEYBOARD}: Add an account & extract cookies\n"
        f"• {BTN_GET_FILE}: Download Excel & clear exported rows from Supabase\n"
        f"• {BTN_SAVE_PASSWORD}: Save a default password ({pw_status})\n"
        f"• {BTN_CLEAR_PW}: Remove your saved password",
        reply_markup=MAIN_KEYBOARD,
    )


async def begin_cookie_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    context.user_data.pop("pending_login", None)
    context.user_data.pop("pending_platform", None)
    await update.message.reply_text(
        "Choose platform:",
        reply_markup=PLATFORM_KEYBOARD,
    )
    return ASK_PLATFORM


async def receive_platform(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return ASK_PLATFORM
    raw = update.message.text.strip()
    choice = raw.upper()
    if choice == BTN_CANCEL.upper() or "CANCEL" in choice:
        return await cancel_command(update, context)
    if choice in {"FB", "FACEBOOK"} or choice.startswith("FB ") or "FACEBOOK" in choice:
        context.user_data["pending_platform"] = "fb"
    elif choice in {"IG", "INSTAGRAM"} or choice.startswith("IG ") or "INSTAGRAM" in choice:
        context.user_data["pending_platform"] = "ig"
    else:
        await update.message.reply_text(
            "Tap FB or IG:",
            reply_markup=PLATFORM_KEYBOARD,
        )
        return ASK_PLATFORM

    label = "IG" if context.user_data["pending_platform"] == "ig" else "FB"
    prompt = (
        f"{label} mode active. Forward your note or send IG username / email / phone "
        f"(one by one or one per line), or tap {BTN_SWITCH_PLATFORM} / {BTN_MAIN_MENU}:"
        if context.user_data["pending_platform"] == "ig"
        else f"{label} mode active. Forward your note or send Phone number / Email / UID "
        f"(one by one or one per line), or tap {BTN_SWITCH_PLATFORM} / {BTN_MAIN_MENU}:"
    )
    await update.message.reply_text(prompt, reply_markup=EXTRACT_KEYBOARD)
    return ASK_LOGIN


async def begin_save_password_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    await update.message.reply_text(
        "Enter the default Password you want to save in Supabase:",
        reply_markup=MAIN_KEYBOARD,
    )
    return ASK_NEW_SAVED_PW


async def receive_new_saved_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return ASK_NEW_SAVED_PW

    new_pw = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if not new_pw:
        await update.effective_message.reply_text(
            "Password cannot be empty. Please enter a password:",
            reply_markup=MAIN_KEYBOARD,
        )
        return ASK_NEW_SAVED_PW

    try:
        await set_saved_password(update.effective_user.id, new_pw)
    except Exception as exc:
        await update.effective_message.reply_text(
            f"Failed to save password to Supabase: {exc}",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    await update.effective_message.reply_text(
        f"Password saved in Supabase! Next time you tap {BTN_GET_KEYBOARD}, it will be reused automatically.",
        reply_markup=MAIN_KEYBOARD,
    )
    return ConversationHandler.END


async def clear_saved_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    try:
        await set_saved_password(update.effective_user.id, None)
        await update.message.reply_text(
            "Saved password cleared from Supabase.",
            reply_markup=MAIN_KEYBOARD,
        )
    except Exception as exc:
        await update.message.reply_text(
            f"Failed to clear saved password: {exc}",
            reply_markup=MAIN_KEYBOARD,
        )


async def send_excel_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    tg_user_id = update.effective_user.id
    async with _get_user_export_lock(tg_user_id):
        try:
            accounts = await list_cookie_accounts(tg_user_id)
        except Exception as exc:
            await update.message.reply_text(
                f"Failed to read cookies from Supabase: {exc}",
                reply_markup=MAIN_KEYBOARD,
            )
            return

        if not accounts:
            await update.message.reply_text(
                f"No saved accounts in Supabase yet. Tap {BTN_GET_KEYBOARD} first.",
                reply_markup=MAIN_KEYBOARD,
            )
            return

        excel_buf = await asyncio.to_thread(build_excel_bytes, accounts)
        filename = f"cookies_{tg_user_id}.xlsx"
        row_ids = [acc.get("id") for acc in accounts if acc.get("id") is not None]
        id_count = len(accounts)

        try:
            await update.message.reply_document(
                document=excel_buf,
                filename=filename,
                caption=f"Total IDs in file: {id_count}",
                reply_markup=MAIN_KEYBOARD,
            )
        except Exception as exc:
            await update.message.reply_text(
                f"Failed to send Excel file (records were NOT deleted from Supabase): {exc}",
                reply_markup=MAIN_KEYBOARD,
            )
            return

        try:
            await delete_cookie_accounts(tg_user_id, row_ids=row_ids)
        except Exception as exc:
            await update.message.reply_text(
                f"File sent, but failed to delete records from Supabase: {exc}",
                reply_markup=MAIN_KEYBOARD,
            )


async def receive_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.effective_user:
        return ASK_LOGIN

    raw_text = (update.message.text or update.message.caption or "").strip()
    if not raw_text:
        return ASK_LOGIN

    text = raw_text
    if text == BTN_MAIN_MENU:
        return await cancel_command(update, context)
    if text == BTN_SWITCH_PLATFORM:
        await update.message.reply_text("Choose platform:", reply_markup=PLATFORM_KEYBOARD)
        return ASK_PLATFORM
    if text == BTN_GET_FILE:
        await send_excel_file(update, context)
        return ASK_LOGIN
    if text == BTN_GET_KEYBOARD:
        return await begin_cookie_flow(update, context)
    if text == BTN_SAVE_PASSWORD:
        return await begin_save_password_flow(update, context)

    platform = context.user_data.get("pending_platform", "fb")

    try:
        saved_pw = await get_saved_password(update.effective_user.id)
    except Exception as exc:
        await update.message.reply_text(
            f"Supabase lookup error: {exc}",
            reply_markup=EXTRACT_KEYBOARD,
        )
        return ASK_LOGIN

    if saved_pw:
        asyncio.create_task(run_and_save_cookies(update, context, email=text, password=saved_pw, platform=platform))
        return ASK_LOGIN

    existing_pending = context.user_data.get("pending_login", "").strip()
    if existing_pending:
        merged_items = parse_login_identifiers(existing_pending + "\n" + text)
        context.user_data["pending_login"] = "\n".join(merged_items) if merged_items else text
        await update.message.reply_text(
            f"Added to pending queue ({len(merged_items)} items). Enter your Password to run them:",
            reply_markup=EXTRACT_KEYBOARD,
        )
    else:
        context.user_data["pending_login"] = text
        await update.message.reply_text(
            "Now enter your Password:",
            reply_markup=EXTRACT_KEYBOARD,
        )
    return ASK_PASSWORD


async def receive_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return ASK_PASSWORD

    raw_input = update.message.text.strip()
    email = context.user_data.pop("pending_login", "").strip()

    try:
        await update.message.delete()
    except Exception:
        pass

    if not email:
        await update.effective_message.reply_text(
            f"Session expired. Tap {BTN_GET_KEYBOARD} to start again.",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    if raw_input == BTN_USE_SAVED_PW:
        password = await get_saved_password(update.effective_user.id)
        if not password:
            await update.effective_message.reply_text(
                "No saved password found in Supabase. Please enter your Password:",
                reply_markup=MAIN_KEYBOARD,
            )
            return ASK_PASSWORD
    else:
        password = raw_input

    platform = context.user_data.get("pending_platform", "fb")
    asyncio.create_task(run_and_save_cookies(update, context, email=email, password=password, platform=platform))
    return ASK_LOGIN


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("pending_login", None)
    if update.message:
        await update.message.reply_text(
            f"Cancelled. Tap {BTN_GET_KEYBOARD} whenever you want to start.",
            reply_markup=MAIN_KEYBOARD,
        )
    return ConversationHandler.END


async def fbcookie_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /fbcookie <email_or_phone_or_uid> <password>",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    email = context.args[0].strip()
    password = " ".join(context.args[1:]).strip()
    platform = context.user_data.pop("pending_platform", "fb")
    asyncio.create_task(run_and_save_cookies(update, context, email=email, password=password, platform=platform))


async def igcookie_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /igcookie <username_or_email_or_phone> <password>",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    username = context.args[0].strip()
    password = " ".join(context.args[1:]).strip()
    asyncio.create_task(
        run_and_save_cookies(update, context, email=username, password=password, platform="ig")
    )


async def post_init(app: Application) -> None:
    get_http_client()
    await get_shared_browser(headless=True)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    keep_alive()

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(shutdown_shared_resources)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_GET_KEYBOARD}$"), begin_cookie_flow),
            MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_SAVE_PASSWORD}$"), begin_save_password_flow),
        ],
        states={
            ASK_PLATFORM: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_platform)],
            ASK_LOGIN: [MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, receive_login)],
            ASK_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_password)],
            ASK_NEW_SAVED_PW: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_new_saved_password)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CommandHandler("start", start_command),
        ],
        per_user=True,
        per_chat=True,
    )

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(conv_handler)
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_GET_FILE}$"), send_excel_file))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_CLEAR_PW}$"), clear_saved_password))
    app.add_handler(CommandHandler("fbcookie", fbcookie_command))
    app.add_handler(CommandHandler("igcookie", igcookie_command))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()