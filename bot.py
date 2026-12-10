import asyncio
import html
import json
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from telegram import (
    Bot,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))
EVENT_SECRET = os.getenv("EVENT_SECRET", "").strip()
ADMIN_CHAT_ID_ENV = os.getenv("ADMIN_CHAT_ID", "").strip()
EXTRA_CHAT_IDS_ENV = os.getenv("EXTRA_CHAT_IDS", "").strip()
SCHEDULE_CHANNEL_URL = os.getenv("SCHEDULE_CHANNEL_URL", "https://t.me/s/electronewsboryspil").strip()
TARGET_GROUP = "5.2"
SYNC_INTERVAL_SECONDS = int(os.getenv("SYNC_INTERVAL_SECONDS", "900"))  # 15 хв
BATTERY_STALE_MINUTES = int(os.getenv("BATTERY_STALE_MINUTES", "30"))

STATE_FILE = "state.json"
KYIV_TZ = timezone(timedelta(hours=2))
STATE_HEADER = "⚙️ STATE_DB (не видаляти):"

BTN_STATUS = "📊 Статус"
BTN_SYNC = "📅 Оновити графік"

UA_MONTHS = {
    "січня": 1,
    "лютого": 2,
    "березня": 3,
    "квітня": 4,
    "травня": 5,
    "червня": 6,
    "липня": 7,
    "серпня": 8,
    "вересня": 9,
    "жовтня": 10,
    "листопада": 11,
    "грудня": 12,
}


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_STATUS), KeyboardButton(BTN_SYNC)]],
        resize_keyboard=True,
    )


def parse_chat_id(raw: str) -> int | None:
    raw = raw.strip()
    return int(raw) if raw and raw.lstrip("-").isdigit() else None


def get_extra_env_ids() -> list[int]:
    ids = []
    for part in EXTRA_CHAT_IDS_ENV.split(","):
        cid = parse_chat_id(part)
        if cid is not None:
            ids.append(cid)
    return ids


def load_local_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def save_local_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def resolve_admin_chat_id(fallback_chat_id: int | None = None) -> int | None:
    env_admin = parse_chat_id(ADMIN_CHAT_ID_ENV)
    if env_admin is not None:
        return env_admin

    local = load_local_state()
    meta = local.get("_meta") if isinstance(local.get("_meta"), dict) else {}
    saved_admin = meta.get("admin_chat_id") or meta.get("chat_id")
    if isinstance(saved_admin, int):
        return saved_admin

    return fallback_chat_id


async def load_persistent_state(bot: Bot, fallback_chat_id: int | None = None) -> tuple[dict, int | None]:
    admin_id = resolve_admin_chat_id(fallback_chat_id)
    local = load_local_state()
    if local:
        return local, admin_id

    if admin_id is not None:
        try:
            chat = await bot.get_chat(admin_id)
            pinned = getattr(chat, "pinned_message", None)
            if pinned and pinned.text and pinned.text.startswith(STATE_HEADER):
                raw_json = pinned.text[len(STATE_HEADER):].strip()
                data = json.loads(raw_json)
                if isinstance(data, dict):
                    save_local_state(data)
                    return data, admin_id
        except Exception as e:
            print(f"Не вдалося прочитати стан із закріпленого повідомлення: {e}")

    return {}, admin_id


async def save_persistent_state(bot: Bot, admin_chat_id: int, state: dict) -> None:
    save_local_state(state)
    payload = f"{STATE_HEADER}\n{json.dumps(state, ensure_ascii=False)}"

    try:
        chat = await bot.get_chat(admin_chat_id)
        pinned = getattr(chat, "pinned_message", None)
        if pinned and pinned.text and pinned.text.startswith(STATE_HEADER):
            if pinned.text != payload:
                await bot.edit_message_text(
                    chat_id=admin_chat_id,
                    message_id=pinned.message_id,
                    text=payload,
                )
            return

        sent = await bot.send_message(chat_id=admin_chat_id, text=payload)
        await bot.pin_chat_message(
            chat_id=admin_chat_id,
            message_id=sent.message_id,
            disable_notification=True,
        )
    except Exception as e:
        print(f"Не вдалося зберегти стан у закріплене повідомлення: {e}")


def get_all_recipients(state: dict, admin_chat_id: int) -> list[int]:
    meta = state.get("_meta") if isinstance(state.get("_meta"), dict) else {}
    subs = meta.get("subscribers") if isinstance(meta.get("subscribers"), list) else []
    recipients = {admin_chat_id}
    for cid in subs:
        if isinstance(cid, int):
            recipients.add(cid)
    for cid in get_extra_env_ids():
        recipients.add(cid)
    return list(recipients)


def format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} год {minutes:02d} хв"
    if minutes > 0:
        return f"{minutes} хв {secs:02d} сек"
    return f"{secs} сек"


def format_dt(iso_str: str | None) -> str:
    if not iso_str:
        return "немає даних"
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%d.%m %H:%M:%S")
    except ValueError:
        return iso_str


def format_client_name(client: str) -> str:
    cleaned = re.sub(r"\s*\bбойлер\b\s*", " ", client, flags=re.IGNORECASE).strip()
    return cleaned or client


# --- Акумулятори 24В / 12В ---

def _normalize_soc(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = round(float(val))
    except (TypeError, ValueError):
        return None
    if 0 <= num <= 100:
        return int(num)
    return None


def _parse_optional_local_dt(raw_ts) -> datetime | None:
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(raw_ts))
        if dt.tzinfo is not None:
            return dt.astimezone(KYIV_TZ).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


async def update_battery_state(bot: Bot, payload: dict) -> tuple[bool, str]:
    soc_24 = _normalize_soc(payload.get("24v_soc", payload.get("soc_24v")))
    soc_12 = _normalize_soc(payload.get("12v_soc", payload.get("soc_12v")))

    if soc_24 is None and soc_12 is None:
        return False, "Передай коректні значення 24v_soc або 12v_soc (0..100)"

    state, admin_chat_id = await load_persistent_state(bot, None)
    if admin_chat_id is None:
        return False, "Невідомий головний чат. Напиши /start у групі."

    parsed_ts = _parse_optional_local_dt(payload.get("timestamp"))
    now_iso = (parsed_ts or datetime.now(KYIV_TZ).replace(tzinfo=None)).isoformat()
    bat = state.get("_battery") if isinstance(state.get("_battery"), dict) else {}

    if soc_24 is not None:
        bat["soc_24v"] = soc_24
    if soc_12 is not None:
        bat["soc_12v"] = soc_12
    bat["updated_at"] = now_iso

    state["_battery"] = bat
    meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
    meta["admin_chat_id"] = admin_chat_id
    state["_meta"] = meta

    await save_persistent_state(bot, admin_chat_id, state)
    return True, "OK"


def get_battery_lines(state: dict, ref_dt: datetime | None = None) -> list[str]:
    bat = state.get("_battery")
    if not isinstance(bat, dict):
        return []

    soc_24 = bat.get("soc_24v")
    soc_12 = bat.get("soc_12v")
    if soc_24 is None and soc_12 is None:
        return []

    now_local = ref_dt or datetime.now(KYIV_TZ).replace(tzinfo=None)
    updated_dt = _parse_optional_local_dt(bat.get("updated_at"))

    stale_suffix = ""
    if updated_dt is None:
        stale_suffix = " *(час оновлення невідомий)*"
    else:
        age_sec = (now_local - updated_dt).total_seconds()
        if age_sec >= BATTERY_STALE_MINUTES * 60:
            stale_suffix = f" *(оновлено {format_duration(age_sec)} тому)*"

    v24_str = f"*{soc_24}%*" if soc_24 is not None else "*н/д*"
    v12_str = f"*{soc_12}%*" if soc_12 is not None else "*н/д*"
    return [
        f"🔋 Акумулятор 24В: {v24_str}{stale_suffix}",
        f"🔋 Акумулятор 12В: {v12_str}{stale_suffix}",
    ]


# --- Парсинг графіка @electronewsboryspil для групи 5.2 ---

def _time_to_minutes(hhmm: str) -> int:
    hh, mm = map(int, hhmm.split(":"))
    return hh * 60 + mm


def _minutes_to_hhmm(mins: int) -> str:
    if mins >= 1440:
        return "24:00"
    hh, mm = divmod(mins, 60)
    return f"{hh:02d}:{mm:02d}"


def parse_electronews_schedule(text: str, target_group: str = TARGET_GROUP, now_dt: datetime | None = None) -> dict | None:
    if "Групи 5.1 і 5.2" not in text and "Розклад відключень" not in text:
        return None

    now_dt = now_dt or datetime.now(KYIV_TZ).replace(tzinfo=None)

    sched_date = now_dt.strftime("%Y-%m-%d")
    date_match = re.search(
        r"Прогноз на\s+(\d{1,2})\s+(січня|лютого|березня|квітня|травня|червня|липня|серпня|вересня|жовтня|листопада|грудня)",
        text,
        re.IGNORECASE,
    )
    if date_match:
        day = int(date_match.group(1))
        month = UA_MONTHS[date_match.group(2).lower()]
        year = now_dt.year
        if now_dt.month == 12 and month == 1:
            year += 1
        elif now_dt.month == 1 and month == 12:
            year -= 1
        try:
            sched_date = datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            pass

    as_of_match = re.search(r"станом на\s+([0-2]?\d:[0-5]\d)", text, re.IGNORECASE)
    as_of = as_of_match.group(1) if as_of_match else ""

    block_match = re.search(
        r"Групи\s+5\.1\s+і\s+5\.2\s*\n(.*?)(?:\n\s*\n|\nГрупи\s+\d|\Z)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not block_match:
        return None

    block = block_match.group(1)
    events = []

    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        grp_match = re.search(r"\((\d\.\d)\)", line)
        if grp_match and grp_match.group(1) != target_group:
            continue

        t_match = re.search(r"([0-2]?\d:[0-5]\d)", line)
        if not t_match:
            continue

        mins = _time_to_minutes(t_match.group(1))
        low = line.lower()
        if "відключення" in low or "⚫" in line:
            events.append((mins, "off"))
        elif "увімкнення" in low or "🟢" in line:
            events.append((mins, "on"))

    if not events:
        return None

    events.sort(key=lambda x: x[0])

    slots = []
    off_start = None
    for mins, kind in events:
        if kind == "off":
            if off_start is None:
                off_start = mins
        elif kind == "on":
            if off_start is not None and mins > off_start:
                slots.append([off_start, mins])
                off_start = None

    if off_start is not None and off_start < 1440:
        slots.append([off_start, 1440])

    return {
        "group": target_group,
        "date": sched_date,
        "as_of": as_of,
        "slots": slots,
        "updated_at": now_dt.isoformat(),
    }


def fetch_latest_schedule_from_channel() -> dict | None:
    req = urllib.request.Request(
        SCHEDULE_CHANNEL_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "uk-UA,uk;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw_html = resp.read().decode("utf-8", errors="ignore")

    msg_blocks = re.findall(
        r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
        raw_html,
        re.DOTALL,
    )

    now_dt = datetime.now(KYIV_TZ).replace(tzinfo=None)
    for block in reversed(msg_blocks):
        clean_text = re.sub(r"<br\s*/?>", "\n", block, flags=re.IGNORECASE)
        clean_text = re.sub(r"<[^>]+>", "", clean_text)
        clean_text = html.unescape(clean_text)

        parsed = parse_electronews_schedule(clean_text, TARGET_GROUP, now_dt)
        if parsed:
            return parsed

    return None


def get_schedule_summary_lines(state: dict, ref_dt: datetime, is_connected: bool | None) -> list[str]:
    sched = state.get("_schedule")
    if not isinstance(sched, dict) or not sched.get("slots"):
        return []

    today_str = ref_dt.strftime("%Y-%m-%d")
    sched_date = sched.get("date", "")
    if sched_date and sched_date != today_str:
        return [f"*🗓 Графік 5.2: застарів (був на {sched_date})*"]

    slots = sched["slots"]
    now_mins = ref_dt.hour * 60 + ref_dt.minute
    slots_str = ", ".join(f"{_minutes_to_hhmm(s)}–{_minutes_to_hhmm(e)}" for s, e in slots)

    active_slot = None
    for s, e in slots:
        if s <= now_mins < e:
            active_slot = (s, e)
            break

    lines = [f"*🗓 Графік 5.2: {slots_str}*"]

    if active_slot is not None:
        end_str = _minutes_to_hhmm(active_slot[1])
        rem_sec = (active_slot[1] - now_mins) * 60 - ref_dt.second
        if active_slot[1] >= 1440:
            lines.append("⏭ Наступне вкл (5.2): *після 24:00 (очікується графік на завтра)*")
        else:
            lines.append(f"⏭ Наступне вкл (5.2): *{end_str}* (через {format_duration(rem_sec)})")
    else:
        next_start = None
        for s, e in slots:
            if s > now_mins:
                next_start = s
                break

        if next_start is not None:
            start_str = _minutes_to_hhmm(next_start)
            rem_sec = (next_start - now_mins) * 60 - ref_dt.second
            lines.append(f"⏭ Наступне викл (5.2): *{start_str}* (через {format_duration(rem_sec)})")
        else:
            lines.append("⏭ Наступне викл (5.2): *сьогодні більше не планується*")

    return lines


# --- Парсинг Keenetic ---

def parse_keenetic_message(text: str, fallback_dt: datetime):
    client = None
    status = None

    ua_match = re.search(
        r"[«\"']([^»\"']+)[»\"'].*?\b(підключено|відключено)\b",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if ua_match:
        client = ua_match.group(1).strip()
        raw_status = ua_match.group(2).lower()
        status = "connected" if raw_status == "підключено" else "disconnected"

    if not client or not status:
        en_match = re.search(
            r"Network client\s+['\"]([^'\"]+)['\"].*?\b(connected|disconnected)\b",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if en_match:
            client = en_match.group(1).strip()
            status = en_match.group(2).lower()

    if not client or not status:
        return None

    time_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\b", text)
    date_match = re.search(
        r"\b(\d{1,2})\s+(січня|лютого|березня|квітня|травня|червня|липня|серпня|вересня|жовтня|листопада|грудня)\b",
        text,
        re.IGNORECASE,
    )

    event_dt = fallback_dt
    if date_match:
        day = int(date_match.group(1))
        month = UA_MONTHS[date_match.group(2).lower()]
        year = fallback_dt.year
        if fallback_dt.month == 12 and month == 1:
            year += 1
        elif fallback_dt.month == 1 and month == 12:
            year -= 1
        try:
            event_dt = event_dt.replace(year=year, month=month, day=day)
        except ValueError:
            pass

    if time_match:
        hh = int(time_match.group(1))
        mm = int(time_match.group(2))
        ss = int(time_match.group(3)) if time_match.group(3) else 0
        candidate = event_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if not date_match and candidate > fallback_dt:
            candidate -= timedelta(days=1)
        event_dt = candidate

    return client, status, event_dt


def build_status_text(state: dict) -> str:
    clients = {k: v for k, v in state.items() if not k.startswith("_") and isinstance(v, dict)}
    now_local = datetime.now(KYIV_TZ).replace(tzinfo=None)
    bat_lines = get_battery_lines(state, now_local)

    if not clients:
        sched_lines = get_schedule_summary_lines(state, now_local, None)
        extra_parts = []
        if sched_lines:
            extra_parts.append("\n".join(sched_lines))
        if bat_lines:
            extra_parts.append("\n".join(bat_lines))
        extra = ("\n\n" + "\n\n".join(extra_parts)) if extra_parts else ""
        return f"Поки що немає збережених даних про клієнтів.{extra}"

    blocks = ["📊 *Поточний стан:*"]

    for client, info in clients.items():
        current_status = info.get("last_status", "unknown")
        last_change = info.get("last_change")

        if current_status == "connected":
            badge = "🟢Підключено"
            is_conn = True
        elif current_status == "disconnected":
            badge = "🔴Відключено"
            is_conn = False
        else:
            badge = f"⚪Невідомо (`{current_status}`)"
            is_conn = None

        display_name = format_client_name(client)
        lines = [
            f"\n{badge}",
            f"📌 *{display_name}*",
            f"🕒 Остання зміна: `{format_dt(last_change)}`",
        ]

        if current_status == "disconnected" and info.get("last_disconnected"):
            disc_dt = datetime.fromisoformat(info["last_disconnected"])
            active_outage = (now_local - disc_dt).total_seconds()
            if active_outage >= 0:
                lines.append(f"⏱ Триває зараз: *{format_duration(active_outage)}*")

        sched_lines = get_schedule_summary_lines(state, now_local, is_conn)
        if sched_lines:
            lines.extend(sched_lines)

        if bat_lines:
            lines.extend(bat_lines)

        blocks.append("\n".join(lines))

    return "\n".join(blocks)


async def sync_schedule_now(bot: Bot, fallback_chat_id: int | None = None) -> tuple[bool, str]:
    state, admin_chat_id = await load_persistent_state(bot, fallback_chat_id)
    if admin_chat_id is None:
        return False, "Невідомий головний чат. Напиши /start у групі."

    try:
        parsed = await asyncio.to_thread(fetch_latest_schedule_from_channel)
    except Exception as e:
        return False, f"Помилка завантаження каналу: {e}"

    if not parsed:
        return False, "Не знайдено свіжого розкладу для групи 5.2 у каналі."

    state["_schedule"] = parsed
    meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
    meta["admin_chat_id"] = admin_chat_id
    state["_meta"] = meta

    await save_persistent_state(bot, admin_chat_id, state)

    slots_str = ", ".join(f"{_minutes_to_hhmm(s)}–{_minutes_to_hhmm(e)}" for s, e in parsed["slots"])
    as_of_txt = f" (станом на {parsed['as_of']})" if parsed.get("as_of") else ""
    return True, f"✅ Графік 5.2 на `{parsed['date']}`{as_of_txt} оновлено:\n*🗓 Графік 5.2: {slots_str}*"


async def background_schedule_loop(bot: Bot):
    await asyncio.sleep(10)
    while True:
        try:
            ok, msg = await sync_schedule_now(bot)
            print(f"[AutoSync] {ok}: {msg}")
        except Exception as e:
            print(f"[AutoSync] Помилка: {e}")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


async def process_event_text(bot: Bot, text: str, source_chat_id: int | None, fallback_dt: datetime):
    sched_parsed = parse_electronews_schedule(text, TARGET_GROUP, fallback_dt)
    if sched_parsed:
        state, admin_chat_id = await load_persistent_state(bot, source_chat_id)
        if admin_chat_id is not None:
            state["_schedule"] = sched_parsed
            await save_persistent_state(bot, admin_chat_id, state)
            slots_str = ", ".join(f"{_minutes_to_hhmm(s)}–{_minutes_to_hhmm(e)}" for s, e in sched_parsed["slots"])
            return True, f"✅ Графік 5.2 збережено: *{slots_str}*"

    parsed = parse_keenetic_message(text, fallback_dt)
    if not parsed:
        return False, "Не вдалося розпізнати формат повідомлення Keenetic."

    state, admin_chat_id = await load_persistent_state(bot, source_chat_id)
    if admin_chat_id is None:
        return False, "Невідомий головний chat_id. Спочатку напиши /start у групі."

    meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
    meta["admin_chat_id"] = admin_chat_id
    state["_meta"] = meta

    client, status, event_dt = parsed
    client_state = state.get(client, {}) if isinstance(state.get(client), dict) else {}
    outage_count = int(client_state.get("outage_count", 0))
    total_disc_sec = float(client_state.get("total_disconnected_seconds", 0.0))

    duration_line = ""
    if status == "connected":
        last_disc = client_state.get("last_disconnected")
        if last_disc:
            prev_dt = datetime.fromisoformat(last_disc)
            diff = (event_dt - prev_dt).total_seconds()
            if diff >= 0:
                duration_line = f"\n⏱ Не було: *{format_duration(diff)}*"
                if client_state.get("last_status") == "disconnected":
                    outage_count += 1
                    total_disc_sec += diff
        client_state["last_connected"] = event_dt.isoformat()
        status_label = "🟢Підключено"
        is_conn = True
    else:
        last_conn = client_state.get("last_connected")
        if last_conn:
            prev_dt = datetime.fromisoformat(last_conn)
            diff = (event_dt - prev_dt).total_seconds()
            if diff >= 0:
                duration_line = f"\n⏱ Було підключено: *{format_duration(diff)}*"
        client_state["last_disconnected"] = event_dt.isoformat()
        status_label = "🔴Відключено"
        is_conn = False

    client_state["last_status"] = status
    client_state["last_change"] = event_dt.isoformat()
    client_state["outage_count"] = outage_count
    client_state["total_disconnected_seconds"] = total_disc_sec

    state[client] = client_state
    await save_persistent_state(bot, admin_chat_id, state)

    display_name = format_client_name(client)
    sched_lines = get_schedule_summary_lines(state, event_dt, is_conn)
    sched_block = ("\n" + "\n".join(sched_lines)) if sched_lines else ""

    reply = (
        f"{status_label}\n"
        f"📌 *{display_name}*\n"
        f"🕒 Час: `{event_dt.strftime('%d.%m %H:%M:%S')}`"
        f"{duration_line}"
        f"{sched_block}"
    )

    for recipient_id in get_all_recipients(state, admin_chat_id):
        try:
            await bot.send_message(
                chat_id=recipient_id,
                text=reply,
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
        except Exception as e:
            print(f"Не вдалося надіслати сповіщення в чат {recipient_id}: {e}")

    return True, "OK"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return

    state, admin_chat_id = await load_persistent_state(context.bot, msg.chat_id)
    if admin_chat_id is None:
        admin_chat_id = msg.chat_id

    meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
    meta["admin_chat_id"] = admin_chat_id
    subs = meta.get("subscribers") if isinstance(meta.get("subscribers"), list) else []

    if msg.chat_id != admin_chat_id and msg.chat_id not in subs:
        subs.append(msg.chat_id)
    meta["subscribers"] = subs
    state["_meta"] = meta

    await save_persistent_state(context.bot, admin_chat_id, state)

    status_text = build_status_text(state)
    await msg.reply_text(
        f"✅ Сповіщення підключено для цього чату.\n\n{status_text}",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return

    state, admin_chat_id = await load_persistent_state(context.bot, msg.chat_id)
    if admin_chat_id is None:
        return

    meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
    subs = meta.get("subscribers") if isinstance(meta.get("subscribers"), list) else []
    if msg.chat_id in subs:
        subs.remove(msg.chat_id)
        meta["subscribers"] = subs
        state["_meta"] = meta
        await save_persistent_state(context.bot, admin_chat_id, state)

    await msg.reply_text("🔕 Сповіщення для цього чату вимкнено. Щоб увімкнути знову — /start.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return

    state, admin_chat_id = await load_persistent_state(context.bot, msg.chat_id)
    if admin_chat_id is not None:
        meta = state.get("_meta", {}) if isinstance(state.get("_meta"), dict) else {}
        if meta.get("admin_chat_id") != admin_chat_id:
            meta["admin_chat_id"] = admin_chat_id
            state["_meta"] = meta
            await save_persistent_state(context.bot, admin_chat_id, state)

    await msg.reply_text(
        build_status_text(state),
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )


async def sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return

    _, res_text = await sync_schedule_now(context.bot, msg.chat_id)
    await msg.reply_text(res_text, parse_mode="Markdown", reply_markup=get_main_keyboard())


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text:
        return

    text = msg.text.strip()
    if text == BTN_STATUS:
        await status_command(update, context)
        return
    if text == BTN_SYNC:
        await sync_command(update, context)
        return

    source_dt = (
        msg.forward_origin.date
        if getattr(msg, "forward_origin", None) and getattr(msg.forward_origin, "date", None)
        else msg.date
    )
    local_dt = (
        source_dt.astimezone(KYIV_TZ).replace(tzinfo=None)
        if source_dt
        else datetime.now(KYIV_TZ).replace(tzinfo=None)
    )

    ok, res_text = await process_event_text(context.bot, text, msg.chat_id, local_dt)
    if not ok or res_text != "OK":
        await msg.reply_text(res_text, reply_markup=get_main_keyboard())


def _http_response(status_code: int, body: str, content_type: str = "text/plain; charset=utf-8") -> bytes:
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found"}.get(status_code, "OK")
    raw = body.encode("utf-8")
    return (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(raw)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + raw


async def _serve_http(app):
    webhook_path = f"/{BOT_TOKEN}"

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not req_line:
                return
            parts = req_line.decode("latin-1", errors="ignore").strip().split()
            method = parts[0] if len(parts) >= 1 else "GET"
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "/"

            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                if not line or line == b"\r\n":
                    break
                decoded = line.decode("latin-1", errors="ignore")
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = int(headers.get("content-length", "0") or "0")
            body_bytes = b""
            if content_len > 0:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=15)

            if path == webhook_path and method == "POST":
                data = json.loads(body_bytes.decode("utf-8"))
                update = Update.de_json(data, app.bot)
                await app.update_queue.put(update)
                writer.write(_http_response(200, "OK"))
            elif path == "/event" and method == "POST":
                if EVENT_SECRET and headers.get("x-event-secret", "") != EVENT_SECRET:
                    writer.write(_http_response(401, "Unauthorized"))
                else:
                    payload = json.loads(body_bytes.decode("utf-8"))
                    text = (payload.get("text") or "").strip()
                    if not text:
                        writer.write(_http_response(400, "Missing text"))
                    else:
                        ts_raw = payload.get("timestamp")
                        if ts_raw:
                            dt = datetime.fromisoformat(ts_raw).astimezone(KYIV_TZ).replace(tzinfo=None)
                        else:
                            dt = datetime.now(KYIV_TZ).replace(tzinfo=None)
                        ok, msg_res = await process_event_text(app.bot, text, None, dt)
                        code = 200 if ok else 400
                        writer.write(_http_response(code, msg_res))
            elif path == "/battery" and method == "POST":
                if EVENT_SECRET and headers.get("x-event-secret", "") != EVENT_SECRET:
                    writer.write(_http_response(401, "Unauthorized"))
                else:
                    payload = json.loads(body_bytes.decode("utf-8"))
                    ok, msg_res = await update_battery_state(app.bot, payload)
                    code = 200 if ok else 400
                    writer.write(_http_response(code, msg_res))
            else:
                writer.write(_http_response(200, "OK"))

            await writer.drain()
        except Exception as e:
            print(f"HTTP помилка: {e}")
            try:
                writer.write(_http_response(200, "OK"))
                await writer.drain()
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_conn, "0.0.0.0", PORT)
    print(f"Сервер запущено на порту {PORT}")
    async with server:
        await server.serve_forever()


async def run_app():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("stop", stop_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("sync", sync_command))
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))

    webhook_path = f"/{BOT_TOKEN}"
    full_webhook_url = f"{WEBHOOK_URL.rstrip('/')}{webhook_path}"

    await app.initialize()
    await app.start()
    await app.bot.set_webhook(url=full_webhook_url)
    sync_task = asyncio.create_task(background_schedule_loop(app.bot))
    try:
        await _serve_http(app)
    finally:
        sync_task.cancel()
        await app.stop()
        await app.shutdown()


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задано змінну оточення BOT_TOKEN")
    if not WEBHOOK_URL:
        raise RuntimeError("Не задано змінну оточення WEBHOOK_URL")
    asyncio.run(run_app())


if __name__ == "__main__":
    main()
