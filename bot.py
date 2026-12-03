import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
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

STATE_FILE = "state.json"
KYIV_TZ = timezone(timedelta(hours=2))
STATE_HEADER = "⚙️ STATE_DB (не видаляти):"

BTN_STATUS = "📊 Статус"
BTN_RESET = "🔄 Скинути статистику"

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
        [[KeyboardButton(BTN_STATUS), KeyboardButton(BTN_RESET)]],
        resize_keyboard=True,
    )


def get_reset_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Так, скинути", callback_data="confirm_reset"),
                InlineKeyboardButton("❌ Скасувати", callback_data="cancel_reset"),
            ]
        ]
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
    clients = {k: v for k, v in state.items() if k != "_meta" and isinstance(v, dict)}
    if not clients:
        return "Поки що немає збережених даних про клієнтів."

    now_local = datetime.now(KYIV_TZ).replace(tzinfo=None)
    blocks = ["📊 *Поточний стан:*"]

    for client, info in clients.items():
        current_status = info.get("last_status", "unknown")
        last_change = info.get("last_change")
        outage_count = int(info.get("outage_count", 0))
        total_disc_sec = float(info.get("total_disconnected_seconds", 0.0))

        if current_status == "connected":
            badge = "🟢 Підключено"
        elif current_status == "disconnected":
            badge = "🔴 Відключено"
        else:
            badge = f"⚪ Невідомо (`{current_status}`)"

        display_name = format_client_name(client)
        lines = [
            f"\n{badge}",
            f"📌 *{display_name}*",
            f"🕒 Остання зміна: `{format_dt(last_change)}`",
            f"🔢 Відключень зафіксовано: *{outage_count}*",
            f"⏳ Накопичено без зв'язку: *{format_duration(total_disc_sec)}*",
        ]

        if current_status == "disconnected" and info.get("last_disconnected"):
            disc_dt = datetime.fromisoformat(info["last_disconnected"])
            active_outage = (now_local - disc_dt).total_seconds()
            if active_outage >= 0:
                lines.append(f"⏱ Триває зараз: *{format_duration(active_outage)}*")

        blocks.append("\n".join(lines))

    return "\n".join(blocks)


async def process_event_text(bot: Bot, text: str, source_chat_id: int | None, fallback_dt: datetime):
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
        status_label = "🟢 Підключено"
    else:
        last_conn = client_state.get("last_connected")
        if last_conn:
            prev_dt = datetime.fromisoformat(last_conn)
            diff = (event_dt - prev_dt).total_seconds()
            if diff >= 0:
                duration_line = f"\n⏱ Було підключено: *{format_duration(diff)}*"
        client_state["last_disconnected"] = event_dt.isoformat()
        status_label = "🔴 Відключено"

    client_state["last_status"] = status
    client_state["last_change"] = event_dt.isoformat()
    client_state["outage_count"] = outage_count
    client_state["total_disconnected_seconds"] = total_disc_sec

    state[client] = client_state
    await save_persistent_state(bot, admin_chat_id, state)

    display_name = format_client_name(client)
    reply = (
        f"{status_label}\n"
        f"📌 *{display_name}*\n"
        f"🕒 Час: `{event_dt.strftime('%d.%m %H:%M:%S')}`"
        f"{duration_line}"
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


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return

    await msg.reply_text(
        "⚠️ Скинути лічильник відключень і накопичений час без світла?\n"
        "*(Поточний статус підключення збережеться)*",
        parse_mode="Markdown",
        reply_markup=get_reset_confirm_keyboard(),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return

    await query.answer()

    if query.data == "cancel_reset":
        await query.edit_message_text("❎ Скидання статистики скасовано.")
        return

    if query.data == "confirm_reset":
        chat_id = query.message.chat_id
        state, admin_chat_id = await load_persistent_state(context.bot, chat_id)
        if admin_chat_id is None:
            admin_chat_id = chat_id

        for key, info in state.items():
            if key != "_meta" and isinstance(info, dict):
                info["outage_count"] = 0
                info["total_disconnected_seconds"] = 0.0

        await save_persistent_state(context.bot, admin_chat_id, state)
        await query.edit_message_text("🔄 Статистику відключень обнулено.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text:
        return

    text = msg.text.strip()
    if text == BTN_STATUS:
        await status_command(update, context)
        return
    if text == BTN_RESET:
        await reset_command(update, context)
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

    ok, err_text = await process_event_text(context.bot, text, msg.chat_id, local_dt)
    if not ok:
        await msg.reply_text(err_text, reply_markup=get_main_keyboard())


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
    app.add_handler(CommandHandler("reset", reset_command))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))

    webhook_path = f"/{BOT_TOKEN}"
    full_webhook_url = f"{WEBHOOK_URL.rstrip('/')}{webhook_path}"

    await app.initialize()
    await app.start()
    await app.bot.set_webhook(url=full_webhook_url)
    try:
        await _serve_http(app)
    finally:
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
