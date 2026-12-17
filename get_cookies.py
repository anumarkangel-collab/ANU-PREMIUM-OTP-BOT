import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
import random
import re
import threading
import time
from typing import Any
from urllib.parse import unquote
import httpx
from openpyxl import Workbook
from playwright.async_api import Browser, BrowserContext, Page, Playwright, TimeoutError as PlaywrightTimeoutError, async_playwright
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
OTP_SESSION_TTL_SECONDS = int(os.getenv("OTP_SESSION_TTL_SECONDS", "600"))

# Optional JSON or env mapping of country calling code -> proxy dict/URL, e.g.
# COUNTRY_PROXY_1="http://user:pass@us-proxy.example.com:8000" or COUNTRY_PROXY_251="..."
DEFAULT_PROXY_SERVER = os.getenv("PROXY_SERVER", "").strip()
DEFAULT_PROXY_USERNAME = os.getenv("PROXY_USERNAME", "").strip()
DEFAULT_PROXY_PASSWORD = os.getenv("PROXY_PASSWORD", "").strip()

BTN_GET_KEYBOARD = "Get Keyboard"
BTN_CREATE_ACCOUNT = "Create Account"
BTN_GET_FILE = "Get File"
BTN_SAVE_PASSWORD = "Save Password"
BTN_USE_SAVED_PW = "Use Saved Password"
BTN_CLEAR_PW = "Clear Saved Password"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_GET_KEYBOARD, BTN_CREATE_ACCOUNT],
        [BTN_GET_FILE, BTN_SAVE_PASSWORD],
        [BTN_CLEAR_PW],
    ],
    resize_keyboard=True,
)

ASK_LOGIN, ASK_PASSWORD, ASK_NEW_SAVED_PW, ASK_SIGNUP_PHONE, ASK_SIGNUP_OTP = range(5)

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-A165F) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Mobile Safari/537.36"
)

COOKIE_ORDER = ["datr", "sb", "ps_l", "ps_n", "m_pixel_ratio", "wd", "c_user", "fr", "xs"]

FIRST_NAMES = ["Liam", "Noah", "Ethan", "Mason", "Lucas", "Mateo", "Daniel", "Samuel", "Julian", "Owen"]
LAST_NAMES = ["Bennett", "Hayes", "Brooks", "Foster", "Reed", "Parker", "Hughes", "Cole", "Ward", "Gray"]

_http_client: httpx.AsyncClient | None = None
_playwright: Playwright | None = None
_browser: Browser | None = None
_browser_lock = asyncio.Lock()
_login_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOGINS)
_user_export_locks: dict[int, asyncio.Lock] = {}
_pending_signup_sessions: dict[int, dict[str, Any]] = {}
_cleanup_task: asyncio.Task | None = None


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


async def _close_pending_signup(tg_user_id: int) -> None:
    sess = _pending_signup_sessions.pop(tg_user_id, None)
    if not sess:
        return
    ctx: BrowserContext | None = sess.get("context")
    if ctx is not None:
        try:
            await ctx.close()
        except Exception:
            pass


async def _cleanup_expired_sessions_loop() -> None:
    while True:
        await asyncio.sleep(30)
        now = time.monotonic()
        expired_ids = [
            uid
            for uid, sess in list(_pending_signup_sessions.items())
            if now - float(sess.get("created_at", now)) > OTP_SESSION_TTL_SECONDS
        ]
        for uid in expired_ids:
            await _close_pending_signup(uid)


async def shutdown_shared_resources(app: Application) -> None:
    global _http_client, _playwright, _browser, _cleanup_task
    if _cleanup_task is not None:
        _cleanup_task.cancel()
        _cleanup_task = None
    for uid in list(_pending_signup_sessions.keys()):
        await _close_pending_signup(uid)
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
        "select": "id,fb_user_id,password,cookie_string,updated_at",
        "order": "id.asc",
    }
    client = get_http_client()
    resp = await client.get(url, headers=_supabase_headers(), params=params)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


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
    cookie_map = {c["name"]: unquote(str(c["value"])) for c in cookies if c.get("name") != "x-referer"}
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


def normalize_phone_and_code(raw_phone: str) -> tuple[str, str]:
    cleaned = re.sub(r"[^\d+]", "", raw_phone.strip())
    if not cleaned.startswith("+") and cleaned.isdigit():
        cleaned = "+" + cleaned
    digits_only = cleaned.lstrip("+")
    # Match longest known calling code (1 to 3 digits)
    known_codes = sorted(
        {
            "1", "7", "20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43",
            "44", "45", "46", "47", "48", "49", "51", "52", "53", "54", "55", "56", "57", "58",
            "60", "61", "62", "63", "64", "65", "66", "81", "82", "84", "86", "90", "91", "92",
            "93", "94", "95", "98", "212", "213", "216", "218", "220", "221", "234", "249",
            "251", "254", "255", "256", "260", "351", "353", "358", "380", "420", "880", "966",
            "971", "972", "974", "998",
        },
        key=len,
        reverse=True,
    )
    matched_code = ""
    for code in known_codes:
        if digits_only.startswith(code):
            matched_code = code
            break
    if not matched_code and digits_only:
        matched_code = digits_only[: min(2, len(digits_only))]
    formatted_phone = f"+{digits_only}" if digits_only else raw_phone.strip()
    return formatted_phone, matched_code


CALLING_CODE_TO_ISO2: dict[str, str] = {
    "1": "US",
    "7": "RU",
    "20": "EG",
    "27": "ZA",
    "30": "GR",
    "31": "NL",
    "32": "BE",
    "33": "FR",
    "34": "ES",
    "36": "HU",
    "39": "IT",
    "40": "RO",
    "41": "CH",
    "43": "AT",
    "44": "GB",
    "45": "DK",
    "46": "SE",
    "47": "NO",
    "48": "PL",
    "49": "DE",
    "51": "PE",
    "52": "MX",
    "53": "CU",
    "54": "AR",
    "55": "BR",
    "56": "CL",
    "57": "CO",
    "58": "VE",
    "60": "MY",
    "61": "AU",
    "62": "ID",
    "63": "PH",
    "64": "NZ",
    "65": "SG",
    "66": "TH",
    "81": "JP",
    "82": "KR",
    "84": "VN",
    "86": "CN",
    "90": "TR",
    "91": "IN",
    "92": "PK",
    "93": "AF",
    "94": "LK",
    "95": "MM",
    "98": "IR",
    "212": "MA",
    "213": "DZ",
    "216": "TN",
    "218": "LY",
    "220": "GM",
    "221": "SN",
    "234": "NG",
    "249": "SD",
    "251": "ET",
    "254": "KE",
    "255": "TZ",
    "256": "UG",
    "260": "ZM",
    "351": "PT",
    "353": "IE",
    "358": "FI",
    "380": "UA",
    "420": "CZ",
    "880": "BD",
    "966": "SA",
    "971": "AE",
    "972": "IL",
    "974": "QA",
    "998": "UZ",
}

_FREE_PROXY_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
FREE_PROXY_CACHE_TTL = 300.0
FREE_PROXY_FEEDS: list[str] = [
    "https://proxylist.geonode.com/api/proxy-list?limit=100&page=1&sort_by=lastChecked&sort_type=desc",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
]


def _normalize_proxy_server(raw_server: str, protocol: str = "http") -> str:
    val = raw_server.strip()
    if not val:
        return ""
    if "://" in val:
        return val
    proto = (protocol or "http").strip().lower()
    if proto not in {"http", "https", "socks4", "socks5"}:
        proto = "http"
    return f"{proto}://{val}"


async def fetch_free_proxies_for_country(country_code: str, max_candidates: int = 8) -> list[dict[str, str]]:
    """Fetch and filter free proxies matching the phone's calling code ISO-2 country code."""
    iso2 = CALLING_CODE_TO_ISO2.get(country_code, "").upper()
    if not iso2:
        return []

    now = time.monotonic()
    cached = _FREE_PROXY_CACHE.get(iso2)
    if cached and (now - cached[0]) < FREE_PROXY_CACHE_TTL:
        return list(cached[1])

    candidates: list[dict[str, str]] = []
    seen_servers: set[str] = set()
    client = httpx.AsyncClient(timeout=8.0)

    try:
        for feed_url in FREE_PROXY_FEEDS:
            try:
                resp = await client.get(feed_url)
                if resp.status_code != 200:
                    continue
                if "geonode.com" in feed_url:
                    data = resp.json()
                    items = data.get("data") if isinstance(data, dict) else []
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            item_cc = str(item.get("country") or "").strip().upper()
                            if item_cc != iso2:
                                continue
                            ip = str(item.get("ip") or "").strip()
                            port = str(item.get("port") or "").strip()
                            protos = item.get("protocols") or ["http"]
                            proto = str(protos[0] if isinstance(protos, list) and protos else "http").lower()
                            if proto == "socks4":
                                continue
                            if ip and port:
                                server = _normalize_proxy_server(f"{ip}:{port}", proto)
                                if server and server not in seen_servers:
                                    seen_servers.add(server)
                                    candidates.append({"server": server, "source": f"free:{iso2}"})
                                    if len(candidates) >= max_candidates:
                                        break
                else:
                    # Plain ip:port lines fallback when country is not tagged in plain lists
                    continue
            except Exception:
                continue
            if len(candidates) >= max_candidates:
                break
    finally:
        await client.aclose()

    if candidates:
        _FREE_PROXY_CACHE[iso2] = (now, candidates)
    return candidates


async def build_proxy_candidates(country_code: str) -> list[dict[str, str]]:
    """Order proxy candidates: explicit env/country proxy first, then free country-matched proxies, then direct."""
    ordered: list[dict[str, str]] = []
    explicit = resolve_proxy_for_country(country_code)
    if explicit:
        ordered.append({**explicit, "source": f"env:{country_code or 'default'}"})

    free_list = await fetch_free_proxies_for_country(country_code)
    for fp in free_list:
        if all(existing["server"] != fp["server"] for existing in ordered):
            ordered.append(fp)

    ordered.append({"server": "", "source": "direct"})
    return ordered


def resolve_proxy_for_country(country_code: str) -> dict[str, str] | None:
    """Resolve proxy config from env like COUNTRY_PROXY_251 or COUNTRY_PROXY_1, falling back to PROXY_SERVER."""
    server = ""
    username = DEFAULT_PROXY_USERNAME
    password = DEFAULT_PROXY_PASSWORD

    if country_code:
        specific = os.getenv(f"COUNTRY_PROXY_{country_code}", "").strip()
        if specific:
            server = specific

    if not server and DEFAULT_PROXY_SERVER:
        server = DEFAULT_PROXY_SERVER

    if not server:
        return None

    proxy_cfg: dict[str, str] = {"server": server}
    if username:
        proxy_cfg["username"] = username
    if password:
        proxy_cfg["password"] = password
    return proxy_cfg


def generate_random_name() -> tuple[str, str]:
    first = random.choice(FIRST_NAMES)
    last = random.choice(LAST_NAMES)
    return first, last


def generate_adult_birthdate() -> tuple[int, int, int]:
    """Return (month, day, year) guaranteed strictly greater than 18 years old."""
    age_years = random.randint(20, 34)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    year = datetime.now(timezone.utc).year - age_years
    return month, day, year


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


async def _create_new_context(
    browser: Browser,
    proxy_cfg: dict[str, str] | None = None,
) -> BrowserContext:
    ctx_kwargs: dict[str, Any] = {
        "user_agent": MOBILE_UA,
        "viewport": {"width": 384, "height": 832},
        "device_scale_factor": 2.8125,
        "is_mobile": True,
        "has_touch": True,
        "locale": "en-US",
        "service_workers": "block",
    }
    if proxy_cfg:
        ctx_kwargs["proxy"] = proxy_cfg

    context = await browser.new_context(**ctx_kwargs)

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
    return context


async def _poll_session_cookies(context: BrowserContext, page: Page, fallback_login: str, max_checks: int = 60) -> dict:
    cookies: list[dict] = []
    for _ in range(max_checks):
        cookies = await context.cookies()
        names = {c["name"] for c in cookies}
        if "c_user" in names and "xs" in names:
            break
        await asyncio.sleep(0.1)

    names = {c["name"] for c in cookies}
    has_session = "c_user" in names and "xs" in names
    return {
        "url": page.url,
        "has_session": has_session,
        "fb_user_id": extract_user_id(cookies, fallback_login),
        "cookie_string": format_cookie_string(cookies) if has_session else "",
    }


async def fetch_fb_cookies(email: str, password: str, headless: bool = True) -> dict:
    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        context = await _create_new_context(browser)
        page = await context.new_page()
        page.set_default_timeout(5000)

        try:
            await page.goto("https://m.facebook.com/", wait_until="domcontentloaded", timeout=12000)

            banner_btn = page.locator(
                "button[data-cookiebanner='accept_button'], "
                "button:has-text('Allow all cookies'), "
                "button:has-text('Accept All')"
            ).first
            try:
                if await banner_btn.is_visible(timeout=200):
                    await banner_btn.click(timeout=900)
            except PlaywrightTimeoutError:
                pass

            await _dismiss_modal_if_present(page)

            email_box = page.locator(
                "input[name='email'], input#m_login_email, input[aria-label*='Mobile number' i]"
            ).filter(has_not=page.locator("[role='dialog'] input")).first
            pass_box = page.locator(
                "input[name='pass'], input#m_login_password, input[type='password']"
            ).filter(has_not=page.locator("[role='dialog'] input")).first

            await email_box.wait_for(state="visible", timeout=6000)
            await email_box.fill(email)
            await pass_box.fill(password)

            await _dismiss_modal_if_present(page)

            login_btn = page.locator(
                "button:has-text('Log in'), "
                "div[role='button']:has-text('Log in'), "
                "input[type='submit'][value*='Log in' i], "
                "button[name='login']"
            ).filter(
                has_not=page.locator('img[src^="data:image/gif"]')
            ).filter(
                has_not=page.locator("[role='dialog'] [role='button'], [role='dialog'] button")
            ).first

            await login_btn.wait_for(state="visible", timeout=6000)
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

            return await _poll_session_cookies(context, page, email)
        finally:
            await context.close()


async def start_account_creation_with_phone(
    phone_raw: str,
    password: str,
    headless: bool = True,
) -> dict[str, Any]:
    """Open mobile signup, fill generated name + >18 birthdate + phone + saved password, and pause for OTP if needed."""
    phone, country_code = normalize_phone_and_code(phone_raw)
    proxy_candidates = await build_proxy_candidates(country_code)
    first_name, last_name = generate_random_name()
    month, day, year = generate_adult_birthdate()

    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        context: BrowserContext | None = None
        page: Page | None = None
        active_proxy_label = "direct"
        last_nav_error: Exception | None = None

        for cand in proxy_candidates:
            cand_server = cand.get("server", "").strip()
            cand_cfg: dict[str, str] | None = None
            if cand_server:
                cand_cfg = {"server": cand_server}
                if cand.get("username"):
                    cand_cfg["username"] = cand["username"]
                if cand.get("password"):
                    cand_cfg["password"] = cand["password"]

            trial_ctx = await _create_new_context(browser, proxy_cfg=cand_cfg)
            trial_page = await trial_ctx.new_page()
            trial_page.set_default_timeout(5000)
            try:
                await trial_page.goto("https://m.facebook.com/reg/", wait_until="domcontentloaded", timeout=10000)
                context = trial_ctx
                page = trial_page
                active_proxy_label = cand.get("source") or ("proxy" if cand_server else "direct")
                break
            except Exception as nav_exc:
                last_nav_error = nav_exc
                try:
                    await trial_ctx.close()
                except Exception:
                    pass

        if context is None or page is None:
            raise RuntimeError(f"Failed to load signup page across proxy candidates: {last_nav_error}")

        try:
            await _dismiss_modal_if_present(page)

            # Fill name fields if visible
            first_box = page.locator("input[name='firstname'], input[aria-label*='First name' i]").first
            last_box = page.locator("input[name='lastname'], input[aria-label*='Last name' i]").first
            full_name_box = page.locator("input[name='name'], input[aria-label*='Full name' i]").first

            if await first_box.count() > 0 and await first_box.is_visible(timeout=500):
                await first_box.fill(first_name)
                if await last_box.count() > 0 and await last_box.is_visible(timeout=400):
                    await last_box.fill(last_name)
            elif await full_name_box.count() > 0 and await full_name_box.is_visible(timeout=500):
                await full_name_box.fill(f"{first_name} {last_name}")

            # Fill birthdate (> 18 years old) if selectors exist
            month_sel = page.locator("select[name='birthday_month'], select#month").first
            day_sel = page.locator("select[name='birthday_day'], select#day").first
            year_sel = page.locator("select[name='birthday_year'], select#year").first

            if await month_sel.count() > 0 and await month_sel.is_visible(timeout=400):
                try:
                    await month_sel.select_option(str(month))
                except Exception:
                    pass
            if await day_sel.count() > 0 and await day_sel.is_visible(timeout=400):
                try:
                    await day_sel.select_option(str(day))
                except Exception:
                    pass
            if await year_sel.count() > 0 and await year_sel.is_visible(timeout=400):
                try:
                    await year_sel.select_option(str(year))
                except Exception:
                    pass

            # Fill phone number
            phone_box = page.locator(
                "input[name='reg_email__'], input[type='tel'], input[aria-label*='Mobile number' i]"
            ).first
            if await phone_box.count() > 0 and await phone_box.is_visible(timeout=600):
                await phone_box.fill(phone)

            # Fill saved password if visible
            pw_box = page.locator(
                "input[name='reg_passwd__'], input[type='password']"
            ).first
            if await pw_box.count() > 0 and await pw_box.is_visible(timeout=600):
                await pw_box.fill(password)

            # Select gender if radio/button exists
            gender_opt = page.locator("input[name='sex'][value='2'], label:has-text('Male')").first
            if await gender_opt.count() > 0:
                try:
                    await gender_opt.click(timeout=900)
                except Exception:
                    pass

            await _dismiss_modal_if_present(page)

            submit_btn = page.locator(
                "button[name='websubmit'], button:has-text('Sign up'), button:has-text('Next'), button:has-text('Continue')"
            ).filter(has_not=page.locator('img[src^="data:image/gif"]')).first
            if await submit_btn.count() > 0 and await submit_btn.is_visible(timeout=800):
                try:
                    await submit_btn.click(timeout=2500)
                except Exception:
                    pass

            await asyncio.sleep(1.0)
            session = await _poll_session_cookies(context, page, phone, max_checks=10)
            if session["has_session"]:
                await context.close()
                return {
                    "status": "completed",
                    "session": session,
                    "generated_name": f"{first_name} {last_name}",
                    "birthdate": f"{year}-{month:02d}-{day:02d}",
                    "country_code": country_code,
                    "proxy_used": active_proxy_label,
                }

            # Keep context open waiting for OTP
            return {
                "status": "needs_otp",
                "context": context,
                "page": page,
                "phone": phone,
                "password": password,
                "generated_name": f"{first_name} {last_name}",
                "birthdate": f"{year}-{month:02d}-{day:02d}",
                "country_code": country_code,
                "proxy_used": active_proxy_label,
                "url": page.url,
            }
        except Exception:
            await context.close()
            raise


DEFAULT_EMAIL_DOMAINS = [
    d.strip().lstrip("@")
    for d in os.getenv("SIGNUP_EMAIL_DOMAINS", "gmail.com,yahoo.com,outlook.com").split(",")
    if d.strip().lstrip("@")
]


def generate_email_from_name(first_name: str, last_name: str, domains: list[str] | None = None) -> str:
    pool = [d.strip().lstrip("@") for d in (domains or DEFAULT_EMAIL_DOMAINS) if d.strip().lstrip("@")]
    if not pool:
        pool = ["gmail.com"]
    domain = random.choice(pool)
    suffix = random.randint(1000, 99999)
    clean_first = re.sub(r"[^a-z0-9]", "", first_name.lower())
    clean_last = re.sub(r"[^a-z0-9]", "", last_name.lower())
    return f"{clean_first}.{clean_last}{suffix}@{domain}"


async def start_account_creation_with_email(
    email_or_domain: str,
    password: str,
    headless: bool = True,
) -> dict[str, Any]:
    """Open mobile signup using a generated email (or explicit email) + generated name + >18 DOB + saved password."""
    raw = email_or_domain.strip()
    first_name, last_name = generate_random_name()
    month, day, year = generate_adult_birthdate()

    if "@" in raw:
        signup_email = raw
    else:
        chosen_domain = raw.lstrip("@") if raw else ""
        domains_to_use = [chosen_domain] if chosen_domain else DEFAULT_EMAIL_DOMAINS
        signup_email = generate_email_from_name(first_name, last_name, domains_to_use)

    domain_part = signup_email.split("@", 1)[1].lower() if "@" in signup_email else ""
    country_code = "1" if domain_part in {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"} else ""
    proxy_candidates = await build_proxy_candidates(country_code)

    async with _login_semaphore:
        browser = await get_shared_browser(headless=headless)
        context: BrowserContext | None = None
        page: Page | None = None
        active_proxy_label = "direct"
        last_nav_error: Exception | None = None

        for cand in proxy_candidates:
            cand_server = cand.get("server", "").strip()
            cand_cfg: dict[str, str] | None = None
            if cand_server:
                cand_cfg = {"server": cand_server}
                if cand.get("username"):
                    cand_cfg["username"] = cand["username"]
                if cand.get("password"):
                    cand_cfg["password"] = cand["password"]

            trial_ctx = await _create_new_context(browser, proxy_cfg=cand_cfg)
            trial_page = await trial_ctx.new_page()
            trial_page.set_default_timeout(5000)
            try:
                await trial_page.goto("https://m.facebook.com/reg/", wait_until="domcontentloaded", timeout=10000)
                context = trial_ctx
                page = trial_page
                active_proxy_label = cand.get("source") or ("proxy" if cand_server else "direct")
                break
            except Exception as nav_exc:
                last_nav_error = nav_exc
                try:
                    await trial_ctx.close()
                except Exception:
                    pass

        if context is None or page is None:
            raise RuntimeError(f"Failed to load signup page across proxy candidates: {last_nav_error}")

        try:
            await _dismiss_modal_if_present(page)

            first_box = page.locator("input[name='firstname'], input[aria-label*='First name' i]").first
            last_box = page.locator("input[name='lastname'], input[aria-label*='Last name' i]").first
            full_name_box = page.locator("input[name='name'], input[aria-label*='Full name' i]").first

            if await first_box.count() > 0 and await first_box.is_visible(timeout=500):
                await first_box.fill(first_name)
                if await last_box.count() > 0 and await last_box.is_visible(timeout=400):
                    await last_box.fill(last_name)
            elif await full_name_box.count() > 0 and await full_name_box.is_visible(timeout=500):
                await full_name_box.fill(f"{first_name} {last_name}")

            month_sel = page.locator("select[name='birthday_month'], select#month").first
            day_sel = page.locator("select[name='birthday_day'], select#day").first
            year_sel = page.locator("select[name='birthday_year'], select#year").first

            if await month_sel.count() > 0 and await month_sel.is_visible(timeout=400):
                try:
                    await month_sel.select_option(str(month))
                except Exception:
                    pass
            if await day_sel.count() > 0 and await day_sel.is_visible(timeout=400):
                try:
                    await day_sel.select_option(str(day))
                except Exception:
                    pass
            if await year_sel.count() > 0 and await year_sel.is_visible(timeout=400):
                try:
                    await year_sel.select_option(str(year))
                except Exception:
                    pass

            email_box = page.locator(
                "input[name='reg_email__'], input[type='email'], input[aria-label*='email' i], input[aria-label*='Mobile number' i]"
            ).first
            if await email_box.count() > 0 and await email_box.is_visible(timeout=600):
                await email_box.fill(signup_email)

            confirm_email_box = page.locator("input[name='reg_email_confirmation__']").first
            if await confirm_email_box.count() > 0 and await confirm_email_box.is_visible(timeout=400):
                await confirm_email_box.fill(signup_email)

            pw_box = page.locator(
                "input[name='reg_passwd__'], input[type='password']"
            ).first
            if await pw_box.count() > 0 and await pw_box.is_visible(timeout=600):
                await pw_box.fill(password)

            gender_opt = page.locator("input[name='sex'][value='2'], label:has-text('Male')").first
            if await gender_opt.count() > 0:
                try:
                    await gender_opt.click(timeout=900)
                except Exception:
                    pass

            await _dismiss_modal_if_present(page)

            submit_btn = page.locator(
                "button[name='websubmit'], button:has-text('Sign up'), button:has-text('Next'), button:has-text('Continue')"
            ).filter(has_not=page.locator('img[src^="data:image/gif"]')).first
            if await submit_btn.count() > 0 and await submit_btn.is_visible(timeout=800):
                try:
                    await submit_btn.click(timeout=2500)
                except Exception:
                    pass

            await asyncio.sleep(1.0)
            session = await _poll_session_cookies(context, page, signup_email, max_checks=10)
            if session["has_session"]:
                await context.close()
                return {
                    "status": "completed",
                    "session": session,
                    "generated_name": f"{first_name} {last_name}",
                    "birthdate": f"{year}-{month:02d}-{day:02d}",
                    "email": signup_email,
                    "proxy_used": active_proxy_label,
                }

            return {
                "status": "needs_otp",
                "context": context,
                "page": page,
                "phone": signup_email,
                "password": password,
                "generated_name": f"{first_name} {last_name}",
                "birthdate": f"{year}-{month:02d}-{day:02d}",
                "email": signup_email,
                "proxy_used": active_proxy_label,
                "url": page.url,
            }
        except Exception:
            await context.close()
            raise


async def _find_visible_otp_input(page: Page) -> Any:
    otp_selector = (
        "input[type='tel'], input[type='number'], input[type='text'], "
        "input[name*='code' i], input[name*='otp' i], input[id*='code' i], "
        "input[id*='otp' i], input[autocomplete='one-time-code'], "
        "input[aria-label*='code' i], input[aria-label*='OTP' i], "
        "input[placeholder*='code' i], input[placeholder*='OTP' i]"
    )
    for target_frame in page.frames:
        try:
            candidates = target_frame.locator(otp_selector)
            cnt = await candidates.count()
            for idx in range(cnt):
                cand = candidates.nth(idx)
                try:
                    input_type = (await cand.get_attribute("type") or "text").lower()
                    if input_type in {"hidden", "password", "email", "checkbox", "radio", "submit", "button"}:
                        continue
                    if await cand.is_visible(timeout=200):
                        return cand
                except Exception:
                    continue
        except Exception:
            continue
    return None


async def submit_otp_and_finish_login(tg_user_id: int, otp_code: str) -> dict[str, Any]:
    sess = _pending_signup_sessions.get(tg_user_id)
    if not sess:
        raise RuntimeError("No active signup OTP session found or it expired. Tap Create Account again.")

    context: BrowserContext = sess["context"]
    page: Page = sess["page"]
    phone: str = sess["phone"]

    try:
        await _dismiss_modal_if_present(page)

        # Handle intermediate "Get started on Facebook with a Meta Account" screen if present
        for _ in range(3):
            get_started_btn = page.locator(
                "button:has-text('Get started'), "
                "div[role='button']:has-text('Get started'), "
                "a:has-text('Get started')"
            ).first
            try:
                if await get_started_btn.count() > 0 and await get_started_btn.is_visible(timeout=500):
                    await get_started_btn.click(timeout=2500)
                    await asyncio.sleep(1.0)
                    session_after_gs = await _poll_session_cookies(context, page, phone, max_checks=15)
                    if session_after_gs.get("has_session"):
                        _pending_signup_sessions.pop(tg_user_id, None)
                        return session_after_gs
                else:
                    break
            except Exception:
                break

        otp_box = None
        for _ in range(16):
            otp_box = await _find_visible_otp_input(page)
            if otp_box is not None:
                break
            await asyncio.sleep(0.5)

        if otp_box is None:
            current_url = page.url
            try:
                body_snippet = " ".join((await page.locator("body").inner_text(timeout=1500)).split())[:220]
            except Exception:
                body_snippet = ""
            raise RuntimeError(
                f"No visible OTP input found after waiting 6s (URL: {current_url} | Text: {body_snippet})"
            )

        await otp_box.click(timeout=2000)
        await otp_box.fill(otp_code.strip())

        confirm_btn = page.locator(
            "button:has-text('Confirm'), button:has-text('Continue'), "
            "button:has-text('Next'), button:has-text('Submit'), button[type='submit']"
        ).filter(has_not=page.locator('img[src^="data:image/gif"]')).first
        if await confirm_btn.count() > 0 and await confirm_btn.is_visible(timeout=1000):
            try:
                await confirm_btn.click(timeout=2500)
            except Exception:
                await otp_box.press("Enter")
        else:
            await otp_box.press("Enter")

        session = await _poll_session_cookies(context, page, phone, max_checks=60)
        _pending_signup_sessions.pop(tg_user_id, None)
        return session
    finally:
        if tg_user_id not in _pending_signup_sessions:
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


async def _finalize_and_report_session(
    status_msg,
    update: Update,
    session: dict[str, Any],
    password: str,
    extra_header: str = "",
) -> None:
    tg_user_id = update.effective_user.id if update.effective_user else 0
    if session.get("has_session") and session.get("cookie_string"):
        total_in_file = await upsert_cookie_account(
            tg_user_id=tg_user_id,
            fb_user_id=session["fb_user_id"],
            password=password,
            cookie_string=session["cookie_string"],
        )
        uid_md = _md_code(session["fb_user_id"])
        cookie_md = _md_code(session["cookie_string"])
        prefix = f"{extra_header}\n" if extra_header else ""
        msg = (
            f"{prefix}"
            f"Logged in & saved to Supabase\n"
            f"Total IDs in file: {total_in_file}\n"
            f"User ID: {uid_md}\n\n"
            f"Full Cookie:\n{cookie_md}"
        )
        await send_or_edit_result(status_msg, update, msg, parse_mode="Markdown")
    else:
        url_md = _md_code(session.get("url", ""))
        msg = (
            f"Session cookies (c_user & xs) were not found.\n"
            f"URL: {url_md}"
        )
        await send_or_edit_result(status_msg, update, msg, parse_mode="Markdown")


async def run_and_save_cookies(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    email: str,
    password: str,
) -> None:
    status_msg = await update.effective_message.reply_text(
        "Logging in and extracting cookies...",
        reply_markup=MAIN_KEYBOARD,
    )

    try:
        result = await fetch_fb_cookies(email=email, password=password, headless=True)
        await _finalize_and_report_session(status_msg, update, result, password=password)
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
        f"• {BTN_CREATE_ACCOUNT}: Auto-fill name + >18 DOB + saved password, then send phone & OTP\n"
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


async def begin_create_account_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.effective_user:
        return ConversationHandler.END

    tg_user_id = update.effective_user.id
    await _close_pending_signup(tg_user_id)

    try:
        saved_pw = await get_saved_password(tg_user_id)
    except Exception as exc:
        await update.message.reply_text(
            f"Failed to read saved password from Supabase: {exc}",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    if not saved_pw:
        await update.message.reply_text(
            f"No password saved in Supabase yet. Tap {BTN_SAVE_PASSWORD} first so I can use it during creation.",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    context.user_data["signup_password"] = saved_pw
    await update.message.reply_text(
        "Saved password loaded. Send a phone number (e.g. +251... or +1...) OR an email / email domain (e.g. mydomain.com or user@domain.com):",
        reply_markup=MAIN_KEYBOARD,
    )
    return ASK_SIGNUP_PHONE


async def _process_signup_phone_task(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    phone_raw: str,
    password: str,
) -> None:
    tg_user_id = update.effective_user.id if update.effective_user else 0
    status_msg = await update.effective_message.reply_text(
        "Preparing name, >18 birthdate, route, and saved password...",
        reply_markup=MAIN_KEYBOARD,
    )

    try:
        is_email_mode = ("@" in phone_raw) or ("." in phone_raw and not re.fullmatch(r"[+\d\s()-]+", phone_raw))
        if is_email_mode:
            res = await start_account_creation_with_email(email_or_domain=phone_raw, password=password, headless=True)
            if res["status"] == "completed":
                await _finalize_and_report_session(
                    status_msg,
                    update,
                    res["session"],
                    password=password,
                    extra_header=f"Created: {res['generated_name']} (Email: {res['email']}, DOB: {res['birthdate']})",
                )
                return
            _pending_signup_sessions[tg_user_id] = {
                "context": res["context"],
                "page": res["page"],
                "phone": res["email"],
                "password": password,
                "created_at": time.monotonic(),
            }
            await send_or_edit_result(
                status_msg,
                update,
                f"Name: {res['generated_name']}\n"
                f"Birthdate (>18): {res['birthdate']}\n"
                f"Email: {_md_code(res['email'])}\n"
                f"Route: {res['proxy_used']}\n\n"
                f"Send the verification OTP code when it arrives:",
                parse_mode="Markdown",
            )
            return

        res = await start_account_creation_with_phone(phone_raw=phone_raw, password=password, headless=True)
        if res["status"] == "completed":
            await _finalize_and_report_session(
                status_msg,
                update,
                res["session"],
                password=password,
                extra_header=f"Created: {res['generated_name']} (DOB: {res['birthdate']})",
            )
            return

        _pending_signup_sessions[tg_user_id] = {
            "context": res["context"],
            "page": res["page"],
            "phone": res["phone"],
            "password": password,
            "created_at": time.monotonic(),
        }
        proxy_note = f"Country IP code: +{res['country_code']} (Route: {res['proxy_used']})"
        await send_or_edit_result(
            status_msg,
            update,
            f"Name: {res['generated_name']}\n"
            f"Birthdate (>18): {res['birthdate']}\n"
            f"{proxy_note}\n"
            f"Phone: {_md_code(res['phone'])}\n\n"
            f"Send the OTP code when it arrives:",
            parse_mode="Markdown",
        )
    except Exception as exc:
        await _close_pending_signup(tg_user_id)
        await send_or_edit_result(status_msg, update, f"Signup error: {exc}")


async def receive_signup_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return ASK_SIGNUP_PHONE

    phone_raw = update.message.text.strip()
    if phone_raw in {BTN_GET_KEYBOARD, BTN_CREATE_ACCOUNT, BTN_GET_FILE, BTN_SAVE_PASSWORD, BTN_CLEAR_PW}:
        return ConversationHandler.END

    password = str(context.user_data.get("signup_password") or "").strip()
    if not password:
        password = await get_saved_password(update.effective_user.id)
    if not password:
        await update.message.reply_text(
            f"No saved password found in Supabase. Tap {BTN_SAVE_PASSWORD} first.",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    asyncio.create_task(_process_signup_phone_task(update, context, phone_raw=phone_raw, password=password))
    return ASK_SIGNUP_OTP


async def _process_signup_otp_task(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    otp_code: str,
) -> None:
    tg_user_id = update.effective_user.id if update.effective_user else 0
    sess = _pending_signup_sessions.get(tg_user_id)
    password = str(sess.get("password") or "") if sess else str(context.user_data.get("signup_password") or "")

    status_msg = await update.effective_message.reply_text(
        "Submitting OTP and logging in...",
        reply_markup=MAIN_KEYBOARD,
    )

    try:
        session = await submit_otp_and_finish_login(tg_user_id=tg_user_id, otp_code=otp_code)
        context.user_data.pop("signup_password", None)
        await _finalize_and_report_session(status_msg, update, session, password=password)
    except Exception as exc:
        await send_or_edit_result(status_msg, update, f"OTP login error: {exc}")


async def receive_signup_otp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text or not update.effective_user:
        return ASK_SIGNUP_OTP

    otp_code = update.message.text.strip()
    if not otp_code:
        await update.message.reply_text("Please send a valid OTP code:", reply_markup=MAIN_KEYBOARD)
        return ASK_SIGNUP_OTP

    asyncio.create_task(_process_signup_otp_task(update, context, otp_code=otp_code))
    return ConversationHandler.END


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
        f"Password saved in Supabase! Next time you tap {BTN_GET_KEYBOARD} or {BTN_CREATE_ACCOUNT}, it will be reused automatically.",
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
                f"No saved accounts in Supabase yet. Tap {BTN_GET_KEYBOARD} or {BTN_CREATE_ACCOUNT} first.",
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
    if text == BTN_CREATE_ACCOUNT:
        return await begin_create_account_flow(update, context)
    if text == BTN_SAVE_PASSWORD:
        return await begin_save_password_flow(update, context)

    try:
        saved_pw = await get_saved_password(update.effective_user.id)
    except Exception as exc:
        await update.message.reply_text(
            f"Supabase lookup error: {exc}",
            reply_markup=MAIN_KEYBOARD,
        )
        return ConversationHandler.END

    if saved_pw:
        asyncio.create_task(run_and_save_cookies(update, context, email=text, password=saved_pw))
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

    asyncio.create_task(run_and_save_cookies(update, context, email=email, password=password))
    return ConversationHandler.END


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("pending_login", None)
    context.user_data.pop("signup_password", None)
    if update.effective_user:
        await _close_pending_signup(update.effective_user.id)
    if update.message:
        await update.message.reply_text(
            f"Cancelled. Tap {BTN_GET_KEYBOARD} or {BTN_CREATE_ACCOUNT} whenever you want to start.",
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
    asyncio.create_task(run_and_save_cookies(update, context, email=email, password=password))


async def post_init(app: Application) -> None:
    global _cleanup_task
    get_http_client()
    await get_shared_browser(headless=True)
    _cleanup_task = asyncio.create_task(_cleanup_expired_sessions_loop())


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
            MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_CREATE_ACCOUNT}$"), begin_create_account_flow),
            MessageHandler(filters.TEXT & filters.Regex(f"^{BTN_SAVE_PASSWORD}$"), begin_save_password_flow),
        ],
        states={
            ASK_LOGIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_login)],
            ASK_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_password)],
            ASK_NEW_SAVED_PW: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_new_saved_password)],
            ASK_SIGNUP_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_signup_phone)],
            ASK_SIGNUP_OTP: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_signup_otp)],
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
    app.run_polling()


if __name__ == "__main__":
    main()
