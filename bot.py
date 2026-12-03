from datetime import datetime
import os
import threading
import time
from flask import Flask, jsonify, request
import requests

BOT_TOKEN = os.getenv(
    "BOT_TOKEN", "8989870675:AAFZdOPxi-OjzEIX0Wl8HPs2jeg3x50MKRU"
)
# Дозволені чати та групи: особистий чат і створена група
DEFAULT_CHAT_IDS = [
    "670132933",
    "-1005838852240",
]

env_chat_ids = os.getenv("ALLOWED_CHAT_IDS", "").strip()
if env_chat_ids:
  ALLOWED_CHAT_IDS = [
      cid.strip() for cid in env_chat_ids.split(",") if cid.strip()
  ]
else:
  ALLOWED_CHAT_IDS = list(DEFAULT_CHAT_IDS)

REDODO_KEY = os.getenv("REDODO_KEY", "S2e5R6g")
PORT = int(os.getenv("PORT", "10000"))

TG_API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

app = Flask(__name__)
state_lock = threading.Lock()

latest_meta = {
    "ip": None,
    "ssid": None,
    "received_at": None,
    "received_ts": None,
}
batteries_cache: dict[str, dict] = {}
last_offset = 0
polling_started = False
polling_lock = threading.Lock()

BATTERY_LABELS = {
    "BAT#1": "Батарея №1",
    "BAT#2": "Батарея №2",
    "BAT#3": "Батарея №3",
    "c8:47:80:3c:d5:b4": "Батарея №1",
    "c8:47:80:1c:9c:77": "Батарея №2",
    "c8:47:80:3f:4e:42": "Батарея №3",
}


def human_bat_name(bat: dict) -> str:
  raw_name = str(bat.get("name", "")).strip()
  mac = str(bat.get("mac", "")).strip().lower()
  if raw_name in BATTERY_LABELS:
    return BATTERY_LABELS[raw_name]
  if mac in BATTERY_LABELS:
    return BATTERY_LABELS[mac]
  if raw_name.upper().startswith("BAT#"):
    suffix = raw_name.split("#", 1)[1].strip()
    return f"Батарея №{suffix}" if suffix else "Батарея"
  return raw_name or "Батарея"


def prettify_alert_text(alert: str) -> str:
  text = alert.strip()
  for k, v in BATTERY_LABELS.items():
    text = text.replace(k, v)
  return text


def escape_html(text: str) -> str:
  return (
      str(text)
      .replace("&", "&amp;")
      .replace("<", "&lt;")
      .replace(">", "&gt;")
  )


def send_tg_message(chat_id: str, text: str, parse_mode: str | None = "HTML"):
  keyboard = {
      "keyboard": [
          [{"text": "Повний статус"}, {"text": "Система 24V"}],
          [{"text": "Система 12V"}, {"text": "IP Веб-панелі"}],
      ],
      "resize_keyboard": True,
      "one_time_keyboard": False,
  }
  payload = {
      "chat_id": chat_id,
      "text": text,
      "reply_markup": keyboard,
  }
  if parse_mode:
    payload["parse_mode"] = parse_mode

  try:
    resp = requests.post(f"{TG_API_URL}/sendMessage", json=payload, timeout=10)
    if resp.status_code != 200 and parse_mode:
      fallback_payload = dict(payload)
      fallback_payload.pop("parse_mode", None)
      requests.post(
          f"{TG_API_URL}/sendMessage", json=fallback_payload, timeout=10
      )
  except Exception as exc:
    print(f"[TG] Помилка відправки у {chat_id}: {exc}")


def broadcast_tg_message(text: str, parse_mode: str | None = "HTML"):
  for cid in ALLOWED_CHAT_IDS:
    send_tg_message(cid, text, parse_mode=parse_mode)


def format_age(ts: float | None) -> str:
  if not ts:
    return "невідомо"
  diff = max(0, int(time.time() - ts))
  if diff < 60:
    return f"{diff} с тому"
  mins = diff // 60
  secs = diff % 60
  return f"{mins} хв {secs} с тому"


def format_battery(bat: dict) -> str:
  title = escape_html(human_bat_name(bat))
  updated_str = escape_html(format_age(bat.get("_updated_ts")))

  if not bat.get("has_data"):
    return (
        f"🔋 <b>{title}</b>\n"
        f"• <b>Заряд:</b> <b>—</b>\n"
        f"• Напруга: —\n"
        f"• Струм: —\n"
        f"• Залишок: —\n"
        f"• Оновлено: <i>{updated_str}</i>"
    )

  soc = int(bat.get("soc", 0))
  voltage = float(bat.get("voltage", 0.0))
  current = float(bat.get("current", 0.0))
  rem_ah = float(bat.get("rem_ah", 0.0))
  full_ah = float(bat.get("full_ah", 105.0))

  return (
      f"🔋 <b>{title}</b>\n"
      f"• <b>Заряд: {soc}%</b>\n"
      f"• Напруга: {voltage:.2f} В\n"
      f"• Струм: {current:.2f} А\n"
      f"• Залишок: {rem_ah:.1f} / {full_ah:.0f} Аг\n"
      f"• Оновлено: <i>{updated_str}</i>"
  )


def get_ordered_batteries() -> list[dict]:
  order = {
      "Батарея №1": 0,
      "Батарея №2": 1,
      "Батарея №3": 2,
  }
  items = list(batteries_cache.values())
  items.sort(key=lambda b: order.get(human_bat_name(b), 99))
  return items


def build_reply(command_text: str) -> str:
  text = (command_text or "").strip().lower()

  with state_lock:
    ip = latest_meta.get("ip")
    received_at = latest_meta.get("received_at")
    received_ts = latest_meta.get("received_ts")
    bats = [dict(b) for b in get_ordered_batteries()]

  if not bats and not ip:
    if "ip" in text:
      return "Дані з ESP32 ще не надходили (IP невідомий)."
    return "Дані з ESP32 Redodo ще не надходили."

  if "ip" in text:
    ip_safe = escape_html(ip or "невідомо")
    return f"🌐 <b>Веб-панель ESP32:</b> <code>http://{ip_safe}</code>"

  if "24v" in text:
    age_safe = escape_html(format_age(received_ts))
    out = f"⚡ <b>Система 24V (Паралель)</b> · <i>{age_safe}</i>\n\n"
    if len(bats) > 0:
      out += format_battery(bats[0]) + "\n\n"
    if len(bats) > 1:
      out += format_battery(bats[1]) + "\n"
    return out.strip()

  if "12v" in text:
    age_safe = escape_html(format_age(received_ts))
    out = f"🔌 <b>Система 12V</b> · <i>{age_safe}</i>\n\n"
    if len(bats) > 2:
      out += format_battery(bats[2]) + "\n"
    return out.strip()

  upd_safe = escape_html(received_at or "—")
  age_safe = escape_html(format_age(received_ts))
  ip_safe = escape_html(ip or "невідомо")
  out = (
      f"📊 <b>Загальний стан Redodo</b>\n"
      f"<i>Оновлено: {upd_safe} ({age_safe})</i>\n"
      f"IP: <code>{ip_safe}</code>\n\n"
  )
  for bat in bats:
    out += format_battery(bat) + "\n\n"
  return out.strip()


@app.get("/")
def health():
  with state_lock:
    has_state = bool(batteries_cache or latest_meta.get("ip"))
    return jsonify({
        "ok": True,
        "has_state": has_state,
        "ip": latest_meta.get("ip"),
        "received_at": latest_meta.get("received_at"),
        "batteries_count": len(batteries_cache),
        "allowed_chats_count": len(ALLOWED_CHAT_IDS),
    })


@app.post("/redodo/update")
def redodo_update():
  data = request.get_json(silent=True) or {}
  incoming_key = data.get("key")
  if incoming_key != REDODO_KEY:
    print(f"[AUTH] 401 unauthorized, отримано key={incoming_key!r}")
    return jsonify({"ok": False, "error": "unauthorized"}), 401

  now_ts = time.time()
  now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  alert_to_send = ""

  with state_lock:
    if data.get("ip"):
      latest_meta["ip"] = data.get("ip")
    if data.get("ssid"):
      latest_meta["ssid"] = data.get("ssid")
    latest_meta["received_at"] = now_str
    latest_meta["received_ts"] = now_ts

    for bat in data.get("batteries", []):
      key_id = bat.get("mac") or bat.get("name")
      if not key_id:
        continue

      prev = batteries_cache.get(key_id, {})
      merged = dict(prev)
      merged.update(bat)

      if bool(bat.get("has_data")):
        merged["has_data"] = True
        merged["_updated_ts"] = now_ts
      elif prev.get("has_data"):
        merged["has_data"] = True
        merged["_stale_error"] = True
      else:
        merged["has_data"] = False

      batteries_cache[key_id] = merged

    alert = prettify_alert_text(data.get("alert") or "")
    if alert:
      alert_to_send = f"⚠️ <b>{escape_html(alert)}</b>"

  if alert_to_send:
    threading.Thread(
        target=broadcast_tg_message,
        args=(alert_to_send, "HTML"),
        daemon=True,
    ).start()

  return jsonify({"ok": True})


def telegram_polling_loop():
  global last_offset
  print("[TG POLL] Потік опитування Telegram запущено")
  while True:
    try:
      resp = requests.get(
          f"{TG_API_URL}/getUpdates",
          params={"offset": last_offset + 1, "timeout": 20},
          timeout=25,
      )
      if resp.status_code == 200:
        data = resp.json()
        for upd in data.get("result", []):
          last_offset = upd["update_id"]
          msg = upd.get("message") or {}
          chat_id = str((msg.get("chat") or {}).get("id", ""))
          text = msg.get("text", "")
          if chat_id in ALLOWED_CHAT_IDS and text:
            reply = build_reply(text)
            send_tg_message(chat_id, reply, "HTML")
      else:
        print(f"[TG POLL] HTTP {resp.status_code}: {resp.text}")
    except Exception as exc:
      print(f"[TG POLL] {exc}")
    time.sleep(2)


def ensure_polling_started():
  global polling_started
  with polling_lock:
    if not polling_started:
      threading.Thread(target=telegram_polling_loop, daemon=True).start()
      polling_started = True


ensure_polling_started()

if __name__ == "__main__":
  app.run(host="0.0.0.0", port=PORT, use_reloader=False)
