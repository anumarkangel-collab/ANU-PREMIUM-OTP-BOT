import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
import re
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

BTN_GET_KEYBOARD = "Get Keyboard"
BTN_GET_FILE = "Get File"
BTN_SAVE_PASSWORD = "Save Password"
BTN_USE_SAVED_PW = "Use Saved Password"
BTN_CLEAR_PW = "Clear Saved Password"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_GET_KEYBOARD, BTN_GET_FILE],
        [BTN_SAVE_PASSWORD, BTN_CLEAR_PW],
    ],
    resize_keyboard=True,
)

ASK_LOGIN, ASK_PASSWORD, ASK_NEW_SAVED_PW = range(3)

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
_background_tasks: set[asyncio.Task[Any]] = set()


def _spawn_background_task(coro: Any) -> asyncio.Task[Any]:
    """Create a strongly-referenced background task so it is not garbage-collected."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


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
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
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
    await ensure_user_row(tg_user_id)
    url = f"{SUPABASE_URL}/rest/v1/cookie_users"
    params = {"tg_user_id": f"eq.{tg_user_id}"}
    payload = {
        "saved_password": password,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    client = get_http_client()
    resp = await client.patch(
        url,
        headers=_supabase_headers("return=minimal"),
        params=params,
        json=payload,
    )
    resp.raise_for_status()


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


async def upsert_cookie_account(
    tg_user_id: int,
    fb_user_id: str,
    password: str,
    cookie_string: str,
) -> int:
    _ensure_supabase_configured()
    await ensure_user_row(tg_user_id)
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts?on_conflict=tg_user_id,fb_user_id"
    payload = {
        "tg_user_id": tg_user_id,
        "fb_user_id": fb_user_id,
        "password": password,
        "cookie_string": cookie_string,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    client = get_http_client()
    resp = await client.post(
        url,
        headers=_supabase_headers("resolution=merge-duplicates,return=minimal"),
        json=payload,
    )
    resp.raise_for_status()
    return await count_cookie_accounts(tg_user_id)


async def list_cookie_accounts(tg_user_id: int) -> list[dict[str, Any]]:
    _ensure_supabase_configured()
    url = f"{SUPABASE_URL}/rest/v1/cookie_accounts"
    params = {
        "tg_user_id": f"eq.{tg_user_id}",
        "select": "id,fb_user_id,password,cookie_string,updated_at",
        "order": "id.asc",
    }
    client = get_http_client()
    resp = await client.get(url, headers=_supabase_headers(), params=params)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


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


def build_excel_bytes(accounts: list[dict[str, Any]]) -> BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = "FB Cookies"
    ws.append(["User ID", "Password", "Full Cookies"])

    for acc in accounts:
        ws.append([
            str(acc.get("fb_user_id") or ""),
            str(acc.get("password") or ""),
            str(acc.get("cookie_string") or ""),
        ])

    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 24
    ws.column_dimensions["C"].width = 85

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


def _candidate_login_values(login_value: str) -> list[str]:
    val = login_value.strip()
    candidates = [val]
    if val.startswith("+") and val[1:].isdigit():
        # Zambia +260 -> 0XXXXXXXXX fallback (and keep +260...)
        if val.startswith("+260") and len(val) > 4:
            local_zm = "0" + val[4:]
            if local_zm not in candidates:
                candidates.append(local_zm)
    return candidates


async def _wait_for_session_or_settlement(context, page, max_seconds: float = 9.0) -> tuple[list[dict], bool]:
    cookies: list[dict] = []
    steps = max(1, int(max_seconds / 0.25))
    for i in range(steps):
        cookies = await context.cookies()
        names = {c["name"] for c in cookies}
        if "c_user" in names and "xs" in names:
            return cookies, True
        # Give initial redirect a moment before breaking on login page
        if i > 12 and ("/login" in page.url or "wtsid=" in page.url):
            try:
                await page.wait_for_load_state("networkidle", timeout=600)
            except Exception:
                pass
        await asyncio.sleep(0.25)
    cookies = await context.cookies()
    names = {c["name"] for c in cookies}
    return cookies, ("c_user" in names and "xs" in names)


async def fetch_fb_cookies(email: str, password: str, headless: bool = True) -> dict:
    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        context = await browser.new_context(
            user_agent=MOBILE_UA,
            viewport={"width": 384, "height": 832},
            device_scale_factor=2.8125,
            is_mobile=True,
            has_touch=True,
            locale="en-US",
            service_workers="block",
        )

        blocked_substrings = (
            "google-analytics",
            "googletagmanager",
            "doubleclick",
            "fbevents",
            "analytics",
            "logging",
            "/tr/",
            "/gen_204",
        )

        async def route_handler(route):
            req = route.request
            if req.resource_type in {"image", "media", "font"}:
                await route.abort()
                return
            url_lower = req.url.lower()
            if any(b in url_lower for b in blocked_substrings):
                await route.abort()
                return
            await route.continue_()

        await context.route("**/*", route_handler)
        page = await context.new_page()
        page.set_default_timeout(7000)

        try:
            candidates = _candidate_login_values(email)
            last_url = ""
            cookies: list[dict] = []
            has_session = False

            for attempt_idx, login_candidate in enumerate(candidates):
                target_url = "https://m.facebook.com/login.php" if attempt_idx > 0 else "https://m.facebook.com/"
                await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)

                banner_btn = page.locator(
                    "button[data-cookiebanner='accept_button'], "
                    "button:has-text('Allow all cookies'), "
                    "button:has-text('Accept All'), "
                    "button:has-text('Decline optional cookies')"
                ).first
                try:
                    if await banner_btn.is_visible(timeout=400):
                        await banner_btn.click(timeout=1200)
                except PlaywrightTimeoutError:
                    pass

                await _dismiss_modal_if_present(page)

                email_box = page.locator(
                    "input[name='email'], input#m_login_email, input[type='text'][name*='email' i], "
                    "input[autocomplete='username'], input[aria-label*='Mobile' i], input[aria-label*='Email' i]"
                ).filter(has_not=page.locator("[role='dialog'] input")).first
                pass_box = page.locator(
                    "input[name='pass'], input#m_login_password, input[type='password']"
                ).filter(has_not=page.locator("[role='dialog'] input")).first

                await email_box.wait_for(state="visible", timeout=8000)
                await email_box.click(timeout=2000)
                await email_box.fill("")
                await email_box.type(login_candidate, delay=25)

                await pass_box.wait_for(state="visible", timeout=5000)
                await pass_box.click(timeout=2000)
                await pass_box.fill("")
                await pass_box.type(password, delay=25)

                await _dismiss_modal_if_present(page)

                login_btn = page.locator(
                    "button[name='login'], "
                    "button[type='submit'], "
                    "input[type='submit'], "
                    "button:has-text('Log in'), "
                    "div[role='button']:has-text('Log in')"
                ).filter(
                    has_not=page.locator("[role='dialog'] [role='button'], [role='dialog'] button")
                ).first

                submitted = False
                try:
                    if await login_btn.count() > 0:
                        await login_btn.first.scroll_into_view_if_needed(timeout=2500)
                        await login_btn.first.click(timeout=4000)
                        submitted = True
                except Exception:
                    submitted = False

                if not submitted:
                    try:
                        await pass_box.press("Enter")
                    except Exception:
                        pass

                cookies, has_session = await _wait_for_session_or_settlement(context, page, max_seconds=9.0)
                last_url = page.url
                if has_session:
                    break

                # If Facebook redirected to checkpoint / 2FA / login error, don't keep retrying blindly
                lower_url = last_url.lower()
                if any(k in lower_url for k in ("checkpoint", "two_step", "recover", "auth_platform")):
                    break

            return {
                "url": last_url,
                "has_session": has_session,
                "fb_user_id": extract_user_id(cookies, email),
                "cookie_string": format_cookie_string(cookies) if has_session else "",
            }
        finally:
            try:
                await context.close()
            except Exception:
                pass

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


async def run_and_save_cookies(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    email: str,
    password: str,
) -> None:
    if not update.effective_message:
        return
    try:
        status_msg = await update.effective_message.reply_text(
            "Logging in and extracting cookies...",
            reply_markup=MAIN_KEYBOARD,
        )
    except Exception:
        return

    try:
        result = await fetch_fb_cookies(email=email, password=password, headless=True)
        if result["has_session"] and result["cookie_string"]:
            tg_user_id = update.effective_user.id if update.effective_user else 0
            total_in_file = await upsert_cookie_account(
                tg_user_id=tg_user_id,
                fb_user_id=result["fb_user_id"],
                password=password,
                cookie_string=result["cookie_string"],
            )
            uid_md = _md_code(result["fb_user_id"])
            cookie_md = _md_code(result["cookie_string"])
            msg = (
                f"Logged in & saved to Supabase\n"
                f"Total IDs in file: {total_in_file}\n"
                f"User ID: {uid_md}\n\n"
                f"Full Cookie:\n{cookie_md}"
            )
            await send_or_edit_result(status_msg, update, msg, parse_mode="Markdown")
        else:
            msg = (
                f"Session cookies (c_user & xs) were not found.\n"
                f"URL: {result['url']}\n"
                f"Tip: Check if Facebook prompted for 2FA/checkpoint, wrong password, or local phone format."
            )
            await send_or_edit_result(status_msg, update, msg, parse_mode=None)
    except Exception as exc:
        await send_or_edit_result(status_msg, update, f"Error: {exc}")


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
    await update.message.reply_text(
        "Enter your Phone number / Email / UID:",
        reply_markup=MAIN_KEYBOARD,
    )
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

        excel_buf = build_excel_bytes(accounts)
        filename = f"cookies_{tg_user_id}.xlsx"
        row_ids = [acc.get("id") for acc in accounts if acc.get("id") is not None]
        id_count = len(accounts)

        try:
            await update.message.reply_document(
                document=excel_buf,
                filename=filename,
                caption=(
                    f"Total IDs in file: {id_count}\n"
                    f"Exported records have been deleted from Supabase—new logins will start a fresh list."
                ),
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
    if not update.message or not update.message.text or not update.effective_user:
        return ASK_LOGIN

    text = update.message.text.strip()
    if text == BTN_GET_KEYBOARD:
        return await begin_cookie_flow(update, context)
    if text == BTN_SAVE_PASSWORD:
        return await begin_save_password_flow(update, context)
    if text == BTN_GET_FILE:
        await send_excel_file(update, context)
        return ConversationHandler.END
    if text == BTN_CLEAR_PW:
        await clear_saved_password(update, context)
        return ConversationHandler.END

    try:
        saved_pw = await get_saved_password(update.effective_user.id)
    except Exception as exc:
        await update.message.reply_text(
            f"Supabase lookup error: {exc}",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    if saved_pw:
        _spawn_background_task(run_and_save_cookies(update, context, email=text, password=saved_pw))
        return ConversationHandler.END

    context.user_data["pending_login"] = text
    await update.message.reply_text(
        "Now enter your Password:",
        reply_markup=MAIN_KEYBOARD,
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

    _spawn_background_task(run_and_save_cookies(update, context, email=email, password=password))
    return ConversationHandler.END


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
    _spawn_background_task(run_and_save_cookies(update, context, email=email, password=password))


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
            MessageHandler(filters.TEXT & filters.Regex(f"^{re.escape(BTN_GET_KEYBOARD)}$"), begin_cookie_flow),
            MessageHandler(filters.TEXT & filters.Regex(f"^{re.escape(BTN_SAVE_PASSWORD)}$"), begin_save_password_flow),
        ],
        states={
            ASK_LOGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_login)],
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
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(f"^{re.escape(BTN_GET_FILE)}$"), send_excel_file))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(f"^{re.escape(BTN_CLEAR_PW)}$"), clear_saved_password))
    app.add_handler(CommandHandler("fbcookie", fbcookie_command))
    app.run_polling()


if __name__ == "__main__":
    main()