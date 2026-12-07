import os
import re
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    ContextTypes,
    filters,
)

# টোকেন এনভায়রনমেন্ট ভেরিয়েবল থেকে নেওয়া হবে
TOKEN = os.environ.get("BOT_TOKEN", "")

# লিঙ্ক দেওয়া শেষ হওয়ার কত সেকেন্ড পরে সতর্কবার্তা যাবে
WAIT_SECONDS = 5

# দেখা লিঙ্কগুলো এই ফাইলে জমা থাকবে
DATA_FILE = "seen_links.json"

URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)

FACEBOOK_HOSTS = (
    "facebook.com",
    "fb.com",
    "fb.watch",
    "fb.me",
)


def load_seen():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_seen(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


seen_links = load_seen()


def is_facebook(host):
    host = host.lower()
    return any(host == h or host.endswith("." + h) for h in FACEBOOK_HOSTS)


def normalize(url):
    """ফেসবুক লিঙ্ক থেকে বাড়তি অংশ ছেঁটে একটা সাধারণ রূপ বানায়।"""
    url = url.strip().rstrip(".,;:!?)\"'")
    try:
        parsed = urlparse(url)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if not is_facebook(host):
        return None

    for prefix in ("www.", "m.", "web.", "mbasic.", "l."):
        if host.startswith(prefix):
            host = host[len(prefix):]

    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)

    # যেসব লিঙ্কে আসল পরিচয় প্যারামিটারে থাকে, শুধু সেগুলো রাখা
    keep = []
    for key in ("v", "story_fbid", "id", "fbid", "set", "p"):
        if key in query:
            keep.append(f"{key}={query[key][0]}")

    result = f"{host}{path}"
    if keep:
        result += "?" + "&".join(keep)
    return result.lower()


def bangla_number(n):
    digits = "০১২৩৪৫৬৭৮৯"
    return "".join(digits[int(d)] for d in str(n))


async def send_warning(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    chat_id = data["chat_id"]
    user_id = data["user_id"]
    username = data["username"]
    first_name = data["first_name"]
    count = data["count"]

    # ইউজারনেম থাকলে @ দিয়ে ট্যাগ, না থাকলে নামে ক্লিকযোগ্য ট্যাগ
    if username:
        mention = f"@{username}"
    else:
        mention = f'<a href="tg://user?id={user_id}">{first_name}</a>'

    text = (
        f"{mention}, আপনি {bangla_number(count)}টি লিঙ্ক দুইবার দিয়েছেন। "
        f"অনুগ্রহ করে একই লিঙ্ক আবার দেবেন না।"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    context.bot_data.pop(f"pending_{chat_id}_{user_id}", None)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or user.is_bot:
        return

    text = message.text or message.caption or ""
    urls = URL_PATTERN.findall(text)

    # লুকানো লিঙ্কও ধরা (টেক্সট লিঙ্ক)
    entities = list(message.entities or []) + list(message.caption_entities or [])
    for ent in entities:
        if ent.type == "text_link" and ent.url:
            urls.append(ent.url)

    if not urls:
        return

    chat_key = str(chat.id)
    if chat_key not in seen_links:
        seen_links[chat_key] = {}

    duplicates = 0
    changed = False
    counted_in_this_message = set()

    for url in urls:
        key = normalize(url)
        if not key:
            continue
        # একই মেসেজে একই লিঙ্ক দুইবার থাকলে একবারই গোনা
        if key in counted_in_this_message:
            continue
        counted_in_this_message.add(key)

        if key in seen_links[chat_key]:
            duplicates += 1
        else:
            seen_links[chat_key][key] = {
                "user_id": user.id,
                "message_id": message.message_id,
            }
            changed = True

    if changed:
        save_seen(seen_links)

    if duplicates == 0:
        return

    pending_key = f"pending_{chat.id}_{user.id}"
    pending = context.bot_data.get(pending_key)

    # আগের অপেক্ষমাণ গণনা থাকলে যোগ করে সময় নতুন করে ধরা
    if pending:
        duplicates += pending["count"]
        for job in context.job_queue.get_jobs_by_name(pending_key):
            job.schedule_removal()

    first_name = user.first_name or "বন্ধু"
    first_name = first_name.replace("<", "").replace(">", "").replace("&", "")

    context.bot_data[pending_key] = {"count": duplicates}
    context.job_queue.run_once(
        send_warning,
        when=WAIT_SECONDS,
        name=pending_key,
        data={
            "chat_id": chat.id,
            "user_id": user.id,
            "username": user.username,
            "first_name": first_name,
            "count": duplicates,
        },
    )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    start_health_server()
    if not TOKEN:
        raise SystemExit("BOT_TOKEN সেট করা নেই।")

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            handle_message,
        )
    )
    print("বট চালু হয়েছে...")
    app.run_polling()


if __name__ == "__main__":
    main()import os
import re
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    ContextTypes,
    filters,
)

# টোকেন এনভায়রনমেন্ট ভেরিয়েবল থেকে নেওয়া হবে
TOKEN = os.environ.get("BOT_TOKEN", "")

# লিঙ্ক দেওয়া শেষ হওয়ার কত সেকেন্ড পরে সতর্কবার্তা যাবে
WAIT_SECONDS = 5

# দেখা লিঙ্কগুলো এই ফাইলে জমা থাকবে
DATA_FILE = "seen_links.json"

URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)

FACEBOOK_HOSTS = (
    "facebook.com",
    "fb.com",
    "fb.watch",
    "fb.me",
)


def load_seen():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_seen(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


seen_links = load_seen()


def is_facebook(host):
    host = host.lower()
    return any(host == h or host.endswith("." + h) for h in FACEBOOK_HOSTS)


def normalize(url):
    """ফেসবুক লিঙ্ক থেকে বাড়তি অংশ ছেঁটে একটা সাধারণ রূপ বানায়।"""
    url = url.strip().rstrip(".,;:!?)\"'")
    try:
        parsed = urlparse(url)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if not is_facebook(host):
        return None

    for prefix in ("www.", "m.", "web.", "mbasic.", "l."):
        if host.startswith(prefix):
            host = host[len(prefix):]

    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)

    # যেসব লিঙ্কে আসল পরিচয় প্যারামিটারে থাকে, শুধু সেগুলো রাখা
    keep = []
    for key in ("v", "story_fbid", "id", "fbid", "set", "p"):
        if key in query:
            keep.append(f"{key}={query[key][0]}")

    result = f"{host}{path}"
    if keep:
        result += "?" + "&".join(keep)
    return result.lower()


def bangla_number(n):
    digits = "০১২৩৪৫৬৭৮৯"
    return "".join(digits[int(d)] for d in str(n))


async def send_warning(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    chat_id = data["chat_id"]
    user_id = data["user_id"]
    username = data["username"]
    first_name = data["first_name"]
    count = data["count"]

    # ইউজারনেম থাকলে @ দিয়ে ট্যাগ, না থাকলে নামে ক্লিকযোগ্য ট্যাগ
    if username:
        mention = f"@{username}"
    else:
        mention = f'<a href="tg://user?id={user_id}">{first_name}</a>'

    text = (
        f"{mention}, আপনি {bangla_number(count)}টি লিঙ্ক দুইবার দিয়েছেন। "
        f"অনুগ্রহ করে একই লিঙ্ক আবার দেবেন না।"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    context.bot_data.pop(f"pending_{chat_id}_{user_id}", None)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or user.is_bot:
        return

    text = message.text or message.caption or ""
    urls = URL_PATTERN.findall(text)

    # লুকানো লিঙ্কও ধরা (টেক্সট লিঙ্ক)
    entities = list(message.entities or []) + list(message.caption_entities or [])
    for ent in entities:
        if ent.type == "text_link" and ent.url:
            urls.append(ent.url)

    if not urls:
        return

    chat_key = str(chat.id)
    if chat_key not in seen_links:
        seen_links[chat_key] = {}

    duplicates = 0
    changed = False
    counted_in_this_message = set()

    for url in urls:
        key = normalize(url)
        if not key:
            continue
        # একই মেসেজে একই লিঙ্ক দুইবার থাকলে একবারই গোনা
        if key in counted_in_this_message:
            continue
        counted_in_this_message.add(key)

        if key in seen_links[chat_key]:
            duplicates += 1
        else:
            seen_links[chat_key][key] = {
                "user_id": user.id,
                "message_id": message.message_id,
            }
            changed = True

    if changed:
        save_seen(seen_links)

    if duplicates == 0:
        return

    pending_key = f"pending_{chat.id}_{user.id}"
    pending = context.bot_data.get(pending_key)

    # আগের অপেক্ষমাণ গণনা থাকলে যোগ করে সময় নতুন করে ধরা
    if pending:
        duplicates += pending["count"]
        for job in context.job_queue.get_jobs_by_name(pending_key):
            job.schedule_removal()

    first_name = user.first_name or "বন্ধু"
    first_name = first_name.replace("<", "").replace(">", "").replace("&", "")

    context.bot_data[pending_key] = {"count": duplicates}
    context.job_queue.run_once(
        send_warning,
        when=WAIT_SECONDS,
        name=pending_key,
        data={
            "chat_id": chat.id,
            "user_id": user.id,
            "username": user.username,
            "first_name": first_name,
            "count": duplicates,
        },
    )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    start_health_server()
    if not TOKEN:
        raise SystemExit("BOT_TOKEN সেট করা নেই।")

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            handle_message,
        )
    )
    print("বট চালু হয়েছে...")
    app.run_polling()


if __name__ == "__main__":
    main()
