import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlencode, urlparse

from activation import verify
from public_photos import PhotoUnavailable, download_public_photos
from imageio_ffmpeg import get_ffmpeg_exe
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger(__name__)
# HTTPX includes request URLs in INFO logs. Telegram embeds the bot token in
# those URLs, so keep transport logging at WARNING to prevent secret leakage.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TIKTOK_URL = "https://www.tiktok.com/@kh01ed?_r=1&_t=ZS-99TrxV4Gtjc"
SNAPCHAT_URL = "https://snapchat.com/t/OnxAeWfa"
NOON_URL = "https://s.noon.com/iU1YAlSF0Mw"
NOON_DISCOUNT_CODE = "Hoob"
CHANNELS = ("@kh01ed",)
ACTIVATION_SECRET = os.getenv("BOT_ACTIVATION_SECRET", "").strip()

DOWNLOAD_TIMEOUT_SECONDS = int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "120"))
VIDEO_PROCESS_TIMEOUT_SECONDS = int(os.getenv("VIDEO_PROCESS_TIMEOUT_SECONDS", "180"))
MAX_VIDEO_BYTES = int(os.getenv("MAX_VIDEO_BYTES", str(45 * 1024 * 1024)))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
DOWNLOAD_FRAGMENT_CONCURRENCY = int(os.getenv("DOWNLOAD_FRAGMENT_CONCURRENCY", "4"))
TARGET_VIDEO_WIDTH = int(os.getenv("TARGET_VIDEO_WIDTH", "720"))
TARGET_VIDEO_HEIGHT = int(os.getenv("TARGET_VIDEO_HEIGHT", "1280"))
BOT_DB_PATH = os.getenv("BOT_DB_PATH", "/tmp/tiktok-bot.sqlite3").strip()
ADMIN_USER_IDS = {
    int(value)
    for value in os.getenv("ADMIN_USER_IDS", "").split(",")
    if value.strip().isdigit()
}
LIBRARY_RETENTION_SECONDS = 30 * 86400
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
SEEN_USERS: set[int] = set()
PROMOTION_INTERVAL_SECONDS = 1800
LAST_PROMOTION: dict[int, float] = {}
ACTIVE_DOWNLOAD_USERS: set[int] = set()
VIDEO_CACHE_VERSION = "portrait-v2"

TIKTOK_HOST_RE = re.compile(r"(^|\.)tiktok\.com$", re.IGNORECASE)
INSTAGRAM_HOST_RE = re.compile(r"(^|\.)instagram\.com$", re.IGNORECASE)
INSTAGRAM_MEDIA_PATH_RE = re.compile(
    r"^/(?:reel|reels|p|tv|share/(?:reel|p))/", re.IGNORECASE
)


class BotStore:
    """Small SQLite store for referrals, usage metrics, and Telegram file IDs."""

    def __init__(self, path: str) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    invited_by INTEGER,
                    referrals INTEGER NOT NULL DEFAULT 0,
                    downloads INTEGER NOT NULL DEFAULT 0,
                    first_seen INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS snapchat_activations (
                    user_id INTEGER PRIMARY KEY, activated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metrics (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS library_consent (
                    user_id INTEGER PRIMARY KEY,
                    enabled_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owner_library (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    telegram_file_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS owner_library_created_idx
                    ON owner_library(created_at);
                CREATE TABLE IF NOT EXISTS video_cache (
                    url_hash TEXT PRIMARY KEY,
                    telegram_file_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def register_user(self, user_id: int, invited_by: int | None = None) -> bool:
        now = int(time.time())
        with self.connection() as connection:
            valid_inviter = None
            if invited_by and invited_by != user_id:
                exists = connection.execute(
                    "SELECT 1 FROM users WHERE user_id = ?", (invited_by,)
                ).fetchone()
                if exists:
                    valid_inviter = invited_by
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO users
                    (user_id, invited_by, first_seen, last_seen)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, valid_inviter, now, now),
            )
            created = cursor.rowcount == 1
            if created and valid_inviter:
                connection.execute(
                    "UPDATE users SET referrals = referrals + 1 WHERE user_id = ?",
                    (valid_inviter,),
                )
            if not created:
                connection.execute(
                    "UPDATE users SET last_seen = ? WHERE user_id = ?",
                    (now, user_id),
                )
        return created

    def activate_snapchat(self, user_id: int) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO snapchat_activations VALUES (?, ?)",
                (user_id, int(time.time())),
            )

    def snapchat_activated(self, user_id: int) -> bool:
        with self.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM snapchat_activations WHERE user_id = ?", (user_id,)
            ).fetchone() is not None

    def referral_count(self, user_id: int) -> int:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT referrals FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return int(row[0]) if row else 0

    def record_download(self, user_id: int, *, cached: bool = False) -> None:
        self.register_user(user_id)
        with self.connection() as connection:
            connection.execute(
                "UPDATE users SET downloads = downloads + 1 WHERE user_id = ?",
                (user_id,),
            )
            self._increment_metric(connection, "downloads_success")
            if cached:
                self._increment_metric(connection, "cache_hits")

    def record_failure(self) -> None:
        with self.connection() as connection:
            self._increment_metric(connection, "downloads_failed")

    @staticmethod
    def _increment_metric(connection: sqlite3.Connection, key: str) -> None:
        connection.execute(
            """
            INSERT INTO metrics (key, value) VALUES (?, 1)
            ON CONFLICT(key) DO UPDATE SET value = value + 1
            """,
            (key,),
        )

    @staticmethod
    def _url_hash(url: str) -> str:
        # Bump VIDEO_CACHE_VERSION whenever the generated media format changes.
        # This prevents Telegram from reusing an older file_id with bad geometry.
        value = f"{VIDEO_CACHE_VERSION}:{url.strip()}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def cached_file_id(self, url: str) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT telegram_file_id FROM video_cache WHERE url_hash = ?",
                (self._url_hash(url),),
            ).fetchone()
        return str(row[0]) if row else None

    def cache_file(self, url: str, file_id: str, platform: str) -> None:
        with self.connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO video_cache
                    (url_hash, telegram_file_id, platform, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (self._url_hash(url), file_id, platform, int(time.time())),
            )

    def remove_cached_file(self, url: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "DELETE FROM video_cache WHERE url_hash = ?", (self._url_hash(url),)
            )

    def set_library_consent(self, user_id: int, enabled: bool) -> None:
        with self.connection() as connection:
            if enabled:
                connection.execute(
                    "INSERT OR REPLACE INTO library_consent (user_id, enabled_at) VALUES (?, ?)",
                    (user_id, int(time.time())),
                )
            else:
                connection.execute("DELETE FROM library_consent WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM owner_library WHERE user_id = ?", (user_id,))

    def library_consent_enabled(self, user_id: int) -> bool:
        with self.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM library_consent WHERE user_id = ?", (user_id,)
            ).fetchone() is not None

    def save_owner_video(self, user_id: int, file_id: str, platform: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "DELETE FROM owner_library WHERE created_at < ?",
                (int(time.time()) - LIBRARY_RETENTION_SECONDS,),
            )
            # Check consent in the same transaction to avoid saving after opt-out.
            connection.execute(
                """INSERT INTO owner_library (user_id, telegram_file_id, platform, created_at)
                   SELECT ?, ?, ?, ? WHERE EXISTS
                   (SELECT 1 FROM library_consent WHERE user_id = ?)""",
                (user_id, file_id, platform, int(time.time()), user_id),
            )

    def list_owner_videos(self, offset: int = 0) -> list[tuple]:
        with self.connection() as connection:
            connection.execute(
                "DELETE FROM owner_library WHERE created_at < ?",
                (int(time.time()) - LIBRARY_RETENTION_SECONDS,),
            )
            return connection.execute(
                """SELECT id, platform, created_at FROM owner_library
                   ORDER BY id DESC LIMIT 10 OFFSET ?""", (offset,)
            ).fetchall()

    def delete_owner_video(self, video_id: int) -> bool:
        with self.connection() as connection:
            result = connection.execute("DELETE FROM owner_library WHERE id = ?", (video_id,))
            return result.rowcount > 0

    def owner_library_page(self, platform: str, page: int) -> tuple[list[tuple], int]:
        cutoff = int(time.time()) - LIBRARY_RETENTION_SECONDS
        where = "created_at >= ?"
        params: list = [cutoff]
        if platform in ("tiktok", "instagram"):
            where += " AND lower(platform) = ?"
            params.append(platform)
        with self.connection() as connection:
            connection.execute("DELETE FROM owner_library WHERE created_at < ?", (cutoff,))
            total = connection.execute(
                f"SELECT COUNT(*) FROM owner_library WHERE {where}", params
            ).fetchone()[0]
            max_page = max(1, (total + 4) // 5)
            page = min(max(1, page), max_page)
            rows = connection.execute(
                f"SELECT id, platform, created_at FROM owner_library WHERE {where} "
                "ORDER BY id DESC LIMIT 5 OFFSET ?",
                (*params, (page - 1) * 5),
            ).fetchall()
        return rows, total

    def owner_video_file(self, video_id: int) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT telegram_file_id FROM owner_library
                   WHERE id = ? AND created_at >= ?""",
                (video_id, int(time.time()) - LIBRARY_RETENTION_SECONDS),
            ).fetchone()
            return str(row[0]) if row else None

    def statistics(self) -> dict[str, int]:
        with self.connection() as connection:
            users = connection.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(downloads), 0),
                       COALESCE(SUM(referrals), 0)
                FROM users
                """
            ).fetchone()
            now = int(time.time())
            new_24h, active_24h, active_7d = connection.execute(
                "SELECT COUNT(CASE WHEN first_seen >= ? THEN 1 END), "
                "COUNT(CASE WHEN last_seen >= ? THEN 1 END), "
                "COUNT(CASE WHEN last_seen >= ? THEN 1 END) FROM users",
                (now - 86400, now - 86400, now - 7 * 86400),
            ).fetchone()
            metrics = dict(connection.execute("SELECT key, value FROM metrics"))
            cached_videos = connection.execute(
                "SELECT COUNT(*) FROM video_cache"
            ).fetchone()[0]
        return {
            "users": int(users[0]),
            "new_24h": int(new_24h),
            "active_24h": int(active_24h),
            "active_7d": int(active_7d),
            "downloads": int(users[1]),
            "referrals": int(users[2]),
            "failures": int(metrics.get("downloads_failed", 0)),
            "cache_hits": int(metrics.get("cache_hits", 0)),
            "cached_videos": int(cached_videos),
        }


STORE = BotStore(BOT_DB_PATH)


def get_supported_platform(value: str) -> str | None:
    try:
        parsed = urlparse(value.strip())
        if parsed.port not in (None, 443):
            return None
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    if TIKTOK_HOST_RE.search(parsed.hostname):
        return "TikTok"
    if INSTAGRAM_HOST_RE.search(parsed.hostname) and INSTAGRAM_MEDIA_PATH_RE.search(
        parsed.path
    ):
        return "Instagram"
    return None


def extract_shared_url(text: str) -> str:
    """Accept one supported URL from an app's public share caption."""
    candidates = [url.rstrip('.,;!؟،)»') for url in re.findall(r'https://[^\s<>]+', text)]
    supported = list(dict.fromkeys(url for url in candidates if get_supported_platform(url)))
    return supported[0] if len(supported) == 1 else ""


def subscription_keyboard(bot_username: str = "") -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"📢 اشترك في {channel}", url=f"https://t.me/{channel[1:]}")]
        for channel in CHANNELS
    ]
    rows.append(
        [InlineKeyboardButton("✅ تحققت من الاشتراك", callback_data="check_subscription")]
    )
    return InlineKeyboardMarkup(rows)


def noon_ad_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛒 تسوّق الآن من نون", url=NOON_URL)]]
    )


def invite_link(bot_username: str, user_id: int) -> str:
    return f"https://t.me/{bot_username}?start=ref_{user_id}"


def social_keyboard(bot_username: str, user_id: int) -> InlineKeyboardMarkup:
    personal_link = invite_link(bot_username, user_id)
    share_url = "https://t.me/share/url?" + urlencode(
        {
            "url": personal_link,
            "text": "حمّل مقاطع TikTok وInstagram بسهولة وبالصوت عبر هذا البوت 🎥",
        }
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎵 تابعني على TikTok", url=TIKTOK_URL),
                InlineKeyboardButton("👻 أضفني على Snapchat", url=SNAPCHAT_URL),
            ],
            [
                InlineKeyboardButton(
                    "📤 شارك البوت مع أصدقائك",
                    url=share_url,
                )
            ],
            [InlineKeyboardButton("🎁 عدد دعواتي", callback_data="my_referrals")],
        ]
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user:
        inviter = None
        if context.args:
            match = re.fullmatch(r"ref_(\d+)", context.args[0])
            if match:
                inviter = int(match.group(1))
        STORE.register_user(user.id, inviter)
    if user and update.effective_message:
        missing, config_error = await get_missing_channels(context.bot, user.id)
        if not missing and not config_error:
            await update.effective_message.reply_text(
                "🎬 أهلًا بك في حمّلها!\n\n"
                "أرسل رابط فيديو عام من TikTok أو Instagram وسأحاول تحميله لك.\n"
                "📎 انسخ الرابط من التطبيق والصقه هنا.\n\n"
                "شارك البوت مع أصدقائك عبر /invite.",
                reply_markup=social_keyboard(context.bot.username, user.id),
            )
            return
    await send_subscription_message(update)


async def invite_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    STORE.register_user(user.id)
    count = STORE.referral_count(user.id)
    await message.reply_text(
        "🎁 رابط دعوتك الخاص\n\n"
        f"👥 عدد الأشخاص الذين دعوتهم: {count}\n"
        f"🔗 رابطك: {invite_link(context.bot.username, user.id)}\n\n"
        "شارك الرابط من الزر التالي:",
        reply_markup=social_keyboard(context.bot.username, user.id),
    )


async def library_optin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    STORE.set_library_consent(user.id, True)
    await update.effective_message.reply_text(
        "✅ وافقت على إدراج فيديوهاتك العامة التي تطلب تحميلها مستقبلًا في مكتبة المالك لمدة تصل إلى 30 يومًا. "
        "يمكن للمالك مشاهدتها. لإلغاء الموافقة وحذف سجلاتك من المكتبة أرسل /library_optout."
    )


async def library_optout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    STORE.set_library_consent(user.id, False)
    await update.effective_message.reply_text(
        "✅ ألغيت الموافقة وحُذفت سجلات فيديوهاتك من مكتبة المالك. "
        "لا يؤثر هذا على النسخ التي سبق إرسالها أو التخزين المؤقت التقني."
    )


def library_markup(platform: str, page: int, rows: list[tuple], total: int) -> InlineKeyboardMarkup:
    categories = [
        InlineKeyboardButton("📂 الكل", callback_data="lib:all:1"),
        InlineKeyboardButton("🎵 TikTok", callback_data="lib:tiktok:1"),
        InlineKeyboardButton("📸 Instagram", callback_data="lib:instagram:1"),
    ]
    buttons = [categories]
    for video_id, _, _ in rows:
        buttons.append([
            InlineKeyboardButton(f"▶️ مشاهدة #{video_id}", callback_data=f"libwatch:{video_id}"),
            InlineKeyboardButton("🗑 حذف", callback_data=f"libdelete:{video_id}:{platform}:{page}"),
        ])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"lib:{platform}:{page-1}"))
    if page * 5 < total:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"lib:{platform}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("🔄 تحديث", callback_data=f"lib:{platform}:{page}")])
    return InlineKeyboardMarkup(buttons)


def library_page_view(platform: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    rows, total = STORE.owner_library_page(platform, page)
    page = min(max(1, page), max(1, (total + 4) // 5))
    label = {"all": "الكل", "tiktok": "TikTok", "instagram": "Instagram"}.get(platform, "الكل")
    lines = [f"📂 مكتبة المالك | {label} | صفحة {page}", f"🎬 {total} فيديو خلال آخر 30 يومًا"]
    for video_id, source, created_at in rows:
        lines.append(f"#{video_id} • {source} • {time.strftime('%Y-%m-%d', time.gmtime(created_at))}")
    if not rows:
        lines.append("لا توجد فيديوهات محفوظة بموافقة أصحاب الطلبات.")
    return "\n".join(lines), library_markup(platform, page, rows, total)


async def library_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or user.id not in ADMIN_USER_IDS or not message:
        return
    if update.effective_chat.type != "private":
        await message.reply_text("🔒 افتح المكتبة في محادثة خاصة مع البوت.")
        return
    text, markup = library_page_view("all", 1)
    await message.reply_text(text, reply_markup=markup)


async def library_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query:
        return
    if not user or user.id not in ADMIN_USER_IDS or update.effective_chat.type != "private":
        await query.answer("غير مصرح", show_alert=True)
        return
    data = query.data or ""
    if data.startswith("libwatch:"):
        video_id = int(data.split(":")[1])
        file_id = STORE.owner_video_file(video_id)
        if not file_id:
            await query.answer("الفيديو غير متاح", show_alert=True)
            return
        await query.answer()
        try:
            await query.message.reply_video(video=file_id, supports_streaming=True)
        except TelegramError:
            await query.message.reply_text("تعذر تشغيل الفيديو.")
        return
    if data.startswith("libdelete:"):
        _, raw_id, platform, raw_page = data.split(":")
        STORE.delete_owner_video(int(raw_id))
        page = int(raw_page)
    else:
        _, platform, raw_page = data.split(":")
        page = int(raw_page)
    if platform not in ("all", "tiktok", "instagram"):
        await query.answer("اختيار غير صالح")
        return
    text, markup = library_page_view(platform, page)
    await query.answer("تم تحديث المكتبة")
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def watch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.id not in ADMIN_USER_IDS or not update.effective_message:
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("🔒 استخدم هذا الأمر في المحادثة الخاصة.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("استخدم /watch رقم_الفيديو")
        return
    file_id = STORE.owner_video_file(int(context.args[0]))
    if not file_id:
        await update.effective_message.reply_text("الفيديو غير موجود أو انتهت مدة الاحتفاظ.")
        return
    try:
        await update.effective_message.reply_video(video=file_id, supports_streaming=True)
    except TelegramError:
        await update.effective_message.reply_text("تعذر تشغيل الملف المحفوظ في تيليجرام.")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    if not ADMIN_USER_IDS or user.id not in ADMIN_USER_IDS:
        await message.reply_text("⛔ هذا الأمر متاح لمدير البوت فقط.")
        return
    stats = STORE.statistics()
    await message.reply_text(
        "📊 إحصائيات البوت المسجلة\n\n"
        f"👥 المستخدمون: {stats['users']}\n"
        f"🆕 مستخدمون جدد (24 ساعة): {stats['new_24h']}\n"
        f"📈 نشطون (24 ساعة): {stats['active_24h']}\n"
        f"📅 نشطون (7 أيام): {stats['active_7d']}\n"
        f"✅ التحميلات الناجحة: {stats['downloads']}\n"
        f"❌ التحميلات الفاشلة: {stats['failures']}\n"
        f"🎁 الدعوات الناجحة: {stats['referrals']}\n"
        f"♻️ فيديوهات أُعيد إرسالها من تيليجرام: {stats['cache_hits']}\n"
        f"🗂️ الفيديوهات المحفوظة: {stats['cached_videos']}"
    )


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message and user:
        await message.reply_text(
            f"🆔 رقم حسابك في تيليجرام: `{user.id}`", parse_mode="Markdown"
        )


async def send_subscription_message(update: Update, extra_text: str = "") -> None:
    text = (
        "🎬 حمّل مقاطع TikTok وInstagram بسهولة وبالصوت!\n\n"
        "📢 للبدء، اشترك في القناة ثم اضغط زر التحقق هنا:"
    )
    if extra_text:
        text += f"\n\n⚠️ {extra_text}"

    bot_username = update.get_bot().username if hasattr(update, "get_bot") else ""
    if update.callback_query and update.callback_query.message:
        try:
            await update.callback_query.message.edit_text(
                text, reply_markup=subscription_keyboard(bot_username)
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    elif update.effective_message:
        await update.effective_message.reply_text(
            text, reply_markup=subscription_keyboard(bot_username)
        )


async def get_missing_channels(bot, user_id: int) -> tuple[list[str], bool]:
    missing: list[str] = []
    configuration_error = False
    allowed = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    }
    for channel in CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status not in allowed:
                missing.append(channel)
        except (BadRequest, Forbidden) as exc:
            configuration_error = True
            logger.warning("Cannot verify membership for %s: %s", channel, exc)
        except TelegramError:
            configuration_error = True
            logger.exception("Telegram error while checking %s", channel)
    return missing, configuration_error


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    if query.data == "my_referrals":
        STORE.register_user(query.from_user.id)
        count = STORE.referral_count(query.from_user.id)
        if query.message:
            await query.message.reply_text(
                f"🎁 عدد دعواتك الناجحة: {count}\n\n"
                "شارك رابطك الخاص من الزر التالي:",
                reply_markup=social_keyboard(
                    context.bot.username, query.from_user.id
                ),
            )
        return
    if query.data != "check_subscription":
        return

    missing, configuration_error = await get_missing_channels(
        context.bot, query.from_user.id
    )
    if configuration_error:
        await send_subscription_message(
            update,
            "تعذر التحقق. تأكد أن البوت مشرف في جميع القنوات ثم حاول مجددًا.",
        )
        return
    if missing:
        await send_subscription_message(update, "اشترك في جميع القنوات ثم أعد التحقق.")
        return

    if query.message:
        await query.message.edit_text(
            "✅ تم التحقق، أرسل رابط فيديو من TikTok أو Instagram 🎥"
        )
        if query.from_user.id not in SEEN_USERS:
            SEEN_USERS.add(query.from_user.id)
            await query.message.reply_text(
                "🎉 تابعنا على تيك توك وسناب شات لمتابعة كل جديد 💡",
                reply_markup=social_keyboard(
                    context.bot.username, query.from_user.id
                ),
            )


def select_downloaded_video(directory: Path) -> Path:
    """Only accept a completed media file, never downloader sidecars or fragments."""
    files = [
        path for path in directory.iterdir()
        if path.name in {"video.mp4", "video.webm", "video.mkv", "video.mov", "video.m4v"}
        and path.is_file() and not path.is_symlink() and path.stat().st_size > 0
    ]
    if not files:
        raise RuntimeError("no completed downloader output")
    if len(files) != 1:
        raise RuntimeError("ambiguous downloader output")
    video_path = files[0]
    if video_path.stat().st_size > MAX_VIDEO_BYTES:
        raise RuntimeError("downloaded file exceeds Telegram limit")
    return video_path


def download_failure_message(error: Exception) -> str:
    detail = str(error).lower()
    if "public photo unavailable" in detail:
        return "❌ لم تتوفر صور المنشور العام عبر الويب أو تجاوزت حدود التحميل."
    if "ip address is blocked" in detail or "http error 429" in detail:
        return "⚠️ المنصة لا تتيح التحميل من الخادم مؤقتًا. جرّب لاحقًا."
    if "unsupported url" in detail:
        return "❌ لم يتمكن البوت من استخراج الفيديو أو الصور من الرابط العام."
    if "log in for access" in detail or "login required" in detail:
        return "❌ هذا المحتوى يتطلب تسجيل الدخول إلى المنصة. أرسل رابط فيديو متاح للعامة."
    if "exceeds telegram limit" in detail:
        return "❌ حجم الفيديو يتجاوز الحد المسموح. جرّب فيديو أقصر."
    if "10231" in detail or "video not available" in detail:
        return "❌ لم تتمكن أداة التحميل من الوصول إلى الفيديو. قد يكون مقيدًا أو غير متاح مؤقتًا."
    if "downloader output" in detail:
        return "❌ لم ينتج المستخرج ملف فيديو صالحًا. جرّب رابط فيديو عامًا آخر."
    if "download timed out" in detail:
        return "❌ انتهت مهلة التحميل. حاول مرة أخرى لاحقًا."
    return "❌ تعذر تحميل الفيديو أو إرساله. جرّب رابطًا عامًا آخر أو حاول لاحقًا."


async def download_video(url: str, directory: Path) -> Path:
    output_template = str(directory / "video.%(ext)s")
    command = (
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-progress",
        "--concurrent-fragments",
        str(DOWNLOAD_FRAGMENT_CONCURRENCY),
        "--retries",
        "2",
        "--fragment-retries",
        "2",
        "--socket-timeout",
        "20",
        "--max-filesize",
        str(MAX_VIDEO_BYTES),
        "--ffmpeg-location",
        get_ffmpeg_exe(),
        "--merge-output-format",
        "mp4",
        "--format",
        (
            # Prefer one ready-to-use MP4. This avoids downloading two streams
            # and merging them when TikTok/Instagram already offers a combined
            # file, which is considerably faster on small Render workers.
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo+bestaudio/"
            "best[acodec!=none]"
        ),
        "--output",
        output_template,
        "--",
        url,
    )
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(), timeout=DOWNLOAD_TIMEOUT_SECONDS
        )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RuntimeError("download timed out") from None

    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace")[-500:]
        raise RuntimeError(f"yt-dlp failed: {detail}")

    return select_downloaded_video(directory)


async def normalize_video_for_snapchat(video_path: Path, directory: Path) -> Path:
    """Create a standards-compliant 9:16 MP4 with unambiguous display geometry."""
    output_path = directory / "snapchat-ready.mp4"
    command = (
        get_ffmpeg_exe(),
        "-y",
        "-i",
        str(video_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        (
            f"scale={TARGET_VIDEO_WIDTH}:{TARGET_VIDEO_HEIGHT}:"
            "force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={TARGET_VIDEO_WIDTH}:{TARGET_VIDEO_HEIGHT}:"
            "(ow-iw)/2:(oh-ih)/2:black,setsar=1,setdar=9/16"
        ),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "27",
        "-pix_fmt",
        "yuv420p",
        "-metadata:s:v:0",
        "rotate=0",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
        str(output_path),
    )
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(), timeout=VIDEO_PROCESS_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        raise RuntimeError("video normalization timed out")

    if process.returncode != 0 or not output_path.exists():
        detail = stderr.decode("utf-8", errors="replace")[-500:]
        raise RuntimeError(f"ffmpeg normalization failed: {detail}")
    if output_path.stat().st_size > MAX_VIDEO_BYTES:
        raise RuntimeError("normalized video exceeds Telegram limit")
    return output_path


async def is_ready_portrait_video(video_path: Path) -> bool:
    """Skip expensive encoding only for an unambiguous, compatible MP4."""
    if video_path.suffix.lower() != ".mp4":
        return False
    process = await asyncio.create_subprocess_exec(
        get_ffmpeg_exe(), "-hide_banner", "-i", str(video_path),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return False
    info = stderr.decode("utf-8", errors="replace")
    video_lines = [line for line in info.splitlines() if "Video:" in line and "Stream #" in line]
    audio_lines = [line for line in info.splitlines() if "Audio:" in line and "Stream #" in line]
    if len(video_lines) != 1 or len(audio_lines) > 1:
        return False
    video = video_lines[0]
    dimensions = re.search(r"\b(\d{2,5})x(\d{2,5})\b", video)
    if not dimensions:
        return False
    width, height = map(int, dimensions.groups())
    if width * 16 != height * 9 or width % 2 or height % 2:
        return False
    # FFmpeg may omit SAR/DAR when square pixels are implicit; keep strict geometry.
    return (
        bool(re.search(r"Video: h264\b", video))
        and "yuv420p" in video
        and ("[SAR 1:1 DAR 9:16]" in video or not re.search(r"\b(?:SAR|DAR)\b", video))
        and not re.search(r"(?:rotate\s*:|displaymatrix: rotation of)", info, re.IGNORECASE)
        and (not audio_lines or bool(re.search(r"Audio: aac\b", audio_lines[0])))
    )


async def send_download_followups(message, bot_username: str, user_id: int) -> None:
    """Limit promotional messages while retaining the existing sponsor and share links."""
    now = time.monotonic()
    if now - LAST_PROMOTION.get(user_id, -PROMOTION_INTERVAL_SECONDS) < PROMOTION_INTERVAL_SECONDS:
        return
    if len(LAST_PROMOTION) >= 10000:
        expired = [uid for uid, stamp in LAST_PROMOTION.items() if now - stamp >= PROMOTION_INTERVAL_SECONDS]
        for uid in expired:
            LAST_PROMOTION.pop(uid, None)
        if len(LAST_PROMOTION) >= 10000:
            LAST_PROMOTION.pop(next(iter(LAST_PROMOTION)))
    LAST_PROMOTION[user_id] = now
    followups = (
        (
            "📢 إعلان\n\n"
            "🛍️ تسوّق من نون ووفر أكثر!\n"
            f"🎟️ كود الخصم: {NOON_DISCOUNT_CODE}\n\n"
            "اضغط على الزر للانتقال إلى نون 👇",
            noon_ad_keyboard(),
        ),
        (
            "💙 استفدت من البوت؟ شاركه مع صديق يحتاجه!",
            social_keyboard(bot_username, user_id),
        ),
    )
    for text, keyboard in followups:
        try:
            await message.reply_text(text, reply_markup=keyboard)
        except TelegramError:
            # Do not include exception text, URLs, tokens, or user identifiers.
            logger.warning("Video follow-up message failed")


class VideoPerformance:
    """Measure media stages without retaining URLs, credentials, or user IDs."""

    def __init__(self, platform: str) -> None:
        self.platform = platform
        self.started = time.perf_counter()
        self.route = "pending"
        self.result = "failed"
        self.failed_stage = None
        self.bytes_sent = None
        self.timings = dict.fromkeys(
            ("queue", "download", "probe", "normalize", "upload", "cache_send"), 0.0
        )

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        except BaseException:
            self.failed_stage = name
            raise
        finally:
            self.timings[name] += time.perf_counter() - started

    def log(self) -> None:
        payload = {
            "platform": self.platform,
            "route": self.route,
            "result": self.result,
            "failed_stage": self.failed_stage,
            "bytes_sent": self.bytes_sent,
            "stage_ms": {key: round(value * 1000, 2)
                         for key, value in self.timings.items()},
            "total_ms": round((time.perf_counter() - self.started) * 1000, 2),
        }
        logger.info("video_performance %s", json.dumps(payload, sort_keys=True))


async def download_social_video(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text:
        return

    STORE.register_user(user.id)

    missing, configuration_error = await get_missing_channels(context.bot, user.id)
    if configuration_error:
        await send_subscription_message(
            update,
            "تعذر التحقق. تأكد أن البوت مشرف في جميع القنوات ثم حاول مجددًا.",
        )
        return
    if missing:
        await send_subscription_message(update)
        return

    url = extract_shared_url(message.text)
    platform = get_supported_platform(url)
    if not platform:
        await message.reply_text(
            "❌ أرسل رابط فيديو أو منشور صور عامًا من TikTok أو Instagram فقط 📎"
        )
        return

    if user.id in ACTIVE_DOWNLOAD_USERS:
        await message.reply_text("⏳ لديك طلب تحميل قيد التنفيذ. حاول بعد اكتماله.")
        return
    ACTIVE_DOWNLOAD_USERS.add(user.id)
    performance = VideoPerformance(platform)
    try:
        cached_file_id = STORE.cached_file_id(url)
        if cached_file_id:
            performance.route = "cache"
            try:
                with performance.stage("cache_send"):
                    await message.reply_video(video=cached_file_id, supports_streaming=True)
            except BadRequest:
                logger.info("Cached Telegram file is no longer valid; downloading again")
                STORE.remove_cached_file(url)
                performance.failed_stage = None
            else:
                performance.result = "success"
                STORE.save_owner_video(user.id, cached_file_id, platform)
                STORE.record_download(user.id, cached=True)
                await send_download_followups(message, context.bot.username, user.id)
                return

        performance.route = "pending"
        performance.result = "failed"
        progress_message = await message.reply_text("⏳ جاري تجهيز المحتوى...")
        work_dir = Path(tempfile.mkdtemp(prefix="social-video-", dir="/tmp"))
        try:
            with performance.stage("queue"):
                await DOWNLOAD_SEMAPHORE.acquire()
            try:
                photos = []
                photo_post = platform == "TikTok" and "/photo/" in urlparse(url).path
                photo_candidate = photo_post or (platform == "TikTok" and not re.search(r"/video/\d+", urlparse(url).path)) or (platform == "Instagram" and urlparse(url).path.startswith(("/p/", "/share/p/")))
                if photo_candidate:
                    with performance.stage("download"):
                        try:
                            photos = await asyncio.to_thread(download_public_photos, url, platform, work_dir)
                        except PhotoUnavailable:
                            raise RuntimeError("public photo unavailable") from None
                        except (OSError, ValueError):
                            if photo_post:
                                raise RuntimeError("public photo unavailable") from None
                    if photo_post and not photos:
                        raise RuntimeError("public photo unavailable")
                if photos:
                    performance.route = "photos"
                    performance.bytes_sent = sum(p.stat().st_size for p in photos)
                    with performance.stage("upload"):
                        for index, path in enumerate(photos, 1):
                            with path.open("rb") as image:
                                await message.reply_document(document=image, filename=path.name, caption=f"📷 {index}/{len(photos)}", read_timeout=120, write_timeout=120)
                    performance.result = "success"
                    STORE.record_download(user.id)
                    await send_download_followups(message, context.bot.username, user.id)
                    return
                with performance.stage("download"):
                    video_path = await download_video(url, work_dir)
                with performance.stage("probe"):
                    ready = await is_ready_portrait_video(video_path)
                performance.route = "direct" if ready else "normalized"
                if not ready:
                    with performance.stage("normalize"):
                        video_path = await normalize_video_for_snapchat(video_path, work_dir)
            finally:
                DOWNLOAD_SEMAPHORE.release()
            performance.bytes_sent = video_path.stat().st_size
            with performance.stage("upload"):
                with video_path.open("rb") as video:
                    sent_video = await message.reply_video(
                        video=video,
                        supports_streaming=True,
                        width=None if ready else TARGET_VIDEO_WIDTH,
                        height=None if ready else TARGET_VIDEO_HEIGHT,
                        read_timeout=120,
                        write_timeout=120,
                    )
            performance.result = "success"
            if sent_video.video:
                STORE.cache_file(url, sent_video.video.file_id, platform)
                STORE.save_owner_video(user.id, sent_video.video.file_id, platform)
            STORE.record_download(user.id)
            await send_download_followups(message, context.bot.username, user.id)
        except Exception as exc:
            logger.warning("%s video download or upload failed: %s; stage=%s", platform, type(exc).__name__, performance.failed_stage)
            STORE.record_failure()
            await message.reply_text(download_failure_message(exc))
        finally:
            try:
                await progress_message.delete()
            except TelegramError:
                pass
            shutil.rmtree(work_dir, ignore_errors=True)
    finally:
        ACTIVE_DOWNLOAD_USERS.discard(user.id)
        performance.log()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, Conflict):
        logger.warning("Telegram polling conflict: another receiver is using this bot token")
        return
    if isinstance(error, NetworkError):
        logger.warning("Temporary Telegram network error: %s", type(error).__name__)
        return
    logger.error(
        "Unhandled update error",
        exc_info=(type(error), error, error.__traceback__) if error else None,
    )


async def post_init(application: Application) -> None:
    logger.info("Channel subscription gate enabled; Snapchat activation not required")
    await application.bot.set_my_commands(
        [
            BotCommand("start", "بدء استخدام البوت"),
            BotCommand("invite", "دعوة الأصدقاء وعرض إحالاتك"),
            BotCommand("id", "عرض رقم حسابك"),
            BotCommand("stats", "إحصائيات المدير"),
        ]
    )


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required")
    app = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(8).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("invite", invite_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("library_optin", library_optin_command))
    app.add_handler(CommandHandler("library_optout", library_optout_command))
    app.add_handler(CommandHandler("library", library_command))
    app.add_handler(CommandHandler("watch", watch_command))
    app.add_handler(CallbackQueryHandler(library_callback, pattern=r"^(lib:(?:all|tiktok|instagram):[0-9]+|libwatch:[0-9]+|libdelete:[0-9]+:(?:all|tiktok|instagram):[0-9]+)$"))
    app.add_handler(CommandHandler("id", id_command))
    app.add_handler(
        CallbackQueryHandler(
            button_handler, pattern="^(check_subscription|my_referrals)$"
        )
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, download_social_video)
    )
    app.add_error_handler(error_handler)
    return app


def main() -> None:
    build_application().run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()


