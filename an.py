import datetime
import http.cookiejar
import json
import os
import random
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request

# ======================= ۱. تنظیمات از متغیرهای محیطی گیت‌هاب =======================
MY_USER = os.getenv("MYDOT_USER", "").strip()
MY_PASS = os.getenv("MYDOT_PASS", "").strip()

MAX_RUN_MINUTES = float(os.getenv("MAX_RUN_MINUTES", "225"))  # ۳ ساعت و ۴۵ دقیقه برای کرون ۴ ساعته
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "20"))                 # تعداد نفر در هر صفحه (سبک و سریع)
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "60"))     # تایم‌اوت درخواست (ثانیه)

# مکث طبیعی برای جلوگیری از خطای مداوم 429
MIN_DELAY = float(os.getenv("MIN_DELAY", "5.0"))
MAX_DELAY = float(os.getenv("MAX_DELAY", "12.0"))
BREAK_EVERY_MIN = int(os.getenv("BREAK_EVERY_MIN", "12"))
BREAK_EVERY_MAX = int(os.getenv("BREAK_EVERY_MAX", "18"))
BREAK_DURATION_MIN = int(os.getenv("BREAK_DURATION_MIN", "25"))
BREAK_DURATION_MAX = int(os.getenv("BREAK_DURATION_MAX", "60"))

BASE_API = "https://api.mydot.one/mydot/api/v1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
UNFOLLOWED_FILE = os.path.join(BASE_DIR, "unfollowed_all.txt")
FAILED_FILE = os.path.join(BASE_DIR, "unfollow_failed.txt")

# ذخیره کوکی در پوشه موقت سیستم تا هرگز در مخزن گیت‌هاب کامیت نشود
COOKIE_FILE = os.path.join(tempfile.gettempdir(), "mydot_unfollow_cookie.txt")

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE

RUN_START_MONO = time.monotonic()


class RunTimeLimitReached(Exception):
    """پایان تمیز نوبت با رسیدن به سقف زمان اجرا"""


def remaining_run_seconds() -> float:
    if MAX_RUN_MINUTES <= 0:
        return 1e9
    return (MAX_RUN_MINUTES * 60.0) - (time.monotonic() - RUN_START_MONO)


def check_time_limit() -> None:
    if remaining_run_seconds() <= 5.0:
        raise RunTimeLimitReached()


def safe_sleep(seconds: float) -> None:
    if seconds <= 0:
        return
    if remaining_run_seconds() <= seconds + 3.0:
        raise RunTimeLimitReached()
    time.sleep(seconds)


def log(msg: str) -> None:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} IRST] {msg}", flush=True)


def load_id_file(filepath: str) -> set:
    if not os.path.exists(filepath):
        return set()
    with open(filepath, "r", encoding="utf-8") as f:
        return {line.strip().split()[0] for line in f if line.strip()}


def append_line(filepath: str, text: str) -> None:
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def wait_for_internet() -> None:
    while True:
        check_time_limit()
        try:
            with socket.create_connection(("8.8.8.8", 53), timeout=4):
                return
        except OSError:
            log("[NET] اینترنت قطع است؛ انتظار برای اتصال مجدد...")
            safe_sleep(10)


def extract_throttle_seconds(res: dict) -> int:
    jitter = random.randint(2, 5)
    data = res.get("data")
    if isinstance(data, dict) and data.get("retry_after") is not None:
        try:
            return int(float(data["retry_after"])) + jitter
        except (ValueError, TypeError):
            pass
    m = re.search(
        r"Expected available in\s+(\d+(?:\.\d+)?)\s+seconds?",
        res.get("raw") or "",
        re.IGNORECASE,
    )
    if m:
        return int(float(m.group(1))) + jitter
    return 35 + jitter


def sleep_with_countdown(total_seconds: int, reason: str = "محدودیت نرخ سرور") -> None:
    if remaining_run_seconds() <= total_seconds + 10:
        log(f"[STOP] زمان انتظار ({total_seconds}s) بیشتر از وقت باقی‌مانده این نوبت است؛ خروج تمیز برای ذخیره تاریخچه.")
        raise RunTimeLimitReached()

    resume_time = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=3, minutes=30, seconds=total_seconds)
    )
    log(
        f"[PAUSE] {reason} | توقف {total_seconds} ثانیه "
        f"(ادامه ساعت {resume_time.strftime('%H:%M:%S')} IRST)"
    )

    remaining = total_seconds
    while remaining > 0:
        step = min(60, remaining)
        safe_sleep(step)
        remaining -= step
        if remaining > 0:
            mins = remaining // 60
            secs = remaining % 60
            log(f"[WAIT] باقی‌مانده: {mins} دقیقه و {secs} ثانیه...")


class MyDotClient:
    def __init__(self, username: str, password: str, cookie_path: str):
        self.username = username
        self.password = password
        self.cookie_path = cookie_path
        self.active_username = username.lstrip("@")
        self.active_user_id = ""

        self.cj = http.cookiejar.MozillaCookieJar(cookie_path)
        if os.path.exists(cookie_path):
            try:
                self.cj.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass

        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=SSL_CONTEXT),
            urllib.request.HTTPCookieProcessor(self.cj),
        )

    def _csrf(self) -> str:
        for c in self.cj:
            if c.name in ("csrftoken", "csrf_token"):
                return c.value
        return ""

    def _save_cookies(self) -> None:
        try:
            self.cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass

    def reset_cookies(self) -> None:
        self.cj.clear()
        if os.path.exists(self.cookie_path):
            try:
                os.remove(self.cookie_path)
            except Exception:
                pass

    def request(self, endpoint: str, method: str = "GET", body=None, max_net_retries: int = 4) -> dict:
        url = endpoint if endpoint.startswith("http") else (BASE_API + endpoint)
        m = method.upper()
        net_try = 0

        while True:
            check_time_limit()
            headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36",
                "Origin": "https://mydot.one",
                "Referer": f"https://mydot.one/@{self.active_username}",
            }
            csrf = self._csrf()
            if csrf:
                headers["X-CSRFToken"] = csrf

            data = None
            if m == "POST":
                headers["Content-Type"] = "application/json"
                data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")

            req = urllib.request.Request(url, data=data, headers=headers, method=m)
            try:
                with self.opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    self._save_cookies()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    return {"code": resp.getcode(), "data": parsed, "raw": raw}

            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                self._save_cookies()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                return {"code": e.code, "data": parsed, "raw": raw}

            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as err:
                net_try += 1
                log(f"[WARN] تایم‌اوت/خطای شبکه ({net_try}/{max_net_retries}): {err}")
                if net_try >= max_net_retries:
                    return {"code": 0, "data": None, "raw": str(err)}
                wait_for_internet()
                safe_sleep(5 * net_try)

    def _load_profile(self) -> bool:
        res = self.request("/auth/profile/", "GET")
        if res["code"] == 200 and isinstance(res.get("data"), dict):
            pdata = res["data"]
            uobj = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
            uname = str(uobj.get("username") or "").strip()
            uid = str(uobj.get("id") or "").strip()
            if uname:
                self.active_username = uname
                self.active_user_id = uid
                return True
        return False

    def login(self, force: bool = False) -> bool:
        if force:
            self.reset_cookies()
        elif os.path.exists(self.cookie_path) and (time.time() - os.path.getmtime(self.cookie_path)) < 43200:
            if self._load_profile():
                log(f"[AUTH] نشست قبلی فعال است (@{self.active_username}).")
                return True
            self.reset_cookies()

        log(f"[AUTH] در حال ورود به حساب ({self.username})...")
        res = self.request("/auth/login/", "POST", {
            "identifier": self.username,
            "password": self.password,
        })
        if res["code"] == 200:
            self._load_profile()
            log(f"[OK] ورود موفق به پیج @{self.active_username}.")
            return True

        log(f"[ERR] خطا در لاگین (کد {res['code']}): {(res.get('raw') or '')[:180]}")
        return False

    def safe_call(self, endpoint: str, method: str = "GET", body=None) -> dict:
        while True:
            check_time_limit()
            res = self.request(endpoint, method, body)
            raw_low = (res.get("raw") or "").lower()

            if res["code"] == 429 or "throttled" in raw_low or "expected available in" in raw_low:
                wait_sec = extract_throttle_seconds(res)
                log(f"[THROTTLE] {(res.get('raw') or '').strip()}")
                sleep_with_countdown(wait_sec, reason="محدودیت نرخ سرور (429)")
                continue

            if res["code"] == 401:
                log("[AUTH] سشن منقضی شد؛ ورود مجدد...")
                if not self.login(force=True):
                    raise RunTimeLimitReached()
                continue

            return res


def extract_user_obj(row: dict, my_id: str, my_username: str) -> dict:
    if not isinstance(row, dict):
        return {}
    my_low = my_username.lower()

    for k in ("following", "target", "user", "profile", "follower"):
        u = row.get(k)
        if isinstance(u, dict) and u.get("id") and u.get("username"):
            uid = str(u["id"]).strip()
            uname = str(u["username"]).strip().lower()
            if (my_id and uid == my_id) or uname == my_low:
                continue
            return u

    if row.get("id") and row.get("username"):
        uid = str(row["id"]).strip()
        uname = str(row["username"]).strip().lower()
        if not ((my_id and uid == my_id) or uname == my_low):
            return row
    return {}


def fetch_following_page(client: MyDotClient, endpoint: str) -> tuple:
    """دریافت فقط یک صفحه از دنبال‌شوندگان. خروجی: (users, next_url, total_count, ok)"""
    res = client.safe_call(endpoint, "GET")
    if res["code"] != 200 or res["data"] is None:
        log(f"[WARN] خطا در خواندن صفحه (کد {res['code']}): {(res.get('raw') or '')[:120]}")
        return [], None, None, False

    data = res["data"]
    if isinstance(data, dict):
        rows = data.get("results") or []
        next_url = data.get("next")
        total_count = data.get("count")
    elif isinstance(data, list):
        rows = data
        next_url = None
        total_count = len(rows)
    else:
        rows = []
        next_url = None
        total_count = 0

    users = []
    seen = set()
    for row in rows:
        u = extract_user_obj(row, client.active_user_id, client.active_username)
        if not u:
            continue
        uid = str(u["id"]).strip()
        if uid in seen:
            continue
        seen.add(uid)
        users.append((uid, str(u.get("username") or "User").strip()))

    return users, next_url, total_count, True


def main() -> None:
    if not MY_USER or not MY_PASS:
        log("[ERR] متغیرهای MYDOT_USER و MYDOT_PASS باید در Secrets گیت‌هاب تنظیم شوند.")
        sys.exit(1)

    wait_for_internet()
    client = MyDotClient(MY_USER, MY_PASS, COOKIE_FILE)
    if not client.login():
        sys.exit(1)

    current_page_size = PAGE_SIZE
    base_endpoint = f"/auth/{client.active_username}/following/?page_size={current_page_size}"
    endpoint = base_endpoint

    done_ids = load_id_file(FAILED_FILE)
    total_unfollowed_session = 0
    failed_session = 0
    since_break = 0
    next_break = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)
    consecutive_fetch_errors = 0

    log(
        f"[START] شروع آنفالو کامل پیج @{client.active_username} روی گیت‌هاب "
        f"(حداکثر زمان نوبت: {int(MAX_RUN_MINUTES)} دقیقه)"
    )

    try:
        while True:
            check_time_limit()
            log(f"[FETCH] دریافت دسته بعدی دنبال‌شوندگان @{client.active_username}...")
            page_users, next_url, total_count, ok = fetch_following_page(client, endpoint)

            if not ok:
                consecutive_fetch_errors += 1
                if consecutive_fetch_errors >= 2 and current_page_size > 10:
                    current_page_size = 10
                    base_endpoint = f"/auth/{client.active_username}/following/?page_size={current_page_size}"
                    endpoint = base_endpoint
                    log("[INFO] کاهش خودکار حجم هر صفحه به ۱۰ نفر برای سرعت بیشتر...")
                log("[WAIT] مکث ۱۵ ثانیه و تلاش مجدد...")
                safe_sleep(15)
                continue

            consecutive_fetch_errors = 0
            if not page_users:
                log("[DONE] لیست دنبال‌شوندگان کاملاً صفر شد!")
                break

            targets = [(uid, uname) for uid, uname in page_users if uid not in done_ids]
            count_txt = str(total_count) if total_count is not None else "نامشخص"
            log(f"[LIST] باقی‌مانده کل در پیج: {count_txt} | آماده آنفالو در این دسته: {len(targets)} نفر")

            if not targets:
                if next_url:
                    endpoint = next_url
                    safe_sleep(1.5)
                    continue
                log("[DONE] همه کاربران قابل آنفالو پاک شدند!")
                break

            unfollowed_in_page = 0
            for uid, uname in targets:
                check_time_limit()
                log(f"[UNFOLLOW] آنفالو @{uname}...")
                res = client.safe_call("/auth/unfollow/", "POST", {"target_id": uid})

                if res["code"] in (200, 201, 204):
                    done_ids.add(uid)
                    total_unfollowed_session += 1
                    unfollowed_in_page += 1
                    since_break += 1
                    append_line(UNFOLLOWED_FILE, f"{uid} @{uname}")
                    log(f"[OK] @{uname} آنفالو شد | تعداد این نوبت: {total_unfollowed_session}")

                    if since_break >= next_break:
                        since_break = 0
                        next_break = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)
                        br = round(random.uniform(BREAK_DURATION_MIN, BREAK_DURATION_MAX), 1)
                        log(f"[WAIT] استراحت کوتاه ({br} ثانیه)...")
                        safe_sleep(br)
                    else:
                        safe_sleep(round(random.uniform(MIN_DELAY, MAX_DELAY), 1))

                elif res["code"] in (400, 403, 404):
                    done_ids.add(uid)
                    failed_session += 1
                    append_line(FAILED_FILE, f"{uid} @{uname}")
                    log(f"[SKIP] @{uname} رد شد (کد {res['code']}): {(res.get('raw') or '')[:100]}")
                    safe_sleep(random.uniform(1.0, 2.0))

                else:
                    log(f"[WARN] خطای موقت برای @{uname} (کد {res['code']}) | مکث ۱۰ ثانیه...")
                    safe_sleep(10)

            if unfollowed_in_page > 0:
                endpoint = base_endpoint
                safe_sleep(random.uniform(1.5, 3.0))
            elif next_url:
                endpoint = next_url
                safe_sleep(random.uniform(1.5, 3.0))
            else:
                log("[DONE] کاربر قابل آنفالوی دیگری باقی نمانده است.")
                break

    except RunTimeLimitReached:
        log("[TIME] زمان مجاز این نوبت به پایان رسید؛ خروج تمیز برای ذخیره تاریخچه.")
    except KeyboardInterrupt:
        log("[STOP] توقف دستی.")
    except Exception as e:
        log(f"[ERR] خطای غیرمنتظره: {e}")
    finally:
        log(
            f"[REPORT] گزارش نهایی این نوبت:\n"
            f"   • آنفالوهای موفق این نوبت: {total_unfollowed_session}\n"
            f"   • موارد ردشده در این نوبت: {failed_session}"
        )


if __name__ == "__main__":
    main()
