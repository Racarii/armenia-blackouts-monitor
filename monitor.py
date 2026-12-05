#!/usr/bin/env python3
"""
Telegram channel outage monitor for ArmeniaBlackouts.
Checks public Telegram channel web preview (t.me/s/<channel>), analyzes relevant
posts with DeepSeek API, and sends alerts via Telegram Bot API.
Pure Python 3 standard library (no pip dependencies required).
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = BASE_DIR / ".env"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
DEFAULT_LOG_PATH = BASE_DIR / "monitor.log"
DEFAULT_LOCK_PATH = BASE_DIR / "monitor.lock"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

# Pre-filter: keep posts that mention Yerevan, Arabkir, Vratsakan, or Armenia-wide notices.
PREFILTER_RE = re.compile(
    r"ереван|yerevan|երևան|երեւան|"
    r"арабкир|arabkir|արաբկիր|"
    r"врац|vrats|վրաց|"
    r"по\s+всей\s+армени|по\s+всей\s+республик|во\s+всех\s+районах",
    re.IGNORECASE,
)

SYSTEM_PROMPT = """Ты — ассистент мониторинга отключений ЖКХ (электричество, вода, газ) в Ереване.
Твоя задача — определить, касается ли публикация из Telegram-канала ArmeniaBlackouts целевого адреса пользователя:

Целевой адрес:
- Город: Ереван
- Административный район: Арабкир (Arabkir)
- Улица: Врацакан (Vratsakan / Վրացական), возможные опечатки/склонения: Врацакана, Врацакани, ул. Врацакан
- Дом: 16/3 (корпус/дробь от дома 16)

Правила оценки (будь внимателен и точен):
1. Другие города и сёла (Абовян, Ванадзор, Касах, Зовуни, Арташат, Гюмри, Айнтап и т.д.) — НЕ касаются целевого адреса, даже если там есть «улица Арабкир» (например, «с. КАСАХ, АРАБКИРИ ул.» — это НЕ район Арабкир в Ереване!).
2. Другие районы Еревана (Кентрон, Нор Норк, Эребуни, Шенгавит, Малатия-Себастия, Аван, Давташен, Ачапняк, Канакер-Зейтун, Нубарашен) — НЕ касаются, если в том же посте не указаны также Арабкир/Врацакан.
3. Определи match_scope:
   - "exact_house": прямо указан дом 16/3 или дом 16 на ул. Врацакан в Ереване.
   - "house_range": указан диапазон домов на ул. Врацакан, в который попадает 16 или 16/3 (например, «дома 15–18 на улице Врацакан», «10–20», «14–22»).
   - "whole_street": указана улица Врацакан без конкретных номеров домов, либо в формате «г.ЕРЕВАН, ВРАЦАКАН ул.: N домов» (где номера домов не перечислены), либо «улица Врацакан (частично)».
   - "whole_district": указан весь административный район Арабкир целиком (или весь Ереван) без ограничения конкретными другими улицами. Если в посте перечислены конкретные улицы в Арабкире и среди них НЕТ Врацакан — это НЕ whole_district, а "none"!
   - "other_house_same_street": указана улица Врацакан, но перечислены только КОНКРЕТНЫЕ другие номера домов, куда 16 и 16/3 точно НЕ входят (например, «здания 21 по улице Врацакан» или «дома 21/1–21/2, 17 на улице Врацакан»).
   - "none": адрес Врацакан 16/3 не затронут.
4. Поле affects_address ставь true для match_scope in ("exact_house", "house_range", "whole_street", "whole_district") и false для ("other_house_same_street", "none").
5. Поле confidence:
   - "high" для exact_house, house_range, whole_street (вся улица)
   - "medium" для whole_street (частично / N домов) или whole_district
   - "low" для other_house_same_street или none.

Ответь СТРОГО валидным JSON-объектом без markdown-обёртки со следующими полями:
{
  "affects_address": true/false,
  "confidence": "high" | "medium" | "low",
  "match_scope": "exact_house" | "house_range" | "whole_street" | "whole_district" | "other_house_same_street" | "none",
  "utility_type": "электричество" | "вода" | "газ" | "другое",
  "outage_kind": "аварийное" | "плановое" | "неизвестно",
  "time_window": "дата и время отключения из поста или пустая строка",
  "reason": "1 короткое предложение на русском языке",
  "matched_fragment": "короткая точная цитата из поста (до 200 символов) с релевантным адресом или пустая строка"
}
"""


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def setup_logging(log_path: Path, verbose: bool) -> logging.Logger:
    logger = logging.getLogger("zhkh_monitor")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    try:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass

    return logger


def http_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: int = 25,
    retries: int = 3,
    logger: Optional[logging.Logger] = None,
) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {e.code} for {url}: {err_body}")
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                sleep_s = 2 * attempt
                if logger:
                    logger.warning("Transient HTTP %s (attempt %d/%d), retrying in %ds", e.code, attempt, retries, sleep_s)
                time.sleep(sleep_s)
                continue
            raise last_err
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < retries:
                sleep_s = 2 * attempt
                if logger:
                    logger.warning("Network error %s (attempt %d/%d), retrying in %ds", e, attempt, retries, sleep_s)
                time.sleep(sleep_s)
                continue
            raise
    assert last_err is not None
    raise last_err


def clean_html_text(raw_html: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    # Normalize spaces on each line while preserving paragraph structure
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(lines).strip()


def parse_channel_page(page_html: str, channel: str) -> List[Dict[str, Any]]:
    posts: List[Dict[str, Any]] = []
    blocks = re.split(r'(?=<div class="tgme_widget_message_wrap)', page_html)[1:]
    post_re = re.compile(rf'data-post="{re.escape(channel)}/(\d+)"', re.IGNORECASE)
    dt_re = re.compile(r'datetime="([^"]+)"')
    txt_re = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)

    for block in blocks:
        m_id = post_re.search(block)
        if not m_id:
            continue
        post_id = int(m_id.group(1))
        m_dt = dt_re.search(block)
        dt_str = m_dt.group(1) if m_dt else ""
        # Message block can contain reply preview text + actual text; take the last text div if multiple.
        txt_matches = txt_re.findall(block)
        text = clean_html_text(txt_matches[-1]) if txt_matches else ""
        posts.append(
            {
                "id": post_id,
                "datetime": dt_str,
                "text": text,
                "url": f"https://t.me/{channel}/{post_id}",
            }
        )
    posts.sort(key=lambda p: p["id"])
    return posts


def fetch_single_post(channel: str, post_id: int, logger: logging.Logger) -> Optional[Dict[str, Any]]:
    url = f"https://t.me/{channel}/{post_id}?embed=1"
    raw = http_request(url, logger=logger).decode("utf-8", errors="replace")
    dt_m = re.search(r'datetime="([^"]+)"', raw)
    txt_matches = re.findall(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', raw, re.S)
    if not txt_matches:
        return None
    return {
        "id": post_id,
        "datetime": dt_m.group(1) if dt_m else "",
        "text": clean_html_text(txt_matches[-1]),
        "url": f"https://t.me/{channel}/{post_id}",
    }


def fetch_new_posts(
    channel: str,
    last_post_id: int,
    max_pages: int,
    logger: logging.Logger,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Returns (new_posts_sorted_asc, latest_seen_id).
    If last_post_id == 0, fetches only the latest page.
    """
    all_by_id: Dict[int, Dict[str, Any]] = {}
    before_id: Optional[int] = None

    for page_idx in range(max_pages):
        url = f"https://t.me/s/{channel}"
        if before_id is not None:
            url += f"?before={before_id}"
        raw = http_request(url, logger=logger).decode("utf-8", errors="replace")
        page_posts = parse_channel_page(raw, channel)
        if not page_posts:
            logger.warning("No posts parsed from %s", url)
            break

        for p in page_posts:
            all_by_id[p["id"]] = p

        min_id = page_posts[0]["id"]
        logger.debug("Page %d fetched %d posts (ids %d..%d)", page_idx + 1, len(page_posts), min_id, page_posts[-1]["id"])

        if last_post_id <= 0 or min_id <= last_post_id:
            break
        before_id = min_id

    if not all_by_id:
        return [], last_post_id

    latest_id = max(all_by_id.keys())
    if last_post_id <= 0:
        return sorted(all_by_id.values(), key=lambda p: p["id"]), latest_id

    new_posts = [p for pid, p in sorted(all_by_id.items()) if pid > last_post_id]
    return new_posts, latest_id


def might_be_relevant(text: str) -> bool:
    if not text.strip():
        return False
    return bool(PREFILTER_RE.search(text))


def analyze_post_deepseek(
    post: Dict[str, Any],
    api_key: str,
    model: str,
    base_url: str,
    logger: logging.Logger,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Дата публикации (UTC): {post['datetime']}\n\nТекст поста:\n{post['text']}",
            },
        ],
    }

    raw = http_request(
        endpoint,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=45,
        retries=3,
        logger=logger,
    )
    resp = json.loads(raw.decode("utf-8"))
    usage = resp.get("usage", {})
    content = resp["choices"][0]["message"]["content"].strip()

    # Strip accidental markdown code fences if a model adds them
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)

    result = json.loads(content)
    return result, usage


def should_notify(
    analysis: Dict[str, Any],
    notify_whole_district: bool,
    notify_nearby_houses: bool,
) -> bool:
    scope = str(analysis.get("match_scope", "none")).strip().lower()
    if scope in ("exact_house", "house_range", "whole_street"):
        return True
    if scope == "whole_district" and notify_whole_district:
        return True
    if scope == "other_house_same_street" and notify_nearby_houses:
        return True
    if scope == "none":
        return False
    return bool(analysis.get("affects_address"))


def format_alert_html(post: Dict[str, Any], analysis: Dict[str, Any]) -> str:
    utility = str(analysis.get("utility_type", "другое")).lower()
    icon = {
        "электричество": "⚡",
        "вода": "💧",
        "газ": "🔥",
    }.get(utility, "⚠️")

    scope_labels = {
        "exact_house": "Точное совпадение (Врацакан 16/3)",
        "house_range": "Попадает в диапазон домов на Врацакан",
        "whole_street": "Улица Врацакан (целиком или без номеров домов)",
        "whole_district": "Весь район Арабкир",
        "other_house_same_street": "Соседние дома на Врацакан",
    }
    scope = str(analysis.get("match_scope", ""))
    scope_txt = scope_labels.get(scope, scope)

    kind = str(analysis.get("outage_kind", "")).strip()
    kind_part = f" ({kind})" if kind and kind != "неизвестно" else ""
    time_window = str(analysis.get("time_window", "")).strip()
    reason = str(analysis.get("reason", "")).strip()
    fragment = str(analysis.get("matched_fragment", "")).strip()

    parts = [
        f"{icon} <b>Отключение: {html.escape(utility)}{html.escape(kind_part)}</b>",
        f"📍 <b>Адрес:</b> Врацакан 16/3 — <i>{html.escape(scope_txt)}</i>",
    ]
    if time_window:
        parts.append(f"🕒 <b>Время:</b> {html.escape(time_window)}")
    if reason:
        parts.append(f"ℹ️ <b>Анализ:</b> {html.escape(reason)}")
    if fragment:
        parts.append(f"📝 <b>Фрагмент:</b>\n<blockquote>{html.escape(fragment[:400])}</blockquote>")
    parts.append(f'🔗 <a href="{html.escape(post["url"])}">Открыть пост #{post["id"]}</a>')

    msg = "\n".join(parts)
    if len(msg) > 4000:
        msg = msg[:3990] + "..."
    return msg


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text_html: str,
    logger: logging.Logger,
) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    raw = http_request(
        url,
        method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=20,
        retries=3,
        logger=logger,
    )
    resp = json.loads(raw.decode("utf-8"))
    if not resp.get("ok"):
        raise RuntimeError(f"Telegram API error: {resp}")
    return resp


def print_telegram_chats(bot_token: str, logger: logging.Logger) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
    raw = http_request(url, logger=logger)
    resp = json.loads(raw.decode("utf-8"))
    if not resp.get("ok"):
        raise RuntimeError(f"Telegram getUpdates failed: {resp}")
    seen = {}
    for upd in resp.get("result", []):
        msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or {}
        chat = msg.get("chat")
        if chat and "id" in chat:
            seen[chat["id"]] = {
                "id": chat["id"],
                "type": chat.get("type"),
                "username": chat.get("username"),
                "first_name": chat.get("first_name"),
                "title": chat.get("title"),
            }
    if not seen:
        print("Сообщений боту пока нет. Отправьте боту /start в Telegram и повторите --get-chat-id.")
    else:
        print(json.dumps(list(seen.values()), ensure_ascii=False, indent=2))


def load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {"last_post_id": 0, "notified_ids": [], "stats": {"total_prompt_tokens": 0, "total_completion_tokens": 0, "total_cache_hit_tokens": 0, "total_api_calls": 0}}
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    state["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    # Keep notified_ids bounded
    if len(state.get("notified_ids", [])) > 500:
        state["notified_ids"] = state["notified_ids"][-500:]
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


class FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.fp = None

    def __enter__(self):
        try:
            import fcntl  # Linux / Unix only

            self.fp = open(self.path, "w")
            fcntl.flock(self.fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            pass
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fp is not None:
            try:
                import fcntl

                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            self.fp.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="ArmeniaBlackouts outage monitor for Vratsakan 16/3")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram alerts and do not save state")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--get-chat-id", action="store_true", help="Query Telegram getUpdates to find chat_id")
    parser.add_argument("--send-test", action="store_true", help="Send a test message to Telegram and exit")
    parser.add_argument("--test-post", type=int, nargs="+", help="Fetch and analyze specific post ID(s) by ID")
    parser.add_argument("--init-lookback", type=int, default=0, help="On first run (no state), check last N posts")
    parser.add_argument("--no-prefilter", action="store_true", help="Disable local Yerevan/Arabkir pre-filter")
    args = parser.parse_args()

    load_dotenv(args.env_file)
    logger = setup_logging(args.log_file, args.verbose)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    deepseek_model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip()
    deepseek_base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    channel = os.environ.get("CHANNEL_USERNAME", "ArmeniaBlackouts").strip().lstrip("@")
    max_pages = int(os.environ.get("MAX_PAGES", "3"))
    prefilter_enabled = env_bool("PREFILTER_ENABLED", True) and not args.no_prefilter
    notify_whole_district = env_bool("NOTIFY_WHOLE_DISTRICT", True)
    notify_nearby_houses = env_bool("NOTIFY_NEARBY_HOUSES", False)

    if args.get_chat_id:
        if not bot_token:
            logger.error("TELEGRAM_BOT_TOKEN is required for --get-chat-id")
            return 1
        print_telegram_chats(bot_token, logger)
        return 0

    if args.send_test:
        if not bot_token or not chat_id:
            logger.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required for --send-test")
            return 1
        send_telegram_message(
            bot_token,
            chat_id,
            "✅ <b>Бот мониторинга отключений запущен и работает!</b>\n"
            f"Канал: @{html.escape(channel)}\n"
            "Адрес: Ереван, Арабкир, Врацакан 16/3",
            logger,
        )
        logger.info("Test message sent successfully.")
        return 0

    if args.test_post:
        if not deepseek_key:
            logger.error("DEEPSEEK_API_KEY is required for --test-post")
            return 1
        for pid in args.test_post:
            post = fetch_single_post(channel, pid, logger)
            if not post:
                logger.warning("Post #%d not found or empty", pid)
                continue
            passed = (not prefilter_enabled) or might_be_relevant(post["text"])
            logger.info("Post #%d (%s, %d chars) prefilter=%s", pid, post["datetime"], len(post["text"]), passed)
            if not passed:
                continue
            analysis, usage = analyze_post_deepseek(post, deepseek_key, deepseek_model, deepseek_base_url, logger)
            notify = should_notify(analysis, notify_whole_district, notify_nearby_houses)
            logger.info("Post #%d analysis=%s | notify=%s | usage=%s", pid, json.dumps(analysis, ensure_ascii=False), notify, usage)
            if notify and not args.dry_run and bot_token and chat_id:
                send_telegram_message(bot_token, chat_id, format_alert_html(post, analysis), logger)
                logger.info("Alert sent for test post #%d", pid)
        return 0

    if not deepseek_key:
        logger.error("DEEPSEEK_API_KEY is not set in %s or environment", args.env_file)
        return 1
    if not args.dry_run and (not bot_token or not chat_id):
        logger.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required (unless --dry-run)")
        return 1

    try:
        with FileLock(DEFAULT_LOCK_PATH):
            state = load_state(args.state_file)
            last_post_id = int(state.get("last_post_id", 0))
            notified_ids = set(state.get("notified_ids", []))
            stats = state.setdefault(
                "stats",
                {"total_prompt_tokens": 0, "total_completion_tokens": 0, "total_cache_hit_tokens": 0, "total_api_calls": 0},
            )

            posts, latest_id = fetch_new_posts(channel, last_post_id, max_pages, logger)

            if last_post_id == 0:
                if args.init_lookback > 0:
                    posts = posts[-args.init_lookback:]
                    logger.info("First run with --init-lookback %d: checking %d latest posts (latest=#%d)", args.init_lookback, len(posts), latest_id)
                else:
                    logger.info("First run: initializing state at latest post #%d (no backlog alerts)", latest_id)
                    if not args.dry_run and latest_id > 0:
                        state["last_post_id"] = latest_id
                        save_state(args.state_file, state)
                    return 0

            if not posts:
                logger.info("No new posts since #%d", last_post_id)
                return 0

            logger.info("Found %d new post(s) after #%d (up to #%d)", len(posts), last_post_id, posts[-1]["id"])
            new_last_id = last_post_id
            alerts_sent = 0

            for post in posts:
                pid = post["id"]
                text = post["text"]

                if prefilter_enabled and not might_be_relevant(text):
                    logger.info("Post #%d skipped by pre-filter (%d chars)", pid, len(text))
                    new_last_id = pid
                    continue

                try:
                    analysis, usage = analyze_post_deepseek(
                        post, deepseek_key, deepseek_model, deepseek_base_url, logger
                    )
                except Exception as exc:
                    logger.error("DeepSeek failed on post #%d: %s (stopping here so next run retries)", pid, exc)
                    break

                stats["total_api_calls"] = stats.get("total_api_calls", 0) + 1
                stats["total_prompt_tokens"] = stats.get("total_prompt_tokens", 0) + int(usage.get("prompt_tokens", 0))
                stats["total_completion_tokens"] = stats.get("total_completion_tokens", 0) + int(usage.get("completion_tokens", 0))
                stats["total_cache_hit_tokens"] = stats.get("total_cache_hit_tokens", 0) + int(usage.get("prompt_cache_hit_tokens", 0))

                notify = should_notify(analysis, notify_whole_district, notify_nearby_houses)
                logger.info(
                    "Post #%d: scope=%s affects=%s notify=%s tokens=(in:%s cache_hit:%s out:%s) reason=%s",
                    pid,
                    analysis.get("match_scope"),
                    analysis.get("affects_address"),
                    notify,
                    usage.get("prompt_tokens"),
                    usage.get("prompt_cache_hit_tokens"),
                    usage.get("completion_tokens"),
                    analysis.get("reason"),
                )

                if notify and pid not in notified_ids:
                    msg_html = format_alert_html(post, analysis)
                    if args.dry_run:
                        logger.info("[DRY-RUN] Would send alert for #%d:\n%s", pid, msg_html)
                    else:
                        try:
                            send_telegram_message(bot_token, chat_id, msg_html, logger)
                            notified_ids.add(pid)
                            alerts_sent += 1
                            logger.info("Sent Telegram alert for post #%d", pid)
                        except Exception as exc:
                            logger.error("Telegram send failed on post #%d: %s (stopping so next run retries)", pid, exc)
                            break

                new_last_id = pid

            if not args.dry_run:
                state["last_post_id"] = max(last_post_id, new_last_id)
                state["notified_ids"] = sorted(notified_ids)
                save_state(args.state_file, state)

            logger.info("Done. last_post_id=%d, alerts_sent=%d", max(last_post_id, new_last_id), alerts_sent)
            return 0
    except BlockingIOError:
        logger.warning("Another instance is already running (lockfile busy), exiting.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
