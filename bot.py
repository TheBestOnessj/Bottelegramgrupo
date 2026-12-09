"""
Remi — bot de Telegram para administración de grupos.
Archivo único (todo el bot en este .py), generado a partir de la versión modular.

Requisitos: python-telegram-bot>=20.8, aiohttp, psycopg[binary], pillow
(opcional: aiolimiter).
Variables de entorno: TOKEN (obligatorio), DATABASE_URL (opcional; SQLite si falta),
PORT, WELCOME_VIDEO_PATH, WELCOME_GIF_PATH, SUPPORT_URL, SUDO_USERS,
FEEDBACK_CHAT (canal o usuario donde llegan los reportes de /feedback).
"""

import asyncio
import glob
import hashlib
import html
import io
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
import aiohttp
import psycopg
import telegram
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple
from aiohttp import web
from psycopg.rows import dict_row
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters

# ==============================================================================
# 1. CONFIGURACIÓN GLOBAL
# ==============================================================================

# InputSticker solo existe en PTB >= 20.8; si no está, kang usa la API antigua.
try:
    from telegram import InputSticker
except ImportError:
    InputSticker = None

# AIORateLimiter necesita el paquete opcional `aiolimiter`
# (pip install "python-telegram-bot[rate-limiter]"). Si no está instalado,
# el bot arranca igual pero sin rate limiter, en vez de crashear.
try:
    from telegram.ext import AIORateLimiter
except ImportError:
    AIORateLimiter = None

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# httpx y aiohttp.access escriben la URL completa de cada petición a la API de
# Telegram, y esa URL CONTIENE EL TOKEN del bot. Bajamos su nivel para que el
# token no acabe impreso en los logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

# filters.StatusUpdate es una CLASE en las versiones nuevas de python-telegram-bot;
# el filtro negable es .ALL. En versiones antiguas ya era un filtro.
STATUS_UPDATE_FILTER = getattr(filters.StatusUpdate, "ALL", None) or filters.StatusUpdate

TOKEN = os.getenv("TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
_raw_port = (os.getenv("PORT") or "10000").strip()
try:
    PORT = int(_raw_port) if _raw_port else 10000
except ValueError:
    PORT = 10000
WELCOME_VIDEO_PATH = os.getenv("WELCOME_VIDEO_PATH", "welcome.mp4")
WELCOME_GIF_PATH = os.getenv("WELCOME_GIF_PATH", "welcome.gif")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/TheBestOne_77")
# Canal o usuario donde llegan los reportes de /feedback (además de los SUDO_USERS).
FEEDBACK_CHAT = os.getenv("FEEDBACK_CHAT", "").strip()

USE_POSTGRES = bool(DATABASE_URL)

# ==============================================================================
# 2. CAPA DE BASE DE DATOS (NEON POSTGRES + FALLBACK SQLITE LOCAL)
# ==============================================================================

# ==============================================================================
# 1. CAPA DE BASE DE DATOS (NEON POSTGRES + FALLBACK SQLITE LOCAL)
# ==============================================================================

class Database:
    """Capa de datos con conexiones persistentes.

    Antes se abría una conexión nueva por consulta (con Neon = un apretón de
    manos TLS por cada mensaje). Ahora se reutiliza la conexión y solo se
    descarta si falla, para que la siguiente consulta abra una nueva.
    """

    def __init__(self, db_url: str = "", sqlite_path: str = "bot_local.db"):
        self.db_url = db_url
        self.sqlite_path = sqlite_path
        self.use_pg = bool(db_url)
        self._pg = None
        self._sqlite = None

    def _pg_conn(self):
        if self._pg is None or self._pg.closed:
            self._pg = psycopg.connect(self.db_url, row_factory=dict_row)
        return self._pg

    def _sqlite_conn(self):
        if self._sqlite is None:
            self._sqlite = sqlite3.connect(
                self.sqlite_path, check_same_thread=False
            )
            self._sqlite.row_factory = sqlite3.Row
        return self._sqlite

    def reset(self) -> None:
        """Cierra las conexiones; la próxima consulta abre una nueva."""
        for conn in (self._pg, self._sqlite):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self._pg = None
        self._sqlite = None

    def _adapt_sql(self, sql: str) -> str:
        if self.use_pg:
            return sql
        return sql.replace("%s", "?")

    def _with_retry(self, work):
        """Ejecuta una consulta reintentando una vez con conexión nueva.

        Todas las consultas de este bot son idempotentes (fijan valores
        absolutos, insert-or-update o delete), así que el reintento es seguro.
        """
        for attempt in (1, 2):
            try:
                return work()
            except Exception:
                self.reset()
                if attempt == 2:
                    raise
        return None

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        query = self._adapt_sql(sql)

        def work() -> None:
            if self.use_pg:
                conn = self._pg_conn()
                with conn.cursor() as cur:
                    cur.execute(query, params)
                conn.commit()
            else:
                conn = self._sqlite_conn()
                conn.execute(query, params)
                conn.commit()

        self._with_retry(work)

    def fetchone(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> Optional[Dict[str, Any]]:
        query = self._adapt_sql(sql)

        def work() -> Optional[Dict[str, Any]]:
            if self.use_pg:
                conn = self._pg_conn()
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    row = cur.fetchone()
                    return dict(row) if row else None
            conn = self._sqlite_conn()
            cur = conn.execute(query, params)
            row = cur.fetchone()
            return dict(row) if row else None

        return self._with_retry(work)

    def fetchall(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> List[Dict[str, Any]]:
        query = self._adapt_sql(sql)

        def work() -> List[Dict[str, Any]]:
            if self.use_pg:
                conn = self._pg_conn()
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    rows = cur.fetchall()
                    return [dict(r) for r in rows]
            conn = self._sqlite_conn()
            cur = conn.execute(query, params)
            rows = cur.fetchall()
            return [dict(r) for r in rows]

        return self._with_retry(work)

    def init_schema(self) -> None:
        if self.use_pg:
            statements = [
                """
                CREATE TABLE IF NOT EXISTS chat_settings (
                    chat_id BIGINT PRIMARY KEY,
                    lang TEXT DEFAULT 'es',
                    rules TEXT DEFAULT '',
                    welcome TEXT DEFAULT '',
                    goodbye TEXT DEFAULT '',
                    warn_limit INTEGER DEFAULT 3,
                    chatbot_enabled BOOLEAN DEFAULT FALSE,
                    nsfw_enabled BOOLEAN DEFAULT FALSE
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS warns (
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    count INTEGER DEFAULT 0,
                    PRIMARY KEY (chat_id, user_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS notes (
                    chat_id BIGINT NOT NULL,
                    name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    PRIMARY KEY (chat_id, name)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS filters (
                    chat_id BIGINT NOT NULL,
                    keyword TEXT NOT NULL,
                    reply TEXT NOT NULL,
                    PRIMARY KEY (chat_id, keyword)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS disabled_commands (
                    chat_id BIGINT NOT NULL,
                    command TEXT NOT NULL,
                    PRIMARY KEY (chat_id, command)
                )
                """,
            ]
        else:
            statements = [
                """
                CREATE TABLE IF NOT EXISTS chat_settings (
                    chat_id INTEGER PRIMARY KEY,
                    lang TEXT DEFAULT 'es',
                    rules TEXT DEFAULT '',
                    welcome TEXT DEFAULT '',
                    goodbye TEXT DEFAULT '',
                    warn_limit INTEGER DEFAULT 3,
                    chatbot_enabled INTEGER DEFAULT 0,
                    nsfw_enabled INTEGER DEFAULT 0
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS warns (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    count INTEGER DEFAULT 0,
                    PRIMARY KEY (chat_id, user_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS notes (
                    chat_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    PRIMARY KEY (chat_id, name)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS filters (
                    chat_id INTEGER NOT NULL,
                    keyword TEXT NOT NULL,
                    reply TEXT NOT NULL,
                    PRIMARY KEY (chat_id, keyword)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS disabled_commands (
                    chat_id INTEGER NOT NULL,
                    command TEXT NOT NULL,
                    PRIMARY KEY (chat_id, command)
                )
                """,
            ]

        for stmt in statements:
            self.execute(stmt)
        # Migración ligera para bases creadas antes de que existiera la columna.
        self.ensure_column("chat_settings", "goodbye TEXT DEFAULT ''")

        # --- Antispam: bloqueos por chat, lista negra y ajustes de sanción ---
        int_type = "BIGINT" if self.use_pg else "INTEGER"
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS locks (
                chat_id {int_type} NOT NULL,
                lock_type TEXT NOT NULL,
                PRIMARY KEY (chat_id, lock_type)
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS blacklist (
                chat_id {int_type} NOT NULL,
                word TEXT NOT NULL,
                PRIMARY KEY (chat_id, word)
            )
            """
        )
        for column in (
            "flood_limit INTEGER DEFAULT 0",
            "flood_window INTEGER DEFAULT 10",
            "flood_action TEXT DEFAULT 'silenciar'",
            "blacklist_action TEXT DEFAULT 'advertir'",
            "lock_action TEXT DEFAULT 'borrar'",
            # Verificación / canal obligatorio / registros / modo nocturno
            "verif_enabled INTEGER DEFAULT 0",
            "verif_timeout INTEGER DEFAULT 5",
            "force_channel TEXT DEFAULT ''",
            "log_channel TEXT DEFAULT ''",
            "nightmode_start TEXT DEFAULT ''",
            "nightmode_end TEXT DEFAULT ''",
            "nightmode_utc_offset INTEGER DEFAULT 0",
            "nightmode_active INTEGER DEFAULT 0",
            "saved_permissions TEXT DEFAULT ''",
        ):
            self.ensure_column("chat_settings", column)

        # Bases creadas por versiones antiguas del bot: columnas que puedan
        # faltar (el título de los grupos se guarda para buscar por nombre).
        self.ensure_column("chat_settings", "title TEXT DEFAULT ''")
        self.ensure_column("command_stats", "command TEXT DEFAULT ''")
        self.ensure_column("command_stats", f"chat_id {int_type} DEFAULT 0")
        self.ensure_column("command_stats", "uses INTEGER DEFAULT 0")
        self.ensure_column("stats", f"chat_id {int_type} DEFAULT 0")
        self.ensure_column("stats", f"user_id {int_type} DEFAULT 0")
        self.ensure_column("stats", "messages INTEGER DEFAULT 0")

        # Verificaciones pendientes (captcha / canal obligatorio)
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS verifications (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                message_id {int_type} DEFAULT 0,
                expires_at {int_type} DEFAULT 0,
                kind TEXT DEFAULT 'captcha',
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        # Estadísticas de actividad por usuario
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS stats (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                messages INTEGER DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        # Federaciones: baneos compartidos entre varios grupos
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS federations (
                fed_id TEXT PRIMARY KEY,
                name TEXT DEFAULT '',
                owner_id {int_type} NOT NULL,
                created_at {int_type} DEFAULT 0
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS fed_chats (
                fed_id TEXT NOT NULL,
                chat_id {int_type} NOT NULL,
                PRIMARY KEY (fed_id, chat_id)
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS fed_bans (
                fed_id TEXT NOT NULL,
                user_id {int_type} NOT NULL,
                reason TEXT DEFAULT '',
                banned_by {int_type} DEFAULT 0,
                banned_at {int_type} DEFAULT 0,
                PRIMARY KEY (fed_id, user_id)
            )
            """
        )
        # Códigos de invitación de un solo uso (24 h) para unir grupos
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS fed_invites (
                code TEXT PRIMARY KEY,
                fed_id TEXT NOT NULL,
                created_by {int_type} NOT NULL,
                created_at {int_type} DEFAULT 0,
                expires_at {int_type} DEFAULT 0,
                used_at {int_type} DEFAULT 0
            )
            """
        )
        # Solicitudes de unión esperando la aprobación del dueño
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS fed_join_requests (
                request_id TEXT PRIMARY KEY,
                code TEXT DEFAULT '',
                fed_id TEXT NOT NULL,
                chat_id {int_type} NOT NULL,
                chat_title TEXT DEFAULT '',
                member_count INTEGER DEFAULT 0,
                requested_by {int_type} DEFAULT 0,
                requested_at {int_type} DEFAULT 0,
                status TEXT DEFAULT 'pending'
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS command_stats (
                command TEXT NOT NULL,
                chat_id {int_type} NOT NULL,
                uses INTEGER DEFAULT 0,
                PRIMARY KEY (command, chat_id)
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS feedback (
                chat_id {int_type} DEFAULT 0,
                user_id {int_type} NOT NULL,
                kind TEXT DEFAULT 'feedback',
                text TEXT DEFAULT '',
                created_at {int_type} DEFAULT 0
            )
            """
        )
        self.execute(
            """
            CREATE TABLE IF NOT EXISTS i18n_cache (
                lang TEXT NOT NULL,
                src_hash TEXT NOT NULL,
                src TEXT DEFAULT '',
                dst TEXT DEFAULT '',
                PRIMARY KEY (lang, src_hash)
            )
            """
        )
        # Citas guardadas por grupo (búsqueda con /buscarcita) y sus votos.
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS quotes (
                id TEXT PRIMARY KEY,
                chat_id {int_type} NOT NULL,
                user_id {int_type} DEFAULT 0,
                name TEXT DEFAULT '',
                username TEXT DEFAULT '',
                text TEXT DEFAULT '',
                created_at {int_type} DEFAULT 0,
                react_laugh INTEGER DEFAULT 0,
                react_cry INTEGER DEFAULT 0,
                react_angry INTEGER DEFAULT 0
            )
            """
        )
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_quotes_chat ON quotes (chat_id)"
        )
        # Un voto por usuario y cita (😂/😭/😡): cambiar de emoji mueve el voto.
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS quote_votes (
                quote_id TEXT NOT NULL,
                user_id {int_type} NOT NULL,
                emoji INTEGER DEFAULT 0,
                PRIMARY KEY (quote_id, user_id)
            )
            """
        )
        # Pack de citas del grupo: todas las citas quedan como stickers ahí.
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS quote_packs (
                chat_id {int_type} PRIMARY KEY,
                pack_name TEXT DEFAULT '',
                title TEXT DEFAULT '',
                owner_id {int_type} DEFAULT 0,
                created_at {int_type} DEFAULT 0
            )
            """
        )
        self.ensure_column("fed_bans", f"banned_by {int_type} DEFAULT 0")
        self.ensure_column("fed_bans", f"banned_at {int_type} DEFAULT 0")

    def ensure_column(self, table: str, column_def: str) -> None:
        """Agrega una columna si no existe (compatible con Postgres y SQLite)."""
        col_name = column_def.split()[0]
        try:
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")
        except Exception as exc:  # la columna ya existe
            logger.debug("Migración %s.%s: %s", table, col_name, exc)

db = Database(DATABASE_URL)

# ==============================================================================
# 3. CACHÉS EN MEMORIA Y AJUSTES DE CHAT
# ==============================================================================

# ==============================================================================
# CACHÉS EN MEMORIA — así no se consulta la BD por cada mensaje que entra
# ==============================================================================

_settings_cache: Dict[int, Dict[str, Any]] = {}
_filters_cache: Dict[int, Dict[str, str]] = {}


def invalidate_chat(chat_id: int) -> None:
    _settings_cache.pop(chat_id, None)


def invalidate_filters(chat_id: int) -> None:
    _filters_cache.pop(chat_id, None)


def get_filters(chat_id: int) -> Dict[str, str]:
    """Filtros del chat cacheados; se recargan solo al guardar o borrar."""
    if chat_id not in _filters_cache:
        rows = db.fetchall(
            "SELECT keyword, reply FROM filters WHERE chat_id = %s", (chat_id,)
        )
        _filters_cache[chat_id] = {row["keyword"]: row["reply"] for row in rows}
    return _filters_cache[chat_id]


def set_chat_setting(chat_id: int, **fields: Any) -> None:
    """Actualiza columnas de chat_settings y refresca la caché."""
    if not fields:
        return
    ensure_chat(chat_id)
    assigns = ", ".join(f"{col} = %s" for col in fields)
    db.execute(
        f"UPDATE chat_settings SET {assigns} WHERE chat_id = %s",
        (*fields.values(), chat_id),
    )
    invalidate_chat(chat_id)

def ensure_chat(chat_id: int) -> Dict[str, Any]:
    row = _settings_cache.get(chat_id)
    if row is not None:
        return row
    row = db.fetchone("SELECT * FROM chat_settings WHERE chat_id = %s", (chat_id,))
    if not row:
        db.execute(
            "INSERT INTO chat_settings (chat_id) VALUES (%s)", (chat_id,)
        )
        row = db.fetchone("SELECT * FROM chat_settings WHERE chat_id = %s", (chat_id,))
    row = row or {"chat_id": chat_id, "warn_limit": 3, "nsfw_enabled": False}
    _settings_cache[chat_id] = row
    return row


_chat_title_cache: Dict[int, str] = {}


def remember_chat_title(chat_id: int, title: str) -> None:
    """Recuerda el título de un grupo (memoria + chat_settings.title).

    No escribe nada si el título no cambió, para que sea barato llamarlo en
    cada mensaje. Sirve para buscar grupos por nombre en /uso y /grupos.
    """
    title = (title or "").strip()
    if not title or _chat_title_cache.get(chat_id) == title:
        return
    _chat_title_cache[chat_id] = title
    try:
        set_chat_setting(chat_id, title=title)
    except Exception:  # noqa: BLE001 — el título es cosmético, nunca debe romper
        logger.debug("No pude guardar el título del chat %s", chat_id)

# ==============================================================================
# 4. UTILIDADES COMPARTIDAS (PERMISOS, DURACIONES, DECORADORES)
# ==============================================================================

def filter_matches(keyword: str, text: str) -> bool:
    """Coincidencia por palabra completa: 'hola' NO matchea dentro de 'cholado'."""
    try:
        pattern = r"(?<!\w)" + re.escape(keyword) + r"(?!\w)"
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        return keyword.lower() in text.lower()

def is_command_disabled(chat_id: int, cmd: str) -> bool:
    row = db.fetchone(
        "SELECT 1 FROM disabled_commands WHERE chat_id = %s AND command = %s",
        (chat_id, cmd.lower()),
    )
    return bool(row)

def _format_user_mention(user) -> str:
    """Devuelve una mención HTML clicable (`tg://user?id=...`) para etiquetar al usuario."""
    if not user:
        return "alguien del chat"
    label = user.first_name or (f"@{user.username}" if user.username else None) or str(user.id)
    return f'<a href="tg://user?id={user.id}">{html.escape(label)}</a>'


def resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    msg = update.effective_message
    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        return _format_user_mention(msg.reply_to_message.from_user)
    if msg and msg.entities:
        for ent in msg.entities:
            if ent.type == "text_mention" and ent.user:
                return _format_user_mention(ent.user)
    if context.args:
        raw_arg = " ".join(context.args).strip()
        if raw_arg.startswith("@") and len(raw_arg) > 1:
            return html.escape(raw_arg)
        return html.escape(raw_arg)
    return "alguien del chat"

# ==============================================================================
# 4. PERMISOS Y MODERACIÓN (ban / kick / mute / warn / reglas / bienvenida)
# ==============================================================================

# SUDO_USERS acepta IDs numéricos y/o @usuarios (los @ se resuelven al arrancar).
_SUDO_TOKENS = [
    x.strip()
    for x in os.getenv("SUDO_USERS", "").replace(" ", "").split(",")
    if x.strip()
]
SUDO_USERS: set = {
    int(x) for x in _SUDO_TOKENS if x.lstrip("-").isdigit()
}
SUDO_USERNAMES: set = {
    x.lstrip("@") for x in _SUDO_TOKENS if not x.lstrip("-").isdigit()
}


async def resolve_sudo_usernames(bot) -> None:
    """Convierte los @usuarios de SUDO_USERS en IDs reales al arrancar el bot."""
    for username in list(SUDO_USERNAMES):
        try:
            chat = await bot.get_chat(f"@{username}")
            if chat.type == ChatType.PRIVATE and chat.id:
                SUDO_USERS.add(chat.id)
                SUDO_USERNAMES.discard(username)
                logger.info("Sudo resuelto: @%s -> %s", username, chat.id)
        except TelegramError as exc:
            logger.warning("No pude resolver el sudo @%s: %s", username, exc)

# Estado de miembro que cuenta como "administrador".
# (OWNER existe en PTB nuevo; en el viejo el valor era CREATOR.)
_ADMIN_STATUS = getattr(ChatMemberStatus, "OWNER", None) or ChatMemberStatus.CREATOR

DURATION_RE = re.compile(r"^(?:\d+\s*[smhdw]\s*)+$", re.IGNORECASE)
DURATION_PART_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
MAX_RESTRICTION = timedelta(days=366)


def parse_duration(text: str) -> Optional[timedelta]:
    """Convierte '1d', '2h30m', '45m' en timedelta. None si no es duración."""
    raw = (text or "").strip().lower()
    if not raw or not DURATION_RE.match(raw):
        return None
    total = 0
    for value, unit in DURATION_PART_RE.findall(raw):
        total += int(value) * UNIT_SECONDS[unit]
    return timedelta(seconds=total) if total > 0 else None


def format_duration(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    parts: List[str] = []
    for unit, secs in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        value, total = divmod(total, secs)
        if value:
            parts.append(f"{value}{unit}")
    if total or not parts:
        parts.append(f"{total}s")
    return " ".join(parts)


def split_duration_and_reason(args: List[str]) -> Tuple[Optional[timedelta], str]:
    """Separa una duración opcional del motivo: ['1d', 'spam'] -> (1d, 'spam')."""
    rest = list(args)
    duration = None
    if rest:
        maybe = parse_duration(rest[0])
        if maybe is not None:
            duration = maybe
            rest = rest[1:]
    return duration, " ".join(rest).strip()


def build_until_date(duration: Optional[timedelta]) -> Optional[datetime]:
    if not duration:
        return None
    return datetime.now(timezone.utc) + min(duration, MAX_RESTRICTION)


def _permissions(can_send: bool) -> ChatPermissions:
    """Permisos completos (True) o totalmente restringidos (False)."""
    return ChatPermissions(
        can_send_messages=can_send,
        can_send_audios=can_send,
        can_send_documents=can_send,
        can_send_photos=can_send,
        can_send_videos=can_send,
        can_send_video_notes=can_send,
        can_send_voice_notes=can_send,
        can_send_polls=can_send,
        can_send_other_messages=can_send,
        can_add_web_page_previews=can_send,
        can_change_info=can_send,
        can_invite_users=can_send,
        can_pin_messages=can_send,
        can_manage_topics=can_send,
    )


MUTE_PERMISSIONS = _permissions(False)
UNMUTE_PERMISSIONS = _permissions(True)


async def reply_html(msg, text: str) -> None:
    """Responde en HTML; si el contenido del usuario rompe el formato, lo manda plano."""
    try:
        await msg.reply_text(text, parse_mode=ParseMode.HTML)
    except BadRequest:
        await msg.reply_text(text)


async def is_user_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    msg = update.effective_message
    user = update.effective_user
    if not chat:
        return False
    # Administrador anónimo escribiendo en nombre del propio grupo
    if msg and msg.sender_chat and msg.sender_chat.id == chat.id:
        return True
    if not user:
        return False
    if user.id in SUDO_USERS:
        return True
    try:
        member = await chat.get_member(user.id)
    except TelegramError:
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, _ADMIN_STATUS)


async def is_admin_member(chat, user_id: int) -> bool:
    if user_id in SUDO_USERS:
        return True
    try:
        member = await chat.get_member(user_id)
    except TelegramError:
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, _ADMIN_STATUS)


def admin_only(func):
    """Restringe un comando a administradores (en privado siempre deja pasar)."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        chat = update.effective_chat
        if not msg or not chat:
            return
        if chat.type == ChatType.PRIVATE or await is_user_admin(update, context):
            return await func(update, context)
        await msg.reply_text("⛔ Este comando es solo para administradores del grupo.")

    return wrapper

# ==============================================================================
# 5. ESTADO GLOBAL DEL BOT
# ==============================================================================

class BotState:
    """Contenedor mutable para la instancia activa de telegram.Bot."""

    def __init__(self) -> None:
        self.bot: Optional[Any] = None


bot_state = BotState()

# ==============================================================================
# 6. PLANTILLAS Y ENVÍOS ENRIQUECIDOS
# ==============================================================================

def _template_text(msg) -> str:
    """Texto del comando o del mensaje citado (para reglas y bienvenida)."""
    if msg.reply_to_message:
        return (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()
    parts = (msg.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def render_template(template: str, user, chat, count: Optional[int]) -> str:
    """Variables: {user} {name} {id} {chat} {count}."""
    name = html.escape(user.first_name or user.username or "usuario") if user else "usuario"
    values = {
        "{user}": f'<a href="tg://user?id={user.id}">{name}</a>' if user else name,
        "{name}": name,
        "{id}": str(user.id) if user else "0",
        "{chat}": html.escape(chat.title or "este grupo"),
        "{count}": str(count) if count is not None else "?",
    }
    out = template
    for key, value in values.items():
        out = out.replace(key, value)
    return out


# ==============================================================================
# 6. VERIFICACIÓN, CANAL OBLIGATORIO, REGISTROS, MODO NOCTURNO,
#    DESACTIVAR COMANDOS, FEDERACIONES Y BOTONES (Rose / GroupHelpBot)
# ==============================================================================

# Sintaxis de botones para notas, filtros y bienvenidas:
#   [Etiqueta](buttonurl://https://enlace)        -> botón en fila propia
#   [Etiqueta](buttonurl://https://enlace:same)   -> botón en la misma fila
BUTTON_RE = re.compile(r"\[([^\]]+)\]\(buttonurl://([^)]+)\)")


def extract_buttons(text: str) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Separa el texto de los botones [Etiqueta](buttonurl://enlace[:same])."""
    rows: List[List[InlineKeyboardButton]] = []

    def repl(match: re.Match) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        same_row = url.endswith(":same")
        if same_row:
            url = url[: -len(":same")].strip()
        if not re.match(r"^(https?://|tg://)", url, re.IGNORECASE):
            url = "https://" + url
        button = InlineKeyboardButton(label, url=url)
        if same_row and rows:
            rows[-1].append(button)
        else:
            rows.append([button])
        return ""

    clean = BUTTON_RE.sub(repl, text or "")
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    markup = InlineKeyboardMarkup(rows) if rows else None
    return clean or "…", markup


async def send_rich(target_msg, text: str, html_mode: bool = False) -> None:
    """Responde con soporte de botones; cae a texto plano si el HTML del usuario rompe."""
    clean, markup = extract_buttons(text)
    kwargs: Dict[str, Any] = {"reply_markup": markup}
    if html_mode:
        kwargs["parse_mode"] = ParseMode.HTML
    try:
        await target_msg.reply_text(clean, **kwargs)
    except BadRequest:
        try:
            await target_msg.reply_text(clean)
        except BadRequest:
            pass


async def send_rich_chat(chat, text: str, html_mode: bool = False) -> None:
    clean, markup = extract_buttons(text)
    kwargs: Dict[str, Any] = {"reply_markup": markup}
    if html_mode:
        kwargs["parse_mode"] = ParseMode.HTML
    try:
        await chat.send_message(clean, **kwargs)
    except BadRequest:
        try:
            await chat.send_message(clean)
        except BadRequest:
            pass

# ==============================================================================
# 7. CANAL DE REGISTROS
# ==============================================================================

async def log_event(chat_id: int, text: str) -> None:
    """Envía una línea al canal de registros del grupo (si está configurado)."""
    settings = ensure_chat(chat_id)
    target = (settings.get("log_channel") or "").strip()
    if not target or bot_state.bot is None:
        return
    try:
        await bot_state.bot.send_message(
            target,
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except TelegramError as exc:
        logger.warning("No pude enviar el registro de %s a %s: %s", chat_id, target, exc)

# ==============================================================================
# 8. IDIOMA (i18n)
# ==============================================================================

# ==============================================================================
# 7. IDIOMA, CITAS, KANG DE STICKERS, TRADUCTOR Y ESTADÍSTICAS
# ==============================================================================

# ------------------------------- Idioma (i18n) ------------------------------

LANGS: Dict[str, str] = {
    "es": "Español",
    "en": "English",
    "pt": "Português",
    "fr": "Français",
    "de": "Deutsch",
    "it": "Italiano",
    "ja": "日本語",
    "ko": "한국어",
    "zh": "中文",
    "ru": "Русский",
    "ar": "العربية",
    "tr": "Türkçe",
}

TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "es": {
        "dur_for": " durante <b>{dur}</b>",
        "reason_line": "\nMotivo: <i>{reason}</i>",
        "banned": "🚫 <b>{name}</b> fue baneado{dur}.{reason}",
        "unbanned": "✅ <b>{name}</b> fue desbaneado.",
        "kicked": "👢 <b>{name}</b> fue expulsado del grupo.{reason}",
        "muted": "🔇 <b>{name}</b> fue silenciado{dur}.{reason}",
        "unmuted": "🔊 <b>{name}</b> ya puede escribir de nuevo.",
        "warn_count": "⚠️ <b>{name}</b> tiene <b>{count}/{limit}</b> advertencias.{reason}",
        "warn_limit_reached": "🚫 <b>{name}</b> alcanzó {count}/{limit} advertencias y fue expulsado.{reason}",
        "warn_kick_error": "No pude expulsar al usuario: {error}",
        "spam_removed": "🗑️ Mensaje eliminado: {reason}.",
        "spam_muted": "🔇 <b>{name}</b> fue silenciado 10m por {reason}.",
        "spam_kicked": "👢 <b>{name}</b> fue expulsado por {reason}.",
        "spam_banned": "🚫 <b>{name}</b> fue baneado por {reason}.",
        "punish_error": "⚠️ No pude aplicar la sanción: {error}",
        "verify_channel": "👋 Hola {user}.\n\nPara escribir en <b>{chat}</b> primero únete al canal oficial y luego pulsa el botón.",
        "verify_join_btn": "📢 Unirme al canal",
        "verify_ok_btn": "✅ Ya me uní, verificar",
        "verify_captcha": "👋 Hola {user}.\n\nEste grupo usa <b>verificación</b>: pulsa el botón en menos de <b>{timeout} min</b> para poder escribir.",
        "verify_human_btn": "✅ Soy humano",
        "verify_alert_ok": "✅ Verificado, bienvenido!",
        "verify_alert_not_you": "Este botón no es para ti 😅",
        "verify_alert_done": "Ya estás verificado (o tu tiempo expiró).",
        "verify_alert_not_sub": "Aún no te has unido al canal 📢\nÚnete y vuelve a pulsar.",
        "lang_set": "🌐 Idioma del bot en este grupo: <b>{lang}</b>.",
    },
    "en": {
        "dur_for": " for <b>{dur}</b>",
        "reason_line": "\nReason: <i>{reason}</i>",
        "banned": "🚫 <b>{name}</b> was banned{dur}.{reason}",
        "unbanned": "✅ <b>{name}</b> was unbanned.",
        "kicked": "👢 <b>{name}</b> was kicked from the group.{reason}",
        "muted": "🔇 <b>{name}</b> was muted{dur}.{reason}",
        "unmuted": "🔊 <b>{name}</b> can speak again.",
        "warn_count": "⚠️ <b>{name}</b> has <b>{count}/{limit}</b> warnings.{reason}",
        "warn_limit_reached": "🚫 <b>{name}</b> reached {count}/{limit} warnings and was kicked.{reason}",
        "warn_kick_error": "I couldn't kick the user: {error}",
        "spam_removed": "🗑️ Message removed: {reason}.",
        "spam_muted": "🔇 <b>{name}</b> was muted for 10m because of {reason}.",
        "spam_kicked": "👢 <b>{name}</b> was kicked because of {reason}.",
        "spam_banned": "🚫 <b>{name}</b> was banned because of {reason}.",
        "punish_error": "⚠️ I couldn't apply the action: {error}",
        "verify_channel": "👋 Hi {user}.\n\nTo write in <b>{chat}</b>, join the official channel first and then press the button.",
        "verify_join_btn": "📢 Join the channel",
        "verify_ok_btn": "✅ I joined, verify me",
        "verify_captcha": "👋 Hi {user}.\n\nThis group uses <b>verification</b>: press the button within <b>{timeout} min</b> to be able to write.",
        "verify_human_btn": "✅ I'm human",
        "verify_alert_ok": "✅ Verified, welcome!",
        "verify_alert_not_you": "This button is not for you 😅",
        "verify_alert_done": "You're already verified (or your time expired).",
        "verify_alert_not_sub": "You haven't joined the channel yet 📢\nJoin and press again.",
        "lang_set": "🌐 Bot language for this group: <b>{lang}</b>.",
    },
    "pt": {
        "dur_for": " por <b>{dur}</b>",
        "reason_line": "\nMotivo: <i>{reason}</i>",
        "banned": "🚫 <b>{name}</b> foi banido{dur}.{reason}",
        "unbanned": "✅ <b>{name}</b> foi desbanido.",
        "kicked": "👢 <b>{name}</b> foi expulso do grupo.{reason}",
        "muted": "🔇 <b>{name}</b> foi silenciado{dur}.{reason}",
        "unmuted": "🔊 <b>{name}</b> já pode falar novamente.",
        "warn_count": "⚠️ <b>{name}</b> tem <b>{count}/{limit}</b> avisos.{reason}",
        "warn_limit_reached": "🚫 <b>{name}</b> atingiu {count}/{limit} avisos e foi expulso.{reason}",
        "warn_kick_error": "Não consegui expulsar o usuário: {error}",
        "spam_removed": "🗑️ Mensagem apagada: {reason}.",
        "spam_muted": "🔇 <b>{name}</b> foi silenciado por 10m por {reason}.",
        "spam_kicked": "👢 <b>{name}</b> foi expulso por {reason}.",
        "spam_banned": "🚫 <b>{name}</b> foi banido por {reason}.",
        "punish_error": "⚠️ Não consegui aplicar a punição: {error}",
        "verify_channel": "👋 Olá {user}.\n\nPara escrever em <b>{chat}</b>, entre primeiro no canal oficial e depois toque no botão.",
        "verify_join_btn": "📢 Entrar no canal",
        "verify_ok_btn": "✅ Já entrei, verificar",
        "verify_captcha": "👋 Olá {user}.\n\nEste grupo usa <b>verificação</b>: toque no botão em menos de <b>{timeout} min</b> para poder escrever.",
        "verify_human_btn": "✅ Sou humano",
        "verify_alert_ok": "✅ Verificado, bem-vindo!",
        "verify_alert_not_you": "Esse botão não é para você 😅",
        "verify_alert_done": "Você já está verificado (ou o tempo expirou).",
        "verify_alert_not_sub": "Você ainda não entrou no canal 📢\nEntre e toque novamente.",
        "lang_set": "🌐 Idioma do bot neste grupo: <b>{lang}</b>.",
    },
}


def t(chat_id: int, key: str, **kwargs) -> str:
    """Traduce una clave al idioma del grupo (fallback: español)."""
    lang = str(ensure_chat(chat_id).get("lang") or "es")
    table = TRANSLATIONS.get(lang, TRANSLATIONS["es"])
    text = table.get(key) or TRANSLATIONS["es"].get(key, key)
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError):
            return text
    return text

# ==============================================================================
# 9. ALIAS Y COMANDOS DESACTIVADOS
# ==============================================================================

_CMD_ALIASES: Dict[str, str] = {}  # alias de comando -> nombre canónico
PROTECTED_COMMANDS = {"inicio", "start", "ayuda", "help", "activar", "enable", "desactivar", "disable"}
# Comandos del equipo: nunca cuentan como "uso" de los grupos.
DEV_COMMANDS = {
    "botstatus", "estado_bot", "grupos", "botgroups", "uso", "botusage",
    "broadcast", "anuncio_global", "errores", "errors", "log_errores",
    "ping", "latencia",
}


# --------------------------- Desactivar comandos ----------------------------

def canonical_cmd(name: str) -> str:
    key = (name or "").lower().split("@")[0]
    return _CMD_ALIASES.get(key, key)


def gate_disabled(func):
    """Respeta la tabla disabled_commands antes de ejecutar cualquier comando."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        chat = update.effective_chat
        if msg and msg.text and msg.text.startswith("/"):
            typed = msg.text.split()[0].split("@")[0].lstrip("/").lower()
            cmd = canonical_cmd(typed)
            # Solo cuenta el uso real de la gente en grupos: ni los comandos
            # del equipo ni lo que se use en el privado del bot.
            if (
                chat
                and chat.type != ChatType.PRIVATE
                and typed not in DEV_COMMANDS
                and cmd not in DEV_COMMANDS
            ):
                bump_command_usage(cmd, chat.id)
            if chat and getattr(chat, "title", None):
                remember_chat_title(chat.id, chat.title)
            if chat and chat.type != ChatType.PRIVATE:
                if cmd not in PROTECTED_COMMANDS and is_command_disabled(chat.id, cmd):
                    return
        return await func(update, context)

    return wrapper

# ==============================================================================
# 10. CATÁLOGO DE MÓDULOS Y PANEL DE AYUDA
# ==============================================================================

# ==============================================================================
# 2. CATÁLOGO DE MÓDULOS DE REMI EN ESPAÑOL
# ==============================================================================

# Cada módulo declara su estado real en el bot:
#   "done" -> disponible, documenta sus comandos reales
#   "soon" -> próximamente
# Así el panel de ayuda nunca promete algo que no existe.

MODULES: Dict[str, Dict[str, Any]] = {
    # ------------------------- Página 1 -------------------------
    "Comandos de Administración": {
        "emoji": "🛠️",
        "status": "done",
        "action": "quick_commands",
        "desc": "Todos los comandos de administración del bot, con una explicación rápida de cada uno.",
    },
    "Conectar": {
        "emoji": "🔗",
        "status": "done",
        "desc": "Administra tus grupos desde el privado del bot: panel con ajustes, silenciar/abrir, verificación, antiflood, reglas y estadísticas.",
        "commands": [
            ("/conectar", "En privado: lista tus grupos y abre el panel remoto de cada uno."),
            ("Panel del grupo", "Botones para silenciar/abrir el grupo, encender/apagar verificación y antiflood, ver reglas y estadísticas."),
        ],
        "examples": "/conectar",
    },
    "Parejas": {
        "emoji": "💘",
        "status": "done",
        "desc": "La pareja del día: dos miembros activos al azar con su porcentaje de compatibilidad. Sale una vez al día y todos ven la misma.",
        "commands": [
            ("/pareja", "Publica la pareja del día del grupo."),
        ],
        "examples": "/pareja",
    },
    "Desactivar": {
        "emoji": "🚫",
        "status": "done",
        "desc": "Activa o desactiva comandos específicos dentro de un grupo, sin apagar el resto del bot.",
        "commands": [
            ("/desactivar [comando]", "Apaga ese comando solo en este grupo."),
            ("/activar [comando]", "Lo vuelve a permitir."),
            ("/desactivados", "Lista los comandos apagados del grupo."),
        ],
        "examples": "/desactivar dado\n/activar dado",
    },
    "Limpiar BD": {
        "emoji": "🧽",
        "status": "done",
        "desc": "Borra los registros viejos del grupo: advertencias, actividad, filtros, notas, verificaciones o todo de una vez.",
        "commands": [
            ("/limpiar_bd", "Muestra botones para elegir qué borrar (con confirmación)."),
            ("/limpiar_bd [qué]", "Borra directo: advertencias, stats, filtros, notas, verificaciones, feedback o todo."),
        ],
        "examples": "/limpiar_bd advertencias",
    },
    "Desarrolladores": {
        "emoji": "👨‍💻",
        "status": "done",
        "desc": "Analítica del bot para su equipo: qué grupos lo usan, qué funciones son las más usadas, estado general y anuncios a todos los grupos.",
        "commands": [
            ("/botstatus", "Estado del bot: grupos, usuarios, mensajes, comandos ejecutados y tiempo activo."),
            ("/grupos", "Lista los grupos que están usando el bot, con su número, nombre e ID."),
            ("/uso", "Funciones más usadas y grupos más activos."),
            ("/uso [grupo]", "Desglose de un grupo: por número de /grupos, por ID, por @username o por una parte de su nombre."),
            ("/broadcast [texto]", "Envía un anuncio a todos los grupos del bot."),
            ("/errores", "Últimos errores internos del bot, para depurar sin abrir los logs del servidor."),
            ("/ping", "Latencia del bot con la API de Telegram y con la base de datos."),
        ],
        "examples": "/uso\n/uso soporte\n/broadcast Mañana llega una actualización 🚀",
    },
    "Verificación": {
        "emoji": "✅",
        "status": "done",
        "desc": "Captcha para nuevos miembros: nadie escribe hasta confirmar que es humano. Si no lo hace a tiempo, se expulsa solo.",
        "commands": [
            ("/verificacion on|off", "Activa o desactiva la verificación de nuevos miembros."),
            ("/verificacion tiempo [minutos]", "Cuánto tienen para verificar (por defecto 5 min)."),
        ],
        "examples": "/verificacion on\n/verificacion tiempo 10",
    },
    "Canal Obligatorio": {
        "emoji": "📢",
        "status": "done",
        "desc": "Exige la suscripción a un canal antes de poder interactuar en el grupo. El bot comprueba la suscripción y solo entonces deja escribir.",
        "commands": [
            ("/canal_obligatorio @canal", "Activa la suscripción obligatoria a ese canal (el bot debe ser admin del canal)."),
            ("/canal_obligatorio off", "Desactiva la suscripción obligatoria."),
        ],
        "examples": "/canal_obligatorio @micanal",
    },
    "Filtros": {
        "emoji": "🔍",
        "status": "done",
        "desc": "Respuestas automáticas: cuando alguien escriba la palabra clave, el bot contesta solo. Soportan botones: [Etiqueta](buttonurl://https://enlace)",
        "commands": [
            (
                "/filtro [palabra] [respuesta]",
                "Crea o actualiza un filtro. Si respondes a un mensaje, ese mensaje será la respuesta.",
            ),
            ("/quitar_filtro [palabra]", "Elimina un filtro existente."),
            ("/filtros", "Lista los filtros guardados en este grupo."),
        ],
        "examples": "/filtro hola ¡Hola! ¿Cómo estás?\n/filtro web Visita [la web](buttonurl://https://ejemplo.com)",
    },
    "Federaciones": {
        "emoji": "🏛️",
        "status": "done",
        "desc": "Moderación compartida entre varios grupos: un baneo de la federación vale para todos sus grupos, incluso a los usuarios que acaban de entrar.",
        "commands": [
            ("/crear_federacion [nombre]", "Crea una federación con este grupo como sede (solo admins)."),
            ("/fed_invitar", "En privado: da un código de un solo uso (24 h) para invitar otro grupo."),
            ("/unirse_federacion [código]", "En el grupo invitado: pide unirse. El dueño aprueba con botones y el código se borra."),
            ("/fed_banear [@usuario] [motivo]", "Banea en TODOS los grupos. Cualquier admin con permiso de banear puede usarlo; el motivo es opcional."),
            ("/fed_desbanear [@usuario]", "Le perdona en toda la federación."),
            ("/fed_info", "Datos de la federación. El ID solo se muestra en privado."),
            ("/fed_banlist", "Baneos compartidos (admins de la federación)."),
            ("/salir_federacion", "Saca este grupo de la federación."),
        ],
        "examples": "/crear_federacion Mi Comunidad\n/fed_banear spammer",
    },
    "Fuentes": {
        "emoji": "✒️",
        "status": "soon",
        "desc": "Transformar texto plano en fuentes estilizadas Unicode.",
    },
    "Diversión": {
        "emoji": "🎉",
        "status": "done",
        "desc": "Un montón de interacciones para animar el grupo. Las de GIF eligen uno distinto en cada uso.",
        "commands": [
            (
                "🖼️ Con GIF (uno distinto en cada uso)",
                "/abrazar · /acurrucar · /besar · /besito\n"
                "/acariciar · /cachetear · /cosquillas\n"
                "/dar_comida · /sonrisilla · /nalguear\n"
                "/consolar",
            ),
            (
                "⚡ Acciones de texto",
                "/bailar · /llorar · /morder · /tocar\n"
                "/saludar · /guinar · /sonreir · /feliz\n"
                "/dar_mano · /choca5 · /molestar · /patear\n"
                "/matar · /lanzar · /bonk · /cringe",
            ),
            (
                "🎲 Utilidades",
                "/dado · /moneda · /decidir · /bola8\n"
                "/gritar · /hombros · /voltear",
            ),
        ],
        "examples": "/abrazar @amigo\n/bola8 ¿Voy a aprobar el examen?\n/gritar Llegué al grupo",
    },
    "Grupo": {
        "emoji": "👥",
        "status": "done",
        "desc": "Gestión rápida del grupo: admins y mensajes fijados.",
        "commands": [
            ("/promover [título]", "Promueve a administrador al usuario (responde a su mensaje u indica su @usuario)."),
            ("/degradar", "Le quita el rol de administrador."),
            ("/fijar", "Fija el mensaje al que respondes (silencioso; usa /fijar aviso para avisar)."),
            ("/desfijar", "Quita el mensaje fijado (o el respondido)."),
        ],
        "examples": "/promover Mod\n/fijar",
    },
    "Información": {
        "emoji": "ℹ️",
        "status": "done",
        "desc": "Consulta los datos de un usuario del chat en un segundo.",
        "commands": [
            ("/info", "Muestra ID, usuario, estado en el chat y advertencias. Responde a un mensaje para ver los datos de esa persona."),
        ],
        "examples": "/info",
    },
    # ------------------------- Página 2 -------------------------
    "Idioma": {
        "emoji": "🌐",
        "status": "done",
        "desc": "Cambia el idioma de TODO lo que el bot dice en el grupo (y en tu chat privado). En grupos solo los administradores; en el privado, cada persona elige el suyo.",
        "commands": [
            ("/idioma · /language", "Abre el menú con banderas: toca una y cambia el idioma."),
            ("/idioma [código]", "Cambia el idioma directamente (es, en, pt, fr, de, it, ja, ko, zh, ru, ar, tr)."),
        ],
        "examples": "/language\n/idioma en",
    },
    "Registros": {
        "emoji": "📋",
        "status": "done",
        "desc": "Envía todas las acciones de moderación y eventos del grupo a un canal de Telegram: baneos, advertencias, verificaciones, modo nocturno y más.",
        "commands": [
            ("/registros @canal", "Conecta el canal de registros (el bot debe ser admin del canal)."),
            ("/registros off", "Desactiva los registros."),
        ],
        "examples": "/registros @logs_migrupo",
    },
    "Bloqueos": {
        "emoji": "🔒",
        "status": "done",
        "desc": "Bloquea tipos de contenido en el grupo: enlaces, stickers, reenvíos, botones y más. El bot elimina el mensaje y aplica la sanción que tú configures.",
        "commands": [
            ("/bloquear [tipo]", "Bloquea un tipo de contenido (enlaces, stickers, gifs, fotos, videos, audios, documentos, voz, video_notas, encuestas, reenviados, botones, menciones)."),
            ("/desbloquear [tipo]", "Permite de nuevo ese contenido."),
            ("/bloqueos", "Muestra qué está bloqueado y qué no."),
            ("/bloqueo_accion [acción]", "Qué hacer al atrapar contenido bloqueado: borrar, advertir, silenciar, expulsar o banear."),
        ],
        "examples": "/bloquear enlaces\n/bloquear stickers\n/bloqueo_accion silenciar",
    },
    "Antiflood": {
        "emoji": "🌊",
        "status": "done",
        "desc": "Corta el flood: si alguien manda demasiados mensajes seguidos, recibe la sanción que tú elijas.",
        "commands": [
            ("/antiflood", "Muestra la configuración actual del grupo."),
            ("/antiflood [mensajes] [segundos] [acción]", "Activa el antiflood. Ejemplo: 5 mensajes en 10 segundos."),
            ("/antiflood off", "Desactiva el antiflood."),
        ],
        "examples": "/antiflood 5 10 silenciar\n/antiflood off",
    },
    "Palabras Prohibidas": {
        "emoji": "🚫",
        "status": "done",
        "desc": "Lista negra de palabras: el bot elimina (y sanciona) cualquier mensaje que las contenga.",
        "commands": [
            ("/prohibidas agregar [palabra]", "Añade una palabra o frase a la lista negra."),
            ("/prohibidas quitar [palabra]", "La quita de la lista negra."),
            ("/prohibidas", "Muestra la lista negra del grupo."),
            ("/prohibida_accion [acción]", "Qué hacer con quien la diga: borrar, advertir, silenciar, expulsar o banear."),
        ],
        "examples": "/prohibidas agregar compra ahora\n/prohibida_accion advertir",
    },
    "Sanciones": {
        "emoji": "🔨",
        "status": "done",
        "desc": "Mantén el orden: expulsa, banea o silencia a cualquier usuario, con duración y motivo.",
        "commands": [
            ("/banear [duración] [motivo]", "Banea al usuario y borra sus mensajes recientes. Sin duración es permanente."),
            ("/desbanear", "Permite que el usuario vuelva a entrar al grupo."),
            ("/expulsar [motivo]", "Lo saca del grupo sin bloquearlo."),
            ("/silenciar [duración] [motivo]", "Le quita el permiso de escribir. Sin duración es permanente."),
            ("/quitar_silencio", "Le devuelve el permiso de escribir."),
        ],
        "examples": "/silenciar 1d spam\n/banear 7d publicidad constante",
    },
    "NSFW": {
        "emoji": "🔞",
        "status": "done",
        "desc": "Comandos de reacciones para adultos. Cada grupo decide si los activa.",
        "commands": [
            ("/modo_adulto on|off", "Activa o desactiva los comandos para adultos en este grupo."),
            (
                "🔞 Comandos disponibles",
                "/correrse · /lamer · /coger\n"
                "(alias: /cum · /lick · /fuck)",
            ),
        ],
        "examples": "/modo_adulto on\n/lamer @usuario",
    },
    "Modo Nocturno": {
        "emoji": "🌙",
        "status": "done",
        "desc": "Silencia el grupo automáticamente por horarios (por ejemplo, de noche) y lo reabre solo por la mañana. Se ajusta a tu zona horaria con el desfase UTC.",
        "commands": [
            ("/modo_nocturno [inicio] [fin]", "Define el horario de silencio, p. ej. 23:00 07:00."),
            ("/modo_nocturno [inicio] [fin] [desfase]", "Igual pero con tu desfase UTC (ej. -5 para Latinoamérica)."),
            ("/modo_nocturno off", "Desactiva el modo nocturno y reabre el grupo."),
        ],
        "examples": "/modo_nocturno 23:00 07:00 -5",
    },
    "Notas": {
        "emoji": "📝",
        "status": "done",
        "desc": "Guarda información importante del grupo y recuperala cuando la necesites. Soporta botones: [Etiqueta](buttonurl://https://enlace)",
        "commands": [
            ("/guardar [nombre] [texto]", "Guarda una nota. Si respondes a un mensaje, guarda ese mensaje."),
            ("/nota [nombre]", "Muestra la nota guardada (con sus botones, si tiene)."),
            ("/nota", "Sin nombre: lista todas las notas guardadas del grupo."),
        ],
        "examples": "/guardar horarios Lunes a viernes de 9 a 18\n/guardar web Visita [nuestra web](buttonurl://https://ejemplo.com)",
    },
    "Purgar": {
        "emoji": "🗑️",
        "status": "done",
        "desc": "Borrado masivo de mensajes para dejar el chat limpio en segundos.",
        "commands": [
            ("/limpiar [cantidad]", "Borra los últimos mensajes indicados (máximo 200)."),
            ("/limpiar", "Respondiendo a un mensaje, borra todo desde ese mensaje hasta ahora."),
        ],
        "examples": "/limpiar 20",
    },
    "Citas": {
        "emoji": "💬",
        "status": "done",
        "desc": "Convierte cualquier mensaje en un sticker tipo cita con estilo chat, con avatar, nombre completo y el texto. Cada cita trae los emojis 😂😭😡 con un voto por persona (cambiar de emoji mueve el voto), se publica en respuesta a un mensaje, y todas las citas quedan guardadas en el grupo: en un pack de citas descargable y en un explorador paginado.",
        "commands": [
            ("/q", "Responde a un mensaje y el bot lo convierte en sticker de cita."),
            ("/q [texto]", "Crea una cita con tu propio texto."),
            ("/buscarcita", "Explora todas las citas del grupo (o las de un usuario con @usuario)."),
            ("/packcitas", "Muestra el pack del grupo con todas las citas guardadas."),
        ],
        "examples": "/q\n/buscarcita\n/packcitas",
    },
    "Reportes": {
        "emoji": "🚨",
        "status": "done",
        "desc": "Avisa rápido a los administradores cuando haya un problema en el chat.",
        "commands": [
            ("/reportar", "Responde al mensaje problemático y el bot menciona a todos los administradores."),
        ],
    },
    "Reglas": {
        "emoji": "📜",
        "status": "done",
        "desc": "Las reglas del grupo, siempre a un comando de distancia.",
        "commands": [
            ("/reglas", "Muestra las reglas del grupo."),
            ("/poner_reglas [texto]", "Configura las reglas. También respondiendo a un mensaje."),
            ("/borrar_reglas", "Elimina las reglas guardadas."),
        ],
        "examples": "/poner_reglas 1. Respeto ante todo\n2. Sin spam ni publicidad",
    },
    "Feedback": {
        "emoji": "📨",
        "status": "done",
        "desc": "Envía tus comentarios, sugerencias o errores directamente al equipo del bot sin salir del chat.",
        "commands": [
            ("/feedback [texto]", "Cualquier comentario para el equipo."),
            ("/sugerir [texto]", "Sugiere una función nueva."),
            ("/bug [texto]", "Reporta un error (puedes responder al mensaje del problema)."),
        ],
        "examples": "/bug El comando /q no responde cuando respondo a un sticker",
    },
    # ------------------------- Página 3 -------------------------
    "Stickers": {
        "emoji": "🖼️",
        "status": "done",
        "desc": "Guarda stickers que te gusten (estáticos, animados o de video) en tu carpeta personal RemiX (kang) y compártela con un botón.",
        "commands": [
            ("/kang [emoji]", "Responde a un sticker para guardarlo en tu carpeta RemiX."),
            ("/pack", "Muestra tu carpeta RemiX con todos los stickers guardados."),
        ],
        "examples": "/kang 😎\n/pack",
    },
    "Administradores": {
        "emoji": "🛡️",
        "status": "done",
        "desc": "Mira quién administra el grupo sin salir del chat.",
        "commands": [
            ("/administradores", "Muestra la lista de administradores con su rol y título."),
        ],
    },
    "Traductor": {
        "emoji": "🈶",
        "status": "done",
        "desc": "Traduce textos entre idiomas sin salir del chat (detecta el idioma de origen solo).",
        "commands": [
            ("/traducir [idioma] [texto]", "Traduce el texto al idioma indicado (por defecto, el del grupo)."),
            ("/traducir", "Responde a un mensaje para traducirlo."),
            ("/traducir idiomas", "Lista los idiomas disponibles para traducir."),
        ],
        "examples": "/traducir en Hola, ¿cómo estás?",
    },
    "Estadísticas": {
        "emoji": "📊",
        "status": "done",
        "desc": "Cuenta la actividad del grupo: mensajes, usuarios activos y el top 10 de miembros más participativos.",
        "commands": [
            ("/stats", "Muestra las estadísticas del grupo."),
            ("/stats reset", "Reinicia los contadores (solo admins)."),
        ],
        "examples": "/stats",
    },
    "Verdad o Reto": {
        "emoji": "🎲",
        "status": "done",
        "desc": "Juego para animar el grupo: verdades y retos con bancos de preguntas incluidos.",
        "commands": [
            ("/verdad [usuario]", "Lanza una verdad al usuario (o a alguien al azar)."),
            ("/reto [usuario]", "Lanza un reto al usuario (o a alguien al azar)."),
            ("/verdadoreto [usuario]", "Deja que el usuario elija entre verdad o reto con botones."),
        ],
        "examples": "/verdadoreto @amigo",
    },
    "Mencionar Todos": {
        "emoji": "📣",
        "status": "done",
        "desc": "Publica un anuncio y menciona a los miembros activos del grupo para que a nadie se le pase.",
        "commands": [
            ("/anuncio [texto]", "Anuncio con menciones a los miembros activos (admins)."),
        ],
        "examples": "/anuncio Mañana el grupo cierra a las 22h",
    },
    "Advertencias": {
        "emoji": "⚠️",
        "status": "done",
        "desc": "Sistema de advertencias con contador y sanción automática al llegar al límite.",
        "commands": [
            ("/advertir [motivo]", "Da una advertencia. Al llegar al límite, el usuario es expulsado."),
            ("/perdonar", "Quita una advertencia al usuario."),
            ("/advertencias", "Consulta el contador: el tuyo o el de otro usuario."),
            ("/limite_advertencias [número]", "Cambia el límite de advertencias (por defecto 3)."),
        ],
        "examples": "/advertir lenguaje ofensivo\n/limite_advertencias 5",
    },
    "Bienvenida": {
        "emoji": "👋",
        "status": "done",
        "desc": "Da la bienvenida a los nuevos miembros y despídete de quienes se van.",
        "commands": [
            ("/poner_bienvenida [texto]", "Mensaje al entrar alguien. Variables: {user} {name} {id} {chat} {count}"),
            ("/borrar_bienvenida", "Desactiva el mensaje de bienvenida."),
            ("/poner_despedida [texto]", "Mensaje al salir alguien del grupo."),
            ("/borrar_despedida", "Desactiva el mensaje de despedida."),
        ],
        "examples": "/poner_bienvenida Hola {user}, bienvenido a {chat} 🎉\nSomos {count} miembros",
    },
}

# Páginas del menú de funciones (nombre exacto de los módulos de arriba).
# Páginas del menú de funciones, agrupadas por tipo:
#   1) gestión del grupo  2) seguridad y acceso  3) herramientas  4) diversión
# (NSFW queda al final del todo, según preferencia del propietario).
FUNCTION_PAGES: List[List[str]] = [
    [
        "Comandos de Administración", "Administradores", "Grupo", "Desactivar",
        "Sanciones", "Advertencias", "Purgar", "Reportes", "Reglas",
        "Bienvenida", "Registros", "Conectar", "Mencionar Todos",
    ],
    [
        "Bloqueos", "Antiflood", "Palabras Prohibidas", "Verificación",
        "Canal Obligatorio", "Federaciones", "Modo Nocturno",
    ],
    [
        "Información", "Notas", "Filtros", "Idioma", "Traductor", "Citas",
        "Stickers", "Estadísticas", "Fuentes",
        "Limpiar BD", "Desarrolladores", "Feedback",
    ],
    [
        "Diversión", "Parejas", "Verdad o Reto", "NSFW",
    ],
]

FUNCTION_PAGE_TITLES: List[str] = [
    "🛠️ Gestión del grupo",
    "🛡️ Seguridad y acceso",
    "🧰 Herramientas",
    "🎉 Diversión",
]

FAQ_TEXT = (
    "❓ <b>Preguntas frecuentes</b>\n\n"
    "<b>¿Cómo veo todos los comandos?</b>\n"
    "Toca <b>✨ Ver funciones</b> y abre el módulo "
    "<b>🛠️ Comandos de Administración</b> (es el primero de la lista).\n\n"
    "<b>¿Funciona en privado?</b>\n"
    "En privado te muestro la ayuda completa. En grupo te dejo un acceso directo.\n\n"
    "<b>¿Necesito dar permisos al bot?</b>\n"
    "Sí: sin ser administrador no puede banear, silenciar ni borrar mensajes.\n\n"
    "<b>¿Un baneo sin duración es para siempre?</b>\n"
    "Sí. Usa <code>/banear 1d</code> (o la duración que quieras) para que expire solo, "
    "y <code>/desbanear</code> para quitarlo a mano.\n\n"
    "<b>¿Puedo restringir comandos de este bot?</b>\n"
    "Sí: <code>/desactivar [comando]</code> los apaga en ese grupo y "
    "<code>/activar [comando]</code> los devuelve. <code>/desactivados</code> los lista."
)


def count_modules() -> Tuple[int, int]:
    """(disponibles, próximamente) para mostrar el estado en el inicio."""
    done = sum(1 for mod in MODULES.values() if mod.get("status") == "done")
    return done, len(MODULES) - done


def build_module_text(name: str) -> str:
    """Ficha de un módulo: qué hace, cómo se usa y ejemplos (solo si existe)."""
    mod = MODULES.get(name)
    if not mod:
        return f"📦 <b>{html.escape(name)}</b>\n\nMódulo disponible en el bot."
    if mod.get("action") == "quick_commands":
        return build_quick_commands_text()
    emoji = mod.get("emoji", "📦")
    disponible = mod.get("status") == "done"
    estado = "✅ Disponible" if disponible else "🔜 Próximamente"
    lines = [f"{emoji} <b>{html.escape(name)}</b>", f"<i>{estado}</i>", "", mod["desc"]]
    if disponible:
        commands = mod.get("commands") or []
        if commands:
            lines.append("")
            lines.append("📌 <b>Cómo funciona:</b>")
            for cmd, ayuda in commands:
                if cmd.startswith("/"):
                    lines.append(f"• <code>{cmd}</code>")
                    lines.append(f"   <i>{ayuda}</i>")
                else:
                    lines.append("")
                    lines.append(f"<b>{html.escape(cmd)}</b>")
                    lines.append(f"<i>{ayuda}</i>")
        if mod.get("examples"):
            lines += ["", "💡 <b>Ejemplo:</b>", f"<code>{mod['examples']}</code>"]
    else:
        lines += [
            "",
            "⏳ <i>Este módulo todavía no está en el bot.</i>",
            "¡Llegará pronto! Mientras tanto puedes usar los módulos marcados con ✅.",
        ]
    return "\n".join(lines)


def build_quick_commands_text() -> str:
    """Lista rápida con todos los comandos que ya funcionan de verdad."""
    return (
        "🛠️ <b>Comandos de administración</b>\n"
        "<i>Un comando por línea para que nada se parta en móvil.</i>\n\n"
        "🔨 <b>Moderación</b>\n"
        "<code>/banear</code> <i>banea; sin duración es permanente</i>\n"
        "<code>/desbanear</code> <i>le deja volver a entrar</i>\n"
        "<code>/expulsar</code> <i>lo saca sin bloquearlo</i>\n"
        "<code>/silenciar</code> <i>le quita el habla; sin duración es permanente</i>\n"
        "<code>/quitar_silencio</code> <i>le deja escribir de nuevo</i>\n\n"
        "⚠️ <b>Advertencias</b>\n"
        "<code>/advertir</code> <i>suma una advertencia</i>\n"
        "<code>/perdonar</code> <i>quita una advertencia</i>\n"
        "<code>/advertencias</code> <i>consulta el contador</i>\n"
        "<code>/limite_advertencias</code> <i>cambia el límite (por defecto 3)</i>\n\n"
        "🗑️ <b>Limpieza</b>\n"
        "<code>/limpiar</code> <i>borra los últimos mensajes</i>\n\n"
        "📜 <b>Reglas y bienvenida</b>\n"
        "<code>/reglas</code> <i>muestra las reglas</i>\n"
        "<code>/poner_reglas</code> <i>guarda las reglas</i>\n"
        "<code>/borrar_reglas</code> <i>elimina las reglas</i>\n"
        "<code>/poner_bienvenida</code> <i>mensaje al entrar alguien</i>\n"
        "<code>/borrar_bienvenida</code> <i>desactiva la bienvenida</i>\n"
        "<code>/poner_despedida</code> <i>mensaje al salir alguien</i>\n"
        "<code>/borrar_despedida</code> <i>desactiva la despedida</i>\n\n"
        "📝 <b>Notas y filtros</b>\n"
        "<code>/guardar</code> <i>guarda una nota</i>\n"
        "<code>/nota</code> <i>muestra una nota</i>\n"
        "<code>/filtro</code> <i>respuesta automática por palabra</i>\n"
        "<code>/quitar_filtro</code> <i>elimina un filtro</i>\n"
        "<code>/filtros</code> <i>lista los filtros</i>\n\n"
        "🛡️ <b>Grupo</b>\n"
        "<code>/administradores</code> <i>lista de admins</i>\n\n"
        "🛡️ <b>Protección</b>\n"
        "<code>/bloquear</code> <i>bloquea enlaces, stickers, reenvíos…</i>\n"
        "<code>/desbloquear</code> <i>permite ese contenido de nuevo</i>\n"
        "<code>/bloqueos</code> <i>estado de los bloqueos</i>\n"
        "<code>/antiflood</code> <i>corta el flood de mensajes</i>\n"
        "<code>/prohibidas</code> <i>lista negra de palabras</i>\n\n"
        "✅ <b>Verificación y acceso</b>\n"
        "<code>/verificacion</code> <i>captcha para nuevos miembros</i>\n"
        "<code>/canal_obligatorio</code> <i>exigir un canal para escribir</i>\n\n"
        "🏛️ <b>Federaciones</b>\n"
        "<code>/crear_federacion</code> <i>baneos compartidos entre grupos</i>\n"
        "<code>/fed_banear</code> <i>banea en todos los grupos de la fed</i>\n"
        "<code>/fed_info</code> <i>datos de la federación</i>\n\n"
        "⚙️ <b>Configuración</b>\n"
        "<code>/registros</code> <i>canal de logs del grupo</i>\n"
        "<code>/modo_nocturno</code> <i>silencio automático por la noche</i>\n"
        "<code>/desactivar</code> <i>apaga un comando en el grupo</i>\n"
        "<code>/activar</code> <i>lo vuelve a permitir</i>\n"
        "<code>/idioma</code> <i>español, inglés o portugués</i>\n\n"
        "📊 <b>Extras</b>\n"
        "<code>/q</code> <i>convierte un mensaje en sticker cita</i>\n"
        "<code>/kang</code> <i>guarda un sticker en tu pack</i>\n"
        "<code>/pack</code> <i>enlace a tu pack de stickers</i>\n"
        "<code>/traducir</code> <i>traduce textos al idioma que quieras</i>\n"
        "<code>/stats</code> <i>actividad y top del grupo</i>\n\n"
        "📨 <b>Equipo</b>\n"
        "<code>/feedback</code> <i>comentarios para el equipo</i>\n"
        "<code>/sugerir</code> <i>sugerir funciones nuevas</i>\n"
        "<code>/bug</code> <i>reportar errores</i>\n\n"
        "🎲 <b>Grupo</b>\n"
        "<code>/pareja</code> <i>la pareja del día</i>\n"
        "<code>/verdad</code> · <code>/reto</code> · <code>/verdadoreto</code> <i>juegos</i>\n"
        "<code>/anuncio</code> <i>anuncio mencionando a los activos</i>\n"
        "<code>/conectar</code> <i>panel remoto en privado</i>\n\n"
        "👑 <b>Grupo</b>\n"
        "<code>/promover</code> <i>da admin (responde a su mensaje)</i>\n"
        "<code>/degradar</code> <i>quita el admin</i>\n"
        "<code>/fijar</code> <i>fija el mensaje respondido</i>\n"
        "<code>/desfijar</code> <i>quita el fijado</i>\n"
        "<code>/info</code> <i>datos de un usuario</i>\n\n"
        "🚨 <b>Ayuda</b>\n"
        "<code>/reportar</code> <i>menciona a los administradores</i>\n\n"
        "💡 <b>Truco:</b> responde al mensaje del usuario para aplicar la acción, "
        "o escribe su <code>@usuario</code> o ID.\n"
        "Las duraciones aceptan <code>30m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>."
    )

# ==============================================================================
# 11. MENÚ DE AYUDA (/inicio, /ayuda)
# ==============================================================================

def build_welcome_text(first_name: Optional[str] = None) -> str:
    nombre = html.escape(first_name or "usuario")
    disponibles, proximamente = count_modules()
    return (
        f"✨ <b>¡Hola, {nombre}!</b>\n\n"
        "Soy <b>Remi</b>, tu bot de gestión de grupos 🤖\n"
        "Modero, organizo y mantengo tu grupo en orden.\n\n"
        "📊 <b>Estado del bot</b>\n"
        f"├ ✅ Módulos disponibles: <b>{disponibles}</b>\n"
        f"└ 🔜 En desarrollo: <b>{proximamente}</b>\n\n"
        "Toca <b>Funciones</b> para explorar los módulos: cada uno te muestra "
        "sus comandos y cómo usarlos."
    )

def build_functions_text(first_name: Optional[str] = None, page: int = 0) -> str:
    saludo = (
        f"✨ <b>¡Hola, {html.escape(first_name)}!</b>"
        if first_name
        else "📚 <b>Remi — Centro de funciones</b>"
    )
    titulo = (
        FUNCTION_PAGE_TITLES[page]
        if 0 <= page < len(FUNCTION_PAGE_TITLES)
        else "📚 Funciones"
    )
    return (
        f"{saludo}\n"
        f"<b>{titulo}</b> · <i>Página {page + 1} de {len(FUNCTION_PAGES)}</i>\n\n"
        "Toca un módulo para ver <b>qué hace</b> y <b>cómo se usa</b>.\n\n"
        "✅ <i>Disponible</i>   ·   🔜 <i>Próximamente</i>"
    )

def build_start_keyboard(username: Optional[str] = None) -> InlineKeyboardMarkup:
    bot_user = username or "Its_RemiBot"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "➕ Agregar a un grupo",
                    url=f"https://t.me/{bot_user}?startgroup=true",
                )
            ],
            [
                InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL),
                InlineKeyboardButton("❓ FAQ", callback_data="mod:0:FAQ"),
            ],
            [
                InlineKeyboardButton("✨ Ver funciones", callback_data="funcs:0"),
            ],
        ]
    )

def build_functions_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    total = len(FUNCTION_PAGES)
    page = max(0, min(page, total - 1))
    modules = FUNCTION_PAGES[page]

    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(modules), 3):
        chunk = modules[i : i + 3]
        rows.append(
            [
                InlineKeyboardButton(
                    f"{MODULES.get(mod, {}).get('emoji', '📦')} {mod}",
                    callback_data=f"mod:{page}:{mod}",
                )
                for mod in chunk
            ]
        )

    prev_page = (page - 1) % total
    next_page = (page + 1) % total
    rows.append(
        [
            InlineKeyboardButton("◁", callback_data=f"funcs:{prev_page}"),
            InlineKeyboardButton("Inicio", callback_data="start"),
            InlineKeyboardButton("▷", callback_data=f"funcs:{next_page}"),
        ]
    )
    return InlineKeyboardMarkup(rows)

# ==============================================================================
# 5. HANDLERS DE COMANDOS Y CALLBACKS
# ==============================================================================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    # Deep-link ?start=help: el botón "Abrir ayuda en privado" aterriza aquí.
    if context.args and context.args[0].lower() == "help":
        await cmd_help(update, context)
        return
    # Deep-link ?start=conectar: botón "Abrir panel en privado".
    if context.args and context.args[0].lower() == "conectar":
        await cmd_connect(update, context)
        return

    chat = update.effective_chat
    # En grupo: solo el setup rápido (nada de video ni menús largos).
    if chat and chat.type != ChatType.PRIVATE:
        bot_user = context.bot.username or "Its_RemiBot"
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL)],
                [
                    InlineKeyboardButton(
                        "📖 Abrir ayuda completa",
                        url=f"https://t.me/{bot_user}?start=help",
                    )
                ],
            ]
        )
        await msg.reply_text(
            "👋 ¡Hola! Soy <b>Remi</b> 🤖\n\n"
            "📌 <b>Para configurarme en este grupo:</b>\n"
            "1️⃣ Hazme <b>administrador</b> (borrar mensajes, banear, restringir y fijar)\n"
            "2️⃣ Escribe las reglas: <code>/poner_reglas</code>\n"
            "3️⃣ Da la bienvenida: <code>/poner_bienvenida</code>\n\n"
            "🛡️ Prueba la protección: <code>/bloquear</code> · <code>/antiflood</code> · <code>/prohibidas</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    user = update.effective_user
    caption = build_welcome_text(user.first_name if user else None)
    markup = build_start_keyboard(context.bot.username)

    if WELCOME_VIDEO_PATH and os.path.exists(WELCOME_VIDEO_PATH):
        try:
            with open(WELCOME_VIDEO_PATH, "rb") as video_file:
                await msg.reply_video(
                    video=video_file,
                    filename="welcome.mp4",
                    supports_streaming=True,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            return
        except Exception as exc:
            logger.warning("No se pudo enviar %s como video: %s", WELCOME_VIDEO_PATH, exc)

    if WELCOME_GIF_PATH and os.path.exists(WELCOME_GIF_PATH):
        try:
            with open(WELCOME_GIF_PATH, "rb") as gif_file:
                await msg.reply_animation(
                    animation=gif_file,
                    filename="welcome.gif",
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            return
        except Exception as exc:
            logger.warning("No se pudo enviar %s como animación: %s", WELCOME_GIF_PATH, exc)

    await msg.reply_text(
        caption,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    if chat and chat.type != ChatType.PRIVATE and context.bot.username:
        url = f"https://t.me/{context.bot.username}?start=help"
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Abrir ayuda en privado", url=url)]]
        )
        await update.effective_message.reply_text(
            "Te redirijo al privado con todos los módulos de ayuda.",
            reply_markup=kb,
        )
        return

    await update.effective_message.reply_text(
        build_functions_text(user.first_name if user else None, page=0),
        parse_mode=ParseMode.HTML,
        reply_markup=build_functions_keyboard(0),
    )

async def _update_menu_message(
    query, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    msg = query.message
    has_media = bool(msg and (msg.animation or msg.video or msg.document or msg.photo))
    try:
        if has_media:
            await query.edit_message_caption(
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        else:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return
        logger.warning("Error editando mensaje de menú: %s", exc)
        if msg:
            await msg.reply_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Router de callbacks: delega en cada módulo según el prefijo del botón."""
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    user = query.from_user
    try:
        # Botones con lógica propia: se delegan en su módulo.
        if data.startswith("lang:"):
            await _handle_lang_callback(query, data)
            return
        if data.startswith("qr:"):
            await _handle_quote_reaction(query, data)
            return
        if data.startswith("qv:"):
            await _handle_quote_view(query, data)
            return
        if data.startswith("qb:"):
            await _handle_quote_browse(query, data)
            return
        if data.startswith("fedjoin:"):
            await _handle_fed_join_callback(query, data)
            return
        if data.startswith("con:"):
            await _handle_connect_callback(query, data, context)
            return
        if data.startswith("ca:"):
            await _handle_connect_action(query, data, context)
            return
        if data.startswith("bd:"):
            await _handle_clean_db_callback(query, data, context)
            return
        if data.startswith("vt:"):
            await _handle_truth_dare(query, data, context)
            return
        if data.startswith("v:"):
            await handle_verify_callback(query, data, context)
            return

        # Menú de ayuda (/inicio y /ayuda).
        if data == "start":
            await query.answer()
            await _update_menu_message(
                query,
                build_welcome_text(user.first_name if user else None),
                reply_markup=build_start_keyboard(
                    context.bot.username if context else None
                ),
            )
        elif data == "comandos":
            await query.answer()
            await _update_menu_message(
                query,
                build_quick_commands_text(),
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅ Volver al inicio", callback_data="start")]]
                ),
            )
        elif data.startswith("funcs:"):
            page = int(data.split(":", 1)[1])
            await query.answer()
            await _update_menu_message(
                query,
                build_functions_text(user.first_name if user else None, page=page),
                reply_markup=build_functions_keyboard(page),
            )
        elif data.startswith("mod:"):
            _, page_str, mod_name = data.split(":", 2)
            page = int(page_str)
            await query.answer()
            if mod_name == "FAQ":
                text = FAQ_TEXT
                back_data = "start"
                back_label = "⬅ Volver al inicio"
            else:
                text = build_module_text(mod_name)
                back_data = f"funcs:{page}"
                back_label = "⬅ Volver a funciones"
            back_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(back_label, callback_data=back_data)]]
            )
            await _update_menu_message(
                query,
                text,
                reply_markup=back_kb,
            )
        else:
            await query.answer()
    except Exception as exc:
        logger.exception("Error en on_callback (%s): %s", data, exc)
        try:
            await query.answer("No se pudo actualizar el menú", show_alert=False)
        except Exception:
            pass

# ==============================================================================
# 12. SANCIONES (BAN / KICK / MUTE / WARN / PURGE / REPORT)
# ==============================================================================

USAGE_TARGET = (
    "👤 <b>Uso:</b> responde al mensaje del usuario o indica "
    "<code>@usuario</code> / <b>ID</b>.\n"
    "Ejemplos: <code>/banear</code>, <code>/silenciar 1d spam</code>, "
    "<code>/expulsar @usuario motivo</code>"
)


async def resolve_mod_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[Optional[int], Optional[str], List[str]]:
    """Devuelve (user_id, nombre, args_restantes) desde la respuesta o @usuario / ID."""
    msg = update.effective_message
    args = list(context.args or [])
    if msg.reply_to_message and msg.reply_to_message.from_user:
        user = msg.reply_to_message.from_user
        return user.id, (user.first_name or user.username or str(user.id)), args
    if not args:
        return None, None, args
    ref, rest = args[0], args[1:]
    if ref.lstrip("-").isdigit():
        return int(ref), ref, rest
    try:
        info = await context.bot.get_chat(ref.lstrip("@"))
    except TelegramError:
        return None, None, args
    if info.type != ChatType.PRIVATE:
        return None, None, args
    return info.id, (info.first_name or info.username or ref), rest


async def _moderate(
    update: Update, context: ContextTypes.DEFAULT_TYPE, action: str
) -> None:
    """Núcleo común de ban / kick / mute y sus contrarios."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return

    target_id, target_name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(msg, USAGE_TARGET)
        return
    if target_id == context.bot.id:
        await msg.reply_text("🙃 No puedo aplicarme esa sanción a mí mismo.")
        return
    if action in ("ban", "kick", "mute") and await is_admin_member(chat, target_id):
        await msg.reply_text("⛔ Ese usuario es administrador; no puedo sancionarlo.")
        return

    duration, reason = split_duration_and_reason(rest)
    until = build_until_date(duration)
    dur_txt = t(chat.id, "dur_for", dur=format_duration(duration)) if duration else ""
    motivo_txt = t(chat.id, "reason_line", reason=html.escape(reason)) if reason else ""
    name = html.escape(target_name)

    try:
        if action == "ban":
            await chat.ban_member(target_id, revoke_messages=True, until_date=until)
            text = t(chat.id, "banned", name=name, dur=dur_txt, reason=motivo_txt)
        elif action == "unban":
            await chat.unban_member(target_id, only_if_banned=True)
            text = t(chat.id, "unbanned", name=name)
        elif action == "kick":
            await chat.ban_member(target_id)
            await chat.unban_member(target_id, only_if_banned=True)
            text = t(chat.id, "kicked", name=name, reason=motivo_txt)
        elif action == "mute":
            await chat.restrict_member(
                target_id, permissions=MUTE_PERMISSIONS, until_date=until
            )
            text = t(chat.id, "muted", name=name, dur=dur_txt, reason=motivo_txt)
        else:  # unmute
            await chat.restrict_member(target_id, permissions=UNMUTE_PERMISSIONS)
            text = t(chat.id, "unmuted", name=name)
    except Forbidden:
        await msg.reply_text(
            "No tengo permisos para eso. Necesito ser administrador con permiso "
            "de banear o restringir miembros."
        )
        return
    except BadRequest as exc:
        await reply_html(msg, f"No pude completar la acción: <i>{html.escape(str(exc))}</i>")
        return

    await reply_html(msg, text)
    logger.info(
        "%s aplicado a %s en el chat %s por %s",
        action,
        target_id,
        chat.id,
        update.effective_user.id if update.effective_user else "?",
    )


@admin_only
async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _moderate(update, context, "ban")


@admin_only
async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _moderate(update, context, "unban")


@admin_only
async def cmd_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _moderate(update, context, "kick")


@admin_only
async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _moderate(update, context, "mute")


@admin_only
async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _moderate(update, context, "unmute")


@admin_only
async def cmd_unwarn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    target_id, target_name, _ = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(msg, USAGE_TARGET)
        return
    row = db.fetchone(
        "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
        (chat.id, target_id),
    )
    current = int(row["count"]) if row else 0
    new_count = max(0, current - 1)
    if new_count == 0:
        db.execute(
            "DELETE FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, target_id),
        )
    else:
        db.execute(
            "UPDATE warns SET count = %s WHERE chat_id = %s AND user_id = %s",
            (new_count, chat.id, target_id),
        )
    await reply_html(
        msg,
        f"✅ Advertencia retirada a <b>{html.escape(target_name)}</b>: "
        f"ahora tiene <b>{new_count}</b>.",
    )


async def cmd_warns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cualquiera puede consultar su propio contador de advertencias."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    target_id, target_name, _ = await resolve_mod_target(update, context)
    if target_id is None:
        target_id, target_name = user.id, (user.first_name or str(user.id))
    row = db.fetchone(
        "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
        (chat.id, target_id),
    )
    count = int(row["count"]) if row else 0
    limit = int(ensure_chat(chat.id).get("warn_limit") or 3)
    await reply_html(
        msg,
        f"⚠️ <b>{html.escape(target_name)}</b> tiene "
        f"<b>{count}/{limit}</b> advertencias.",
    )


@admin_only
async def cmd_warnlimit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if not context.args or not context.args[0].isdigit():
        limit = int(ensure_chat(chat.id).get("warn_limit") or 3)
        await msg.reply_text(f"Límite actual: <b>{limit}</b>. Uso: <code>/limite_advertencias 5</code>", parse_mode=ParseMode.HTML)
        return
    new_limit = max(1, min(int(context.args[0]), 20))
    set_chat_setting(chat.id, warn_limit=new_limit)
    await msg.reply_text(f"✅ Nuevo límite de advertencias: <b>{new_limit}</b>.", parse_mode=ParseMode.HTML)


@admin_only
async def cmd_purge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Borra mensajes: /limpiar 10 (los últimos 10) o responde con /limpiar."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if msg.reply_to_message:
        start = msg.reply_to_message.message_id
    elif context.args and context.args[0].isdigit():
        start = msg.message_id - max(1, min(int(context.args[0]), 200))
    else:
        await reply_html(
            msg,
            "🧹 Uso: <code>/limpiar 10</code> o responde a un mensaje con "
            "<code>/limpiar</code> para borrar desde ahí.",
        )
        return

    ids = list(range(start, msg.message_id + 1))
    deleted = 0
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        try:
            await chat.delete_messages(chunk)
            deleted += len(chunk)
        except BadRequest as exc:
            logger.warning("Fallo lote de %s mensajes (%s); reintentando uno a uno", len(chunk), exc)
            for mid in chunk:
                try:
                    await context.bot.delete_message(chat.id, mid)
                    deleted += 1
                except TelegramError:
                    pass
    await msg.reply_text(f"🧹 Se eliminaron <b>{deleted}</b> mensajes.", parse_mode=ParseMode.HTML)


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if not msg.reply_to_message:
        await reply_html(
            msg,
            "🚨 Responde al mensaje que quieres reportar con <code>/reportar</code>.",
        )
        return
    try:
        admins = await chat.get_administrators()
    except TelegramError:
        admins = ()
    mentions = " ".join(
        f'<a href="tg://user?id={admin.user.id}">'
        f'{html.escape(admin.user.first_name or admin.user.username or str(admin.user.id))}</a>'
        for admin in admins
        if not admin.user.is_bot
    )
    await msg.reply_text(
        f"🚨 <b>Reporte a administradores</b>\n{mentions or '(sin administradores disponibles)'}",
        parse_mode=ParseMode.HTML,
        reply_to_message_id=msg.reply_to_message.message_id,
    )

@admin_only
async def cmd_warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if is_command_disabled(chat.id, "warn"):
        return

    target_id, target_name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(msg, USAGE_TARGET)
        return
    if target_id == context.bot.id or await is_admin_member(chat, target_id):
        await msg.reply_text("⛔ No puedo advertir a un administrador ni a mí mismo.")
        return

    reason = " ".join(rest).strip()
    text = await apply_warn(chat, target_id, target_name, reason)
    await reply_html(msg, text)


async def apply_warn(chat, user_id: int, name: str, reason: str) -> str:
    """Suma una advertencia (manual o automática) y expulsa si se pasa del límite."""
    settings = ensure_chat(chat.id)
    limit = int(settings.get("warn_limit") or 3)
    row = db.fetchone(
        "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
        (chat.id, user_id),
    )
    new_count = (int(row["count"]) if row else 0) + 1
    db.execute(
        """
        INSERT INTO warns (chat_id, user_id, count) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, user_id) DO UPDATE SET count = EXCLUDED.count
        """,
        (chat.id, user_id, new_count),
    )
    motivo = t(chat.id, "reason_line", reason=html.escape(reason)) if reason else ""
    if new_count >= limit:
        db.execute(
            "DELETE FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, user_id),
        )
        try:
            await chat.ban_member(user_id)
            await chat.unban_member(user_id, only_if_banned=True)
        except (BadRequest, Forbidden) as exc:
            return t(chat.id, "warn_kick_error", error=html.escape(str(exc)))
        return t(
            chat.id,
            "warn_limit_reached",
            name=html.escape(name),
            count=new_count,
            limit=limit,
            reason=motivo,
        )
    return t(
        chat.id,
        "warn_count",
        name=html.escape(name),
        count=new_count,
        limit=limit,
        reason=motivo,
    )

# ==============================================================================
# 12. ANTISPAM: BLOQUEOS, ANTIFLOOD Y PALABRAS PROHIBIDAS
# ==============================================================================

# ==============================================================================
# 5. ANTISPAM: BLOQUEOS, ANTIFLOOD Y PALABRAS PROHIBIDAS
#    (estilo Rose / GroupHelpBot: cada grupo decide qué bloquea y cómo sanciona)
# ==============================================================================

# Tipos de contenido que se pueden bloquear por grupo.
LOCK_TYPES: Dict[str, str] = {
    "enlaces": "🔗 Enlaces",
    "menciones": "📣 Menciones (@usuario)",
    "stickers": "🖼️ Stickers",
    "gifs": "🎞️ GIFs",
    "fotos": "📷 Fotos",
    "videos": "🎬 Videos",
    "audios": "🎧 Audios",
    "documentos": "📎 Documentos",
    "voz": "🎤 Notas de voz",
    "video_notas": "📹 Videos circulares",
    "encuestas": "📊 Encuestas",
    "reenviados": "➡️ Mensajes reenviados",
    "botones": "🔘 Botones en línea",
}

# Alias en inglés / variantes para no fallar al escribir el tipo.
LOCK_ALIASES: Dict[str, str] = {
    "link": "enlaces", "links": "enlaces", "url": "enlaces", "urls": "enlaces",
    "mention": "menciones", "mentions": "menciones", "mencion": "menciones",
    "sticker": "stickers", "gif": "gifs",
    "photo": "fotos", "foto": "fotos", "image": "fotos", "imagen": "fotos",
    "video": "videos", "audio": "audios",
    "document": "documentos", "documents": "documentos", "doc": "documentos",
    "voice": "voz", "vn": "voz",
    "videonote": "video_notas", "video_notes": "video_notas", "circulares": "video_notas",
    "poll": "encuestas", "polls": "encuestas", "encuesta": "encuestas",
    "forward": "reenviados", "forwards": "reenviados", "reenvio": "reenviados",
    "button": "botones", "buttons": "botones", "boton": "botones",
}

PUNISH_ACTIONS: Tuple[str, ...] = ("borrar", "advertir", "silenciar", "expulsar", "banear")

_locks_cache: Dict[int, set] = {}
_blacklist_cache: Dict[int, List[str]] = {}
_flood_state: Dict[Tuple[int, int], List[float]] = {}
_admin_cache: Dict[int, Tuple[float, set]] = {}
ADMIN_CACHE_TTL = 300  # segundos: la lista de admins se reconsulta cada 5 min
ANON_ADMIN_ID = 1087968824  # GroupAnonymousBot (admin anónimo)


def invalidate_locks(chat_id: int) -> None:
    _locks_cache.pop(chat_id, None)


def invalidate_blacklist(chat_id: int) -> None:
    _blacklist_cache.pop(chat_id, None)


def get_locks(chat_id: int) -> set:
    if chat_id not in _locks_cache:
        rows = db.fetchall("SELECT lock_type FROM locks WHERE chat_id = %s", (chat_id,))
        _locks_cache[chat_id] = {row["lock_type"] for row in rows}
    return _locks_cache[chat_id]


def get_blacklist(chat_id: int) -> List[str]:
    if chat_id not in _blacklist_cache:
        rows = db.fetchall("SELECT word FROM blacklist WHERE chat_id = %s", (chat_id,))
        _blacklist_cache[chat_id] = [row["word"] for row in rows]
    return _blacklist_cache[chat_id]


def resolve_lock_type(raw: str) -> Optional[str]:
    key = (raw or "").strip().lower()
    key = LOCK_ALIASES.get(key, key)
    return key if key in LOCK_TYPES else None


def build_locks_text(chat_id: int) -> str:
    active = get_locks(chat_id)
    lines = ["🔒 <b>Bloqueos del grupo</b>", ""]
    for key, label in LOCK_TYPES.items():
        mark = "✅" if key in active else "⬜"
        lines.append(f"{mark} {label}")
    lines += [
        "",
        "<code>/bloquear [tipo]</code> · <code>/desbloquear [tipo]</code>",
    ]
    return "\n".join(lines)


LOCK_USAGE = (
    "🔒 <b>Bloqueos</b>\n"
    "<code>/bloquear [tipo]</code> <i>bloquea un tipo de contenido</i>\n"
    "<code>/desbloquear [tipo]</code> <i>permite ese contenido otra vez</i>\n"
    "<code>/bloqueos</code> <i>lista el estado de todos los bloqueos</i>\n"
    "<code>/bloqueo_accion borrar|advertir|silenciar|expulsar|banear</code> "
    "<i>qué hacer al atrapar algo</i>\n\n"
    "📌 <b>Tipos:</b> "
    + ", ".join(f"<code>{t}</code>" for t in LOCK_TYPES)
)


async def cached_admin_ids(chat) -> set:
    """IDs de admins con caché de 5 min: sin esto, cada mensaje costaría una llamada a la API."""
    now = time.time()
    entry = _admin_cache.get(chat.id)
    if entry and now - entry[0] < ADMIN_CACHE_TTL:
        return entry[1]
    try:
        admins = await chat.get_chat_administrators()
        ids = {a.user.id for a in admins} | SUDO_USERS
    except TelegramError:
        ids = set(SUDO_USERS)
    _admin_cache[chat.id] = (now, ids)
    return ids


def detect_locks(msg) -> List[str]:
    """Devuelve qué tipos de contenido bloqueable trae el mensaje."""
    hits: List[str] = []

    def hit(kind: str) -> None:
        if kind not in hits:
            hits.append(kind)

    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    text = msg.text or msg.caption or ""
    if any(e.type in ("url", "text_link") for e in entities) or re.search(
        r"(https?://|www\.|t\.me/|telegram\.me/)", text, re.IGNORECASE
    ):
        hit("enlaces")
    if any(e.type == "mention" for e in entities):
        hit("menciones")
    if msg.sticker:
        hit("stickers")
    if msg.animation:
        hit("gifs")
    if msg.photo:
        hit("fotos")
    if msg.video:
        hit("videos")
    if msg.audio:
        hit("audios")
    if msg.document and not msg.animation:
        hit("documentos")
    if msg.voice:
        hit("voz")
    if msg.video_note:
        hit("video_notas")
    if msg.poll:
        hit("encuestas")
    if any(
        getattr(msg, attr, None)
        for attr in ("forward_origin", "forward_from", "forward_from_chat", "forward_date")
    ):
        hit("reenviados")
    if msg.reply_markup and getattr(msg.reply_markup, "inline_keyboard", None):
        hit("botones")
    return hits


async def _send_html(chat, text: str):
    try:
        return await chat.send_message(text, parse_mode=ParseMode.HTML)
    except BadRequest:
        return await chat.send_message(text)


async def _autodelete(msg, delay: int = 8) -> None:
    """Borra el aviso del bot pasado un rato para no llenar el chat."""
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass


async def _spam_punish(chat, user, action: str, reason: str) -> None:
    """Sanciona una infracción automática y deja un aviso breve (que se borra solo)."""
    name = user.first_name or user.username or str(user.id)
    action = (action or "borrar").strip().lower()
    try:
        if action == "advertir":
            text = await apply_warn(chat, user.id, name, reason)
        elif action == "silenciar":
            await chat.restrict_member(
                user.id,
                permissions=MUTE_PERMISSIONS,
                until_date=build_until_date(timedelta(minutes=10)),
            )
            text = t(
                chat.id, "spam_muted", name=html.escape(name), reason=html.escape(reason)
            )
        elif action == "expulsar":
            await chat.ban_member(user.id)
            await chat.unban_member(user.id, only_if_banned=True)
            text = t(
                chat.id, "spam_kicked", name=html.escape(name), reason=html.escape(reason)
            )
        elif action == "banear":
            await chat.ban_member(user.id, revoke_messages=True)
            text = t(
                chat.id, "spam_banned", name=html.escape(name), reason=html.escape(reason)
            )
        else:  # borrar (por defecto)
            text = t(chat.id, "spam_removed", reason=html.escape(reason))
    except (BadRequest, Forbidden) as exc:
        logger.warning("No pude sancionar (%s) en %s: %s", action, chat.id, exc)
        text = t(chat.id, "punish_error", error=html.escape(str(exc)))
    notice = await _send_html(chat, text)
    asyncio.create_task(_autodelete(notice, 8))


async def on_antispam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pasa todos los mensajes por antiflood, lista negra y bloqueos (grupo -1)."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        return
    if user.is_bot or user.id == ANON_ADMIN_ID:
        return
    bump_stats(chat.id, user.id)
    remember_chat_title(chat.id, chat.title or "")
    remember_message(msg, user)
    if user.id in SUDO_USERS or user.id in await cached_admin_ids(chat):
        return

    # Si alguien baneado por la federación seguía dentro, se aplica al hablar.
    if await _fed_hot_check(update, context):
        return

    settings = ensure_chat(chat.id)

    # --- Antiflood: demasiados mensajes en poco tiempo ---
    flood_limit = int(settings.get("flood_limit") or 0)
    if flood_limit > 0:
        window = max(2, int(settings.get("flood_window") or 10))
        key = (chat.id, user.id)
        now = time.time()
        stamps = [t for t in _flood_state.get(key, []) if now - t < window]
        stamps.append(now)
        if len(stamps) > flood_limit:
            _flood_state.pop(key, None)
            await _spam_punish(
                chat,
                user,
                settings.get("flood_action") or "silenciar",
                f"flood: más de {flood_limit} mensajes en {window}s",
            )
            return
        _flood_state[key] = stamps

    # --- Lista negra de palabras ---
    text = (msg.text or msg.caption or "").lower()
    if text:
        for word in get_blacklist(chat.id):
            if filter_matches(word, text):
                try:
                    await msg.delete()
                except TelegramError:
                    pass
                await _spam_punish(
                    chat,
                    user,
                    settings.get("blacklist_action") or "advertir",
                    f"palabra prohibida: {word}",
                )
                return

    # --- Bloqueos de contenido ---
    locks = get_locks(chat.id)
    if locks:
        hits = [t for t in detect_locks(msg) if t in locks]
        if hits:
            try:
                await msg.delete()
            except TelegramError:
                pass
            labels = ", ".join(LOCK_TYPES.get(t, t) for t in hits)
            await _spam_punish(
                chat,
                user,
                settings.get("lock_action") or "borrar",
                f"contenido bloqueado: {labels}",
            )


@admin_only
async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/bloquear [tipo] — sin tipo, lista el estado de los bloqueos."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("🔒 Este comando funciona solo en grupos.")
        return
    args = context.args or []
    if not args:
        await _send_html(chat, build_locks_text(chat.id))
        return
    tipo = resolve_lock_type(args[0])
    if not tipo:
        await _send_html(chat, LOCK_USAGE)
        return
    db.execute(
        "INSERT INTO locks (chat_id, lock_type) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (chat.id, tipo),
    )
    invalidate_locks(chat.id)
    await _send_html(chat, f"🔒 Bloqueado: {LOCK_TYPES[tipo]}.")


@admin_only
async def cmd_unlock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("🔒 Este comando funciona solo en grupos.")
        return
    args = context.args or []
    if not args:
        await _send_html(chat, LOCK_USAGE)
        return
    tipo = resolve_lock_type(args[0])
    if not tipo:
        await _send_html(chat, LOCK_USAGE)
        return
    db.execute(
        "DELETE FROM locks WHERE chat_id = %s AND lock_type = %s", (chat.id, tipo)
    )
    invalidate_locks(chat.id)
    await _send_html(chat, f"🔓 Desbloqueado: {LOCK_TYPES[tipo]}.")


@admin_only
async def cmd_lock_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args or args[0].lower() not in PUNISH_ACTIONS:
        await _send_html(
            chat,
            "⚙️ <b>Uso:</b> <code>/bloqueo_accion "
            + "|".join(PUNISH_ACTIONS)
            + "</code>\n<i>Define qué hace el bot al atrapar contenido bloqueado.</i>",
        )
        return
    action = args[0].lower()
    set_chat_setting(chat.id, lock_action=action)
    await _send_html(chat, f"⚙️ Al bloquear contenido ahora voy a: <b>{action}</b>.")


@admin_only
async def cmd_antiflood(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/antiflood [mensajes] [segundos] [accion] | /antiflood off"""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    settings = ensure_chat(chat.id)
    args = context.args or []
    if not args:
        limit = int(settings.get("flood_limit") or 0)
        if limit <= 0:
            await _send_html(
                chat,
                "🚫 <b>Antiflood desactivado.</b>\n"
                "<code>/antiflood [mensajes] [segundos] [accion]</code> para activarlo.\n"
                "Ejemplo: <code>/antiflood 5 10 silenciar</code>",
            )
            return
        await _send_html(
            chat,
            "🌊 <b>Antiflood activo</b>\n"
            f"• Límite: <b>{limit}</b> mensajes\n"
            f"• Ventana: <b>{settings.get('flood_window') or 10}</b> segundos\n"
            f"• Acción: <b>{html.escape(str(settings.get('flood_action') or 'silenciar'))}</b>\n\n"
            "<code>/antiflood off</code> para desactivarlo.",
        )
        return
    if args[0].lower() in ("off", "desactivar", "0"):
        set_chat_setting(chat.id, flood_limit=0)
        await _send_html(chat, "🚫 Antiflood desactivado.")
        return
    if not args[0].isdigit():
        await _send_html(
            chat,
            "🌊 <b>Uso:</b> <code>/antiflood [mensajes] [segundos] [accion]</code>\n"
            f"Acciones: {', '.join(PUNISH_ACTIONS)}\n"
            "Ejemplo: <code>/antiflood 5 10 silenciar</code>",
        )
        return
    limit = max(2, int(args[0]))
    rest = list(args[1:])
    window = 10
    if rest and rest[0].isdigit():
        window = max(2, min(3600, int(rest.pop(0))))
    action = "silenciar"
    if rest:
        action = rest[0].lower()
        if action not in PUNISH_ACTIONS:
            await _send_html(chat, f"⚙️ Acción no válida. Usa: {', '.join(PUNISH_ACTIONS)}")
            return
    set_chat_setting(
        chat.id, flood_limit=limit, flood_window=window, flood_action=action
    )
    await _send_html(
        chat,
        f"🌊 <b>Antiflood activo:</b> quien mande más de <b>{limit}</b> mensajes "
        f"en <b>{window}s</b> será <b>{action}</b>.",
    )


@admin_only
async def cmd_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/prohibidas [agregar|quitar] [palabra] — sin subcomando, lista."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = list(context.args or [])
    usage = (
        "🚫 <b>Lista negra</b>\n"
        "<code>/prohibidas agregar [palabra o frase]</code>\n"
        "<code>/prohibidas quitar [palabra o frase]</code>\n"
        "<code>/prohibidas</code> <i>muestra la lista</i>\n"
        "<code>/prohibida_accion borrar|advertir|silenciar|expulsar|banear</code>"
    )
    if not args:
        words = get_blacklist(chat.id)
        if not words:
            await _send_html(chat, usage)
            return
        lines = ["🚫 <b>Palabras prohibidas</b>", ""] + [
            f"• <code>{html.escape(w)}</code>" for w in words
        ]
        await _send_html(chat, "\n".join(lines))
        return
    sub = args[0].lower()
    word = " ".join(args[1:]).strip().lower()
    if sub in ("agregar", "añadir", "add", "poner"):
        if not word:
            await _send_html(chat, usage)
            return
        db.execute(
            "INSERT INTO blacklist (chat_id, word) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (chat.id, word),
        )
        invalidate_blacklist(chat.id)
        await _send_html(
            chat, f"🚫 Palabra prohibida añadida: <code>{html.escape(word)}</code>"
        )
    elif sub in ("quitar", "del", "remove", "borrar", "eliminar"):
        if not word:
            await _send_html(chat, usage)
            return
        db.execute(
            "DELETE FROM blacklist WHERE chat_id = %s AND word = %s", (chat.id, word)
        )
        invalidate_blacklist(chat.id)
        await _send_html(
            chat, f"✅ Palabra quitada de la lista negra: <code>{html.escape(word)}</code>"
        )
    else:
        await _send_html(chat, usage)


@admin_only
async def cmd_blacklist_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args or args[0].lower() not in PUNISH_ACTIONS:
        await _send_html(
            chat,
            "⚙️ <b>Uso:</b> <code>/prohibida_accion "
            + "|".join(PUNISH_ACTIONS)
            + "</code>",
        )
        return
    action = args[0].lower()
    set_chat_setting(chat.id, blacklist_action=action)
    await _send_html(chat, f"⚙️ Quien diga una palabra prohibida será: <b>{action}</b>.")


def _cleanup_rate_states() -> None:
    now_wall = time.time()
    for key in list(_flood_state.keys()):
        stamps = [t for t in _flood_state[key] if now_wall - t < 3600]
        if stamps:
            _flood_state[key] = stamps
        else:
            _flood_state.pop(key, None)
    now_mono = time.monotonic()
    for key in list(_action_cooldown.keys()):
        if now_mono - _action_cooldown[key] >= ACTION_COOLDOWN_SECONDS:
            _action_cooldown.pop(key, None)

# ==============================================================================
# 13. NOTAS Y FILTROS
# ==============================================================================

def _extract_named_payload(msg, args: List[str]) -> Tuple[Optional[str], str]:
    """Extrae (clave, contenido) conservando espacios y saltos de línea, o desde el mensaje respondido."""
    if not args:
        return None, ""
    key = args[0].lower()
    source = msg.text or msg.caption or ""
    match = re.match(r"^/\S+\s+\S+(?:[ \t]+|\r?\n)([\s\S]+)$", source)
    if match:
        return key, match.group(1)
    if msg.reply_to_message:
        replied_text = (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()
        if replied_text:
            return key, replied_text
    return key, ""


@admin_only
async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    name, content = _extract_named_payload(msg, list(context.args or []))
    if not name or not content:
        await msg.reply_text(
            "📝 Uso: <code>/guardar [nombre] [contenido]</code> (o responde a un mensaje).",
            parse_mode=ParseMode.HTML,
        )
        return
    db.execute(
        """
        INSERT INTO notes (chat_id, name, content) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, name) DO UPDATE SET content = EXCLUDED.content
        """,
        (chat.id, name, content),
    )
    await msg.reply_text(f"📝 Nota <code>{html.escape(name)}</code> guardada.", parse_mode=ParseMode.HTML)

async def cmd_get(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    if not context.args:
        # Sin nombre: lista todas las notas del grupo (fácil de recordar).
        rows = db.fetchall(
            "SELECT name FROM notes WHERE chat_id = %s ORDER BY name", (chat.id,)
        )
        if not rows:
            await msg.reply_text(
                "📝 Este grupo aún no tiene notas. Guarda una con "
                "<code>/guardar [nombre] [contenido]</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        nombres = ", ".join(f"<code>{html.escape(str(r['name']))}</code>" for r in rows)
        await msg.reply_text(
            f"📝 <b>Notas guardadas</b> ({len(rows)}):\n{nombres}\n\n"
            "Usa <code>/nota [nombre]</code> para ver una.",
            parse_mode=ParseMode.HTML,
        )
        return
    name = context.args[0].lower()
    row = db.fetchone(
        "SELECT content FROM notes WHERE chat_id = %s AND name = %s",
        (chat.id, name),
    )
    if not row:
        await msg.reply_text("Esa nota no existe en este chat.")
        return
    await send_rich(msg, row["content"])

@admin_only
async def cmd_filter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    keyword, reply = _extract_named_payload(msg, list(context.args or []))
    if not keyword or not reply:
        await msg.reply_text(
            "🔍 Uso: <code>/filtro [palabra] [respuesta]</code> (o responde a un mensaje).",
            parse_mode=ParseMode.HTML,
        )
        return
    db.execute(
        """
        INSERT INTO filters (chat_id, keyword, reply) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, keyword) DO UPDATE SET reply = EXCLUDED.reply
        """,
        (chat.id, keyword, reply),
    )
    invalidate_filters(chat.id)
    await msg.reply_text(f"✅ Filtro <code>{html.escape(keyword)}</code> guardado.", parse_mode=ParseMode.HTML)


@admin_only
async def cmd_unfilter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not context.args:
        await msg.reply_text(
            "🔍 Uso: <code>/quitar_filtro [palabra]</code>", parse_mode=ParseMode.HTML
        )
        return
    keyword = context.args[0].lower()
    db.execute(
        "DELETE FROM filters WHERE chat_id = %s AND keyword = %s",
        (chat.id, keyword),
    )
    invalidate_filters(chat.id)
    await msg.reply_text(
        f"🗑️ Filtro <code>{html.escape(keyword)}</code> eliminado.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_listfilters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    filtros = sorted(get_filters(chat.id))
    if not filtros:
        await msg.reply_text("🔍 Este grupo no tiene filtros guardados.")
        return
    lista = "\n".join(f"• <code>{html.escape(k)}</code>" for k in filtros)
    await reply_html(
        msg,
        f"🔍 <b>Filtros de este grupo</b> ({len(filtros)})\n{lista}\n\n"
        "Quita uno con <code>/quitar_filtro [palabra]</code>.",
    )


async def cmd_get_file_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando temporal para extraer el file_id de un GIF o animación."""
    msg = update.effective_message
    if not msg:
        return

    replied = msg.reply_to_message
    if not replied:
        await reply_html(
            msg,
            "ℹ️ Responde a un GIF enviado en el chat con <code>/id</code> para obtener su <code>file_id</code>.",
        )
        return

    if replied.animation:
        file_id = replied.animation.file_id
        await reply_html(
            msg,
            f"✅ <b>file_id detectado:</b>\n<code>{html.escape(file_id)}</code>",
        )
    elif replied.video:
        file_id = replied.video.file_id
        await reply_html(
            msg,
            f"⚠️ Detectado como <b>video</b> (no animación muda), su file_id es:\n<code>{html.escape(file_id)}</code>",
        )
    elif replied.document:
        file_id = replied.document.file_id
        await reply_html(
            msg,
            f"📎 Detectado como <b>documento</b>, su file_id es:\n<code>{html.escape(file_id)}</code>",
        )
    else:
        await reply_html(
            msg,
            "❌ El mensaje al que respondiste no contiene un GIF ni animación.",
        )


async def on_text_filters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not msg.text or msg.text.startswith("/"):
        return

    filtros = get_filters(chat.id)
    if not filtros:
        return
    for keyword, reply in filtros.items():
        if filter_matches(keyword, msg.text):
            await send_rich(msg, reply)
            break

# ==============================================================================
# 14. GESTIÓN DEL GRUPO (PROMOVER, FIJAR, INFO)
# ==============================================================================

async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    try:
        admins = await chat.get_administrators()
    except TelegramError:
        await msg.reply_text("No pude obtener la lista de administradores.")
        return
    lines = [
        f"🛡️ <b>Administradores de {html.escape(chat.title or 'este grupo')}</b>",
        "",
    ]
    for admin in admins:
        member = admin.user
        nombre = html.escape(
            member.first_name or member.username or str(member.id)
        )
        rol = "👑 Creador" if admin.status == _ADMIN_STATUS else "🛡️ Admin"
        titulo = getattr(admin, "custom_title", None)
        extra = f" · <i>{html.escape(titulo)}</i>" if titulo else ""
        lines.append(f"{rol} · <a href=\"tg://user?id={member.id}\">{nombre}</a>{extra}")
    await reply_html(msg, "\n".join(lines))


# ------------------------- Compatibilidad entre versiones de PTB -------------------------

async def unrestrict_user(bot, chat_id: int, user_id: int) -> None:
    """Quita las restricciones de un miembro (API distinta según versión de PTB)."""
    try:
        chat = await bot.get_chat(chat_id)
        unrestrict = getattr(chat, "unrestrict_member", None)
        if callable(unrestrict):  # PTB <= v20
            await unrestrict(user_id)
            return
        # PTB >= v21: se restauran los permisos por defecto del grupo
        perms = getattr(chat, "permissions", None) or UNMUTE_PERMISSIONS
        await chat.restrict_member(user_id, permissions=perms)
    except TelegramError as exc:
        logger.warning("No pude liberar a %s en %s: %s", user_id, chat_id, exc)


async def promote_with_title(chat, target_id: int, title: str = "", **rights) -> None:
    """Promueve con título opcional, sea cual sea la versión de python-telegram-bot."""
    try:
        await chat.promote_member(target_id, custom_title=title or None, **rights)
    except TypeError:
        # PTB >= v21: el título se asigna con un método aparte
        await chat.promote_member(target_id, **rights)
        if title:
            try:
                await chat.set_administrator_custom_title(target_id, title)
            except TelegramError:
                pass


@admin_only
async def cmd_promote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    target_id, target_name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(
            msg,
            "👑 <b>Uso:</b> responde al mensaje del usuario o indica "
            "<code>@usuario</code> / ID.\nOpcional: <code>/promover [título]</code> "
            "(máx. 16 caracteres).",
        )
        return
    title = " ".join(rest).strip()[:16]
    try:
        await promote_with_title(
            chat,
            target_id,
            title,
            can_change_info=True,
            can_delete_messages=True,
            can_restrict_members=True,
            can_invite_users=True,
            can_pin_messages=True,
            can_manage_video_chats=True,
        )
    except (BadRequest, Forbidden) as exc:
        await reply_html(msg, f"No pude promoverlo: <i>{html.escape(str(exc))}</i>")
        return
    titulo_txt = f" con el título <i>{html.escape(title)}</i>" if title else ""
    await reply_html(
        msg, f"👑 <b>{html.escape(target_name)}</b> ahora es administrador{titulo_txt}."
    )


@admin_only
async def cmd_demote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    target_id, target_name, _rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(
            msg,
            "👤 <b>Uso:</b> responde al mensaje del usuario o indica "
            "<code>@usuario</code> / ID.",
        )
        return
    try:
        await promote_with_title(
            chat,
            target_id,
            "",
            can_change_info=False,
            can_delete_messages=False,
            can_restrict_members=False,
            can_invite_users=False,
            can_pin_messages=False,
            can_promote_members=False,
            can_manage_video_chats=False,
        )
    except (BadRequest, Forbidden) as exc:
        await reply_html(msg, f"No pude degradarlo: <i>{html.escape(str(exc))}</i>")
        return
    await reply_html(
        msg, f"⬇️ <b>{html.escape(target_name)}</b> ya no es administrador."
    )


@admin_only
async def cmd_pin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if not msg.reply_to_message:
        await msg.reply_text("📌 Responde al mensaje que quieres fijar.")
        return
    # Por defecto el fijado es silencioso; 'aviso' lo hace notorio.
    silent = not any(a.lower() in ("aviso", "notificar", "loud") for a in (context.args or []))
    try:
        await msg.reply_to_message.pin(disable_notification=silent)
    except (BadRequest, Forbidden) as exc:
        await msg.reply_text(f"No pude fijar el mensaje: {exc}")
        return
    await msg.reply_text("📌 Mensaje fijado." + (" (silencioso)" if silent else ""))


@admin_only
async def cmd_unpin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    try:
        if msg.reply_to_message:
            await msg.reply_to_message.unpin()
        else:
            await chat.unpin_message()
    except (BadRequest, Forbidden) as exc:
        await msg.reply_text(f"No pude quitar el fijado: {exc}")
        return
    await msg.reply_text("📍 Mensaje desfijado.")


async def _grupos_en_comun(bot, user_id: int) -> Optional[int]:
    """Grupos donde están tanto el usuario como el bot (revisa hasta 60)."""
    rows = db.fetchall(
        "SELECT chat_id FROM chat_settings WHERE chat_id < 0 OR title != ''"
    )
    n = 0
    for row in rows[:60]:
        try:
            member = await bot.get_chat_member(int(row["chat_id"]), user_id)
        except Exception:  # noqa: BLE001 — no está en ese grupo / sin acceso
            continue
        estado = getattr(member.status, "value", str(member.status))
        if estado not in ("left", "kicked", "banned"):
            n += 1
    return n


async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg:
        return
    user = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        user = msg.reply_to_message.from_user
    elif context.args:
        ref = context.args[0]
        try:
            user = await context.bot.get_chat(
                int(ref) if ref.lstrip("-").isdigit() else ref
            )
        except (TelegramError, ValueError):
            user = None
    if user is None:
        user = update.effective_user
    if user is None:
        return

    username = f"@{user.username}" if getattr(user, "username", None) else "—"
    lines = [
        "ℹ️ <b>Información del usuario</b>",
        f"👤 Nombre: <b>{html.escape(user.first_name or str(user.id))}</b>",
        f"🛰 Usuario: <code>{html.escape(username)}</code>",
        f"🆔 ID: <code>{user.id}</code>",
    ]
    if chat and chat.type != ChatType.PRIVATE:
        estado = "—"
        try:
            member = await chat.get_member(user.id)
            estado = {
                "creator": "👑 Creador",
                "administrator": "🛡️ Administrador",
                "member": "👤 Miembro",
                "restricted": "🔇 Restringido",
                "left": "🚶 Ya no está en el chat",
                "banned": "🚫 Baneado",
            }.get(
                getattr(member.status, "value", str(member.status)),
                str(member.status),
            )
        except TelegramError:
            pass
        lines.append(f"📌 Estado: {estado}")
        row = db.fetchone(
            "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, user.id),
        )
        if row and int(row["count"]) > 0:
            settings = ensure_chat(chat.id)
            limit = int(settings.get("warn_limit") or 3)
            lines.append(f"⚠️ Advertencias: <b>{int(row['count'])}/{limit}</b>")
    comunes = await _grupos_en_comun(context.bot, user.id)
    lines.append(
        f"👥 Grupos en común con el bot: <b>{comunes if comunes is not None else '—'}</b>"
    )
    texto = "\n".join(lines)
    # Foto de perfil del usuario (si la tiene pública).
    try:
        fotos = await context.bot.get_user_profile_photos(user.id, limit=1)
        if fotos and fotos.photos:
            await msg.reply_photo(
                photo=fotos.photos[0][-1].file_id,
                caption=texto,
                parse_mode=ParseMode.HTML,
            )
            return
    except TelegramError:
        pass
    await _send_html(chat, texto)

# ==============================================================================
# 15. REGLAS, BIENVENIDA Y DESPEDIDA
# ==============================================================================

@admin_only
async def cmd_setrules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    content = _template_text(msg)
    if not content:
        await reply_html(
            msg,
            "📜 Uso: <code>/poner_reglas texto de las reglas</code> (o responde a un mensaje).",
        )
        return
    set_chat_setting(chat.id, rules=content)
    await msg.reply_text("📜 Reglas actualizadas.")


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    rules = (ensure_chat(chat.id).get("rules") or "").strip()
    if not rules:
        await msg.reply_text("Este grupo no tiene reglas configuradas.")
        return
    await send_rich(
        msg,
        f"📜 <b>Reglas de {html.escape(chat.title or 'este grupo')}</b>\n\n{rules}",
        html_mode=True,
    )


@admin_only
async def cmd_clearrules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    set_chat_setting(chat.id, rules="")
    await msg.reply_text("🗑️ Reglas eliminadas.")


@admin_only
async def cmd_setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    content = _template_text(msg)
    if not content:
        await reply_html(
            msg,
            "👋 Uso: <code>/poner_bienvenida Hola {user}, bienvenido a {chat} ({count} miembros)</code>.\n"
            "Variables: <code>{user}</code> <code>{name}</code> <code>{id}</code> "
            "<code>{chat}</code> <code>{count}</code>",
        )
        return
    set_chat_setting(chat.id, welcome=content)
    await msg.reply_text("✅ Mensaje de bienvenida guardado.")


@admin_only
async def cmd_resetwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    set_chat_setting(chat.id, welcome="")
    await msg.reply_text("👋 Bienvenida desactivada.")


@admin_only
async def cmd_setgoodbye(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    content = _template_text(msg)
    if not content:
        await reply_html(
            msg,
            "👋 Uso: <code>/poner_despedida Hasta luego, {name}</code>. Variables: "
            "<code>{user}</code> <code>{name}</code> <code>{id}</code> <code>{chat}</code>",
        )
        return
    set_chat_setting(chat.id, goodbye=content)
    await msg.reply_text("✅ Mensaje de despedida guardado.")


@admin_only
async def cmd_resetgoodbye(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    set_chat_setting(chat.id, goodbye="")
    await msg.reply_text("👋 Despedida desactivada.")


async def on_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alta de miembros: federación -> verificación -> bienvenida."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    settings = ensure_chat(chat.id)
    try:
        count = await chat.get_member_count()
    except TelegramError:
        count = None

    for member in msg.new_chat_members:
        if member.is_bot:
            continue

        # 1) Baneos de federación primero.
        if await fed_ban_on_join(chat, member):
            continue

        # 2) Canal obligatorio / verificación.
        if await start_member_verification(msg, chat, member, settings, context.bot):
            continue

        # 3) Bienvenida normal (con botones opcionales).
        template = (settings.get("welcome") or "").strip()
        if template:
            await send_rich(
                msg, render_template(template, member, chat, count), html_mode=True
            )


async def on_left_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE or not msg.left_chat_member:
        return
    settings = ensure_chat(chat.id)
    template = (settings.get("goodbye") or "").strip()
    if not template:
        return
    try:
        count = await chat.get_member_count()
    except TelegramError:
        count = None
    await send_rich(
        msg, render_template(template, msg.left_chat_member, chat, count), html_mode=True
    )

# ==============================================================================
# 16. VERIFICACIÓN Y CANAL OBLIGATORIO
# ==============================================================================

# ----------------------------- Canal obligatorio -----------------------------

def channel_link(channel: str) -> Optional[str]:
    channel = (channel or "").strip()
    if channel.startswith("@"):
        return f"https://t.me/{channel[1:]}"
    if channel.startswith("https://"):
        return channel
    return None  # id numérico: no hay enlace público directo


async def is_subscribed(bot, channel: str, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(channel, user_id)
    except TelegramError as exc:
        logger.warning("No pude comprobar la suscripción en %s: %s", channel, exc)
        return False
    status = getattr(member.status, "value", str(member.status))
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


@admin_only
async def cmd_force_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/canal_obligatorio @canal | off"""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    actual = (ensure_chat(chat.id).get("force_channel") or "").strip()
    if not args:
        estado = (
            f"📢 Canal obligatorio: <code>{html.escape(actual)}</code>"
            if actual
            else "📢 Canal obligatorio: desactivado."
        )
        await reply_html(
            msg,
            estado
            + "\n\n<code>/canal_obligatorio @canal</code> para activarlo\n"
            "<code>/canal_obligatorio off</code> para desactivarlo.",
        )
        return
    if args[0].lower() in ("off", "desactivar", "quitar"):
        set_chat_setting(chat.id, force_channel="")
        await msg.reply_text("📢 Canal obligatorio desactivado.")
        return
    canal = args[0].strip()
    if not (canal.startswith("@") or canal.startswith("https://") or canal.lstrip("-").isdigit()):
        await msg.reply_text("📢 Indica un canal válido: <code>/canal_obligatorio @micanal</code>", parse_mode=ParseMode.HTML)
        return
    # Comprobamos que el bot pueda consultar el canal antes de activarlo.
    try:
        await context.bot.get_chat(canal)
    except TelegramError as exc:
        await reply_html(msg, f"No pude acceder a ese canal: <i>{html.escape(str(exc))}</i>\nRecuerda añadirme como administrador del canal.")
        return
    set_chat_setting(chat.id, force_channel=canal)
    await reply_html(
        msg,
        f"📢 Listo: ahora hay que estar en <code>{html.escape(canal)}</code> "
        "para poder escribir en este grupo.",
    )


# ------------------------------- Verificación -------------------------------

@admin_only
async def cmd_verification(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/verificacion on|off|tiempo <min>"""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    settings = ensure_chat(chat.id)
    args = context.args or []
    if not args:
        estado = "activada" if int(settings.get("verif_enabled") or 0) else "desactivada"
        await reply_html(
            msg,
            f"✅ Verificación: <b>{estado}</b> (tiempo límite: "
            f"<b>{settings.get('verif_timeout') or 5} min</b>)\n\n"
            "<code>/verificacion on</code> · <code>/verificacion off</code>\n"
            "<code>/verificacion tiempo 10</code> <i>cambia los minutos</i>",
        )
        return
    sub = args[0].lower()
    if sub in ("on", "activar"):
        set_chat_setting(chat.id, verif_enabled=1)
        await msg.reply_text("✅ Verificación activada: cada nuevo miembro deberá confirmar que es humano.")
    elif sub in ("off", "desactivar"):
        set_chat_setting(chat.id, verif_enabled=0)
        await msg.reply_text("✅ Verificación desactivada.")
    elif sub in ("tiempo", "time", "minutos") and len(args) > 1 and args[1].isdigit():
        mins = max(1, min(120, int(args[1])))
        set_chat_setting(chat.id, verif_timeout=mins)
        await msg.reply_text(f"⏱ Tiempo límite de verificación: {mins} minutos.")
    else:
        await msg.reply_text("Uso: <code>/verificacion on|off|tiempo [min]</code>", parse_mode=ParseMode.HTML)


# ------------------------- Tareas periódicas del bot ------------------------

async def start_member_verification(msg, chat, member, settings, bot) -> bool:
    """Canal obligatorio / captcha para un miembro nuevo.

    Si procede, restringe al miembro, envía el mensaje de verificación y guarda
    el registro con su expiración. Devuelve True si queda pendiente de verificar
    (en ese caso todavía no se le envía la bienvenida).
    """
    force_channel = (settings.get("force_channel") or "").strip()
    verif_on = int(settings.get("verif_enabled") or 0)
    timeout = max(1, int(settings.get("verif_timeout") or 5))
    reason = None
    if force_channel:
        if not await is_subscribed(bot, force_channel, member.id):
            reason = "channel"
    elif verif_on:
        reason = "captcha"
    if not reason:
        return False

    try:
        await chat.restrict_member(member.id, permissions=MUTE_PERMISSIONS)
    except TelegramError:
        pass

    if reason == "channel":
        texto = t(
            chat.id,
            "verify_channel",
            user=_format_user_mention(member),
            chat=html.escape(chat.title or "este grupo"),
        )
        botones: List[List[InlineKeyboardButton]] = []
        link = channel_link(force_channel)
        if link:
            botones.append([InlineKeyboardButton(t(chat.id, "verify_join_btn"), url=link)])
        botones.append(
            [InlineKeyboardButton(t(chat.id, "verify_ok_btn"), callback_data=f"v:{member.id}")]
        )
    else:
        texto = t(
            chat.id,
            "verify_captcha",
            user=_format_user_mention(member),
            timeout=timeout,
        )
        botones = [
            [InlineKeyboardButton(t(chat.id, "verify_human_btn"), callback_data=f"v:{member.id}")]
        ]

    sent = await msg.reply_text(
        texto,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(botones),
    )
    db.execute(
        """
        INSERT INTO verifications (chat_id, user_id, message_id, expires_at, kind)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (chat_id, user_id) DO UPDATE SET
            message_id = EXCLUDED.message_id,
            expires_at = EXCLUDED.expires_at,
            kind = EXCLUDED.kind
        """,
        (chat.id, member.id, sent.message_id, int(time.time()) + timeout * 60, reason),
    )
    return True


async def handle_verify_callback(query, data: str, context) -> None:
    """Botón 'v:<user_id>' de verificación: confirma al miembro y lo libera."""
    user = query.from_user
    try:
        target_uid = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return
    if not user or user.id != target_uid:
        alert = (
            t(query.message.chat.id, "verify_alert_not_you")
            if query.message
            else "Este botón no es para ti 😅"
        )
        await query.answer(alert, show_alert=True)
        return
    cb_msg = query.message
    cb_chat = getattr(cb_msg, "chat", None)
    if not cb_chat:
        await query.answer()
        return
    row = db.fetchone(
        "SELECT * FROM verifications WHERE chat_id = %s AND user_id = %s",
        (cb_chat.id, user.id),
    )
    if not row:
        await query.answer(t(cb_chat.id, "verify_alert_done"), show_alert=True)
        return
    if (row.get("kind") or "") == "channel":
        settings = ensure_chat(cb_chat.id)
        canal = (settings.get("force_channel") or "").strip()
        if canal and not await is_subscribed(context.bot, canal, user.id):
            await query.answer(t(cb_chat.id, "verify_alert_not_sub"), show_alert=True)
            return
    db.execute(
        "DELETE FROM verifications WHERE chat_id = %s AND user_id = %s",
        (cb_chat.id, user.id),
    )
    try:
        await unrestrict_user(context.bot, cb_chat.id, user.id)
    except TelegramError:
        pass
    await query.answer(t(cb_chat.id, "verify_alert_ok"))
    try:
        await cb_msg.delete()
    except Exception:
        pass
    settings = ensure_chat(cb_chat.id)
    template = (settings.get("welcome") or "").strip()
    if template:
        try:
            count = await cb_chat.get_member_count()
        except TelegramError:
            count = None
        await send_rich_chat(
            cb_chat,
            render_template(template, user, cb_chat, count),
            html_mode=True,
        )
    await log_event(
        cb_chat.id,
        f"✅ {_format_user_mention(user)} completó la verificación y ya puede escribir.",
    )


async def _expire_verifications() -> None:
    """Expulsa a quien no completó la verificación y limpia su mensaje."""
    if bot_state.bot is None:
        return
    rows = db.fetchall(
        "SELECT * FROM verifications WHERE expires_at < %s", (int(time.time()),)
    )
    for row in rows:
        chat_id, user_id = int(row["chat_id"]), int(row["user_id"])
        db.execute(
            "DELETE FROM verifications WHERE chat_id = %s AND user_id = %s",
            (chat_id, user_id),
        )
        try:
            await bot_state.bot.ban_chat_member(chat_id, user_id)
            await bot_state.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        except TelegramError:
            pass
        if row.get("message_id"):
            try:
                await bot_state.bot.delete_message(chat_id, int(row["message_id"]))
            except TelegramError:
                pass
        await log_event(
            chat_id,
            f"⏳ <code>{user_id}</code> fue expulsado: no completó la verificación a tiempo.",
        )

# ==============================================================================
# 17. AJUSTES DEL GRUPO (LOGS, MODO NOCTURNO, DESACTIVAR)
# ==============================================================================

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


# ------------------------------- Registros ---------------------------------

@admin_only
async def cmd_logchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/registros <@canal|id|off>"""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    actual = (ensure_chat(chat.id).get("log_channel") or "").strip()
    if not args:
        estado = f"<code>{html.escape(actual)}</code>" if actual else "desactivados"
        await reply_html(
            msg,
            f"📋 Registros del grupo: {estado}\n\n"
            "<code>/registros @micanal</code> (el bot debe ser admin del canal)\n"
            "<code>/registros off</code> para desactivarlos.",
        )
        return
    if args[0].lower() in ("off", "desactivar", "quitar"):
        set_chat_setting(chat.id, log_channel="")
        await msg.reply_text("📋 Registros desactivados.")
        return
    destino = args[0].strip()
    try:
        await context.bot.send_message(destino, f"📋 Canal de registros conectado al grupo {chat.title or chat.id}.")
    except TelegramError as exc:
        await reply_html(
            msg,
            f"No pude escribir en ese canal: <i>{html.escape(str(exc))}</i>\n"
            "Añádeme como administrador con permiso de publicar mensajes.",
        )
        return
    set_chat_setting(chat.id, log_channel=destino)
    await msg.reply_text(f"📋 Registros conectados a {destino}.")


# ------------------------------ Modo nocturno -------------------------------

def _is_night(start: str, end: str, offset: int) -> bool:
    now = datetime.now(timezone.utc) + timedelta(hours=offset)
    cur = now.hour * 60 + now.minute
    try:
        s_h, s_m = (int(x) for x in start.split(":"))
        e_h, e_m = (int(x) for x in end.split(":"))
    except (ValueError, AttributeError):
        return False
    s, e = s_h * 60 + s_m, e_h * 60 + e_m
    if s == e:
        return False
    return (cur >= s or cur < e) if s > e else (s <= cur < e)


async def _set_group_muted(chat_id: int, muted: bool, saved: Optional[str] = None) -> None:
    if bot_state.bot is None:
        return
    try:
        if muted:
            chat = await bot_state.bot.get_chat(chat_id)
            perms = getattr(chat, "permissions", None)
            if perms is not None:
                try:
                    set_chat_setting(chat_id, saved_permissions=json.dumps(perms.to_dict()))
                except Exception:
                    pass
            await bot_state.bot.set_chat_permissions(chat_id, MUTE_PERMISSIONS)
        else:
            perms = None
            if saved:
                try:
                    perms = ChatPermissions(**json.loads(saved))
                except Exception:
                    perms = None
            await bot_state.bot.set_chat_permissions(chat_id, perms or UNMUTE_PERMISSIONS)
    except TelegramError as exc:
        logger.warning("Modo nocturno (%s) en %s: %s", muted, chat_id, exc)


@admin_only
async def cmd_nightmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/modo_nocturno 23:00 07:00 [desfase_utc] | off"""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    settings = ensure_chat(chat.id)
    args = context.args or []
    inicio = (settings.get("nightmode_start") or "").strip()
    fin = (settings.get("nightmode_end") or "").strip()
    if not args:
        if not inicio or not fin:
            await reply_html(
                msg,
                "🌙 Modo nocturno: desactivado.\n\n"
                "<code>/modo_nocturno 23:00 07:00</code> <i>silencia el grupo de noche</i>\n"
                "<code>/modo_nocturno 23:00 07:00 -5</code> <i>con desfase UTC (ej. -5)</i>\n"
                "<code>/modo_nocturno off</code>",
            )
            return
        await reply_html(
            msg,
            f"🌙 Modo nocturno: <b>{inicio}</b> → <b>{fin}</b> "
            f"(UTC{settings.get('nightmode_utc_offset') or 0:+d})\n"
            "<code>/modo_nocturno off</code> para desactivarlo.",
        )
        return
    if args[0].lower() in ("off", "desactivar", "quitar"):
        set_chat_setting(
            chat.id, nightmode_start="", nightmode_end="", nightmode_active=0
        )
        await _set_group_muted(chat.id, False, settings.get("saved_permissions") or "")
        await msg.reply_text("🌙 Modo nocturno desactivado. El grupo queda abierto.")
        await log_event(chat.id, "🌙 Modo nocturno desactivado.")
        return

    # Acepta "23:00 07:00" o "23:00-07:00"
    tokens = list(args)
    if len(tokens) == 1 and "-" in tokens[0]:
        tokens = tokens[0].split("-", 1)
    if len(tokens) < 2 or not TIME_RE.match(tokens[0]) or not TIME_RE.match(tokens[1]):
        await msg.reply_text(
            "Uso: <code>/modo_nocturno 23:00 07:00 [desfase_utc]</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    offset = 0
    if len(tokens) > 2:
        try:
            offset = int(tokens[2])
        except ValueError:
            offset = 0
    offset = max(-12, min(14, offset))
    set_chat_setting(
        chat.id,
        nightmode_start=tokens[0],
        nightmode_end=tokens[1],
        nightmode_utc_offset=offset,
        nightmode_active=0,
    )
    await reply_html(
        msg,
        f"🌙 Listo: de <b>{tokens[0]}</b> a <b>{tokens[1]}</b> (UTC{offset:+d}) "
        "el grupo se silenciará solo y volverá a abrirse por la mañana.",
    )
    await log_event(chat.id, f"🌙 Modo nocturno configurado: {tokens[0]} → {tokens[1]} (UTC{offset:+d}).")


@admin_only
async def cmd_disable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args:
        await reply_html(msg, "🚫 Uso: <code>/desactivar [comando]</code> (ej. <code>/desactivar dado</code>).")
        return
    cmd = canonical_cmd(args[0].lstrip("/"))
    if args[0].lstrip("/").lower() not in _CMD_ALIASES:
        await reply_html(msg, f"No conozco el comando <code>{html.escape(args[0])}</code>.")
        return
    if cmd in PROTECTED_COMMANDS:
        await msg.reply_text("Ese comando no se puede desactivar (es de seguridad).")
        return
    db.execute(
        "INSERT INTO disabled_commands (chat_id, command) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (chat.id, cmd),
    )
    await msg.reply_text(f"🚫 Comando desactivado en este grupo: /{cmd}")


@admin_only
async def cmd_enable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args:
        await reply_html(msg, "✅ Uso: <code>/activar [comando]</code>.")
        return
    cmd = canonical_cmd(args[0].lstrip("/"))
    db.execute(
        "DELETE FROM disabled_commands WHERE chat_id = %s AND command = %s",
        (chat.id, cmd),
    )
    await msg.reply_text(f"✅ Comando activado de nuevo: /{cmd}")


async def cmd_disabled_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    rows = db.fetchall(
        "SELECT command FROM disabled_commands WHERE chat_id = %s ORDER BY command",
        (chat.id,),
    )
    if not rows:
        await msg.reply_text("🚫 No hay comandos desactivados en este grupo.")
        return
    lista = "\n".join(f"• <code>/{html.escape(r['command'])}</code>" for r in rows)
    await reply_html(
        msg,
        f"🚫 <b>Comandos desactivados</b>\n{lista}\n\n"
        "Actívalos de nuevo con <code>/activar [comando]</code>.",
    )


async def _check_nightmodes() -> None:
    if bot_state.bot is None:
        return
    rows = db.fetchall(
        "SELECT chat_id, nightmode_start, nightmode_end, nightmode_utc_offset, "
        "nightmode_active, saved_permissions FROM chat_settings "
        "WHERE nightmode_start != '' AND nightmode_end != ''"
    )
    for row in rows:
        chat_id = int(row["chat_id"])
        night = _is_night(
            row.get("nightmode_start") or "",
            row.get("nightmode_end") or "",
            int(row.get("nightmode_utc_offset") or 0),
        )
        active = int(row.get("nightmode_active") or 0)
        if night and not active:
            await _set_group_muted(chat_id, True)
            set_chat_setting(chat_id, nightmode_active=1)
            await log_event(chat_id, "🌙 Modo nocturno: grupo silenciado hasta la mañana.")
        elif not night and active:
            await _set_group_muted(chat_id, False, row.get("saved_permissions") or "")
            set_chat_setting(chat_id, nightmode_active=0)
            await log_event(chat_id, "☀️ Buenos días: el grupo vuelve a estar abierto.")

# ==============================================================================
# 18. FEDERACIONES
# ==============================================================================

FED_CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


# ------------------------------- Federaciones -------------------------------

def chat_federation(chat_id: int) -> Optional[str]:
    row = db.fetchone("SELECT fed_id FROM fed_chats WHERE chat_id = %s", (chat_id,))
    return row["fed_id"] if row else None


_fed_of_chat_cache: Dict[int, Optional[str]] = {}
_fed_ban_cache: Dict[Tuple[str, int], bool] = {}


def fed_id_of(chat_id: int) -> Optional[str]:
    """Federación del grupo con caché (se consulta en cada mensaje de grupos con fed)."""
    if chat_id not in _fed_of_chat_cache:
        _fed_of_chat_cache[chat_id] = chat_federation(chat_id)
    return _fed_of_chat_cache[chat_id]


def invalidate_fed(chat_id: int) -> None:
    _fed_of_chat_cache.pop(chat_id, None)


def is_fed_banned(fed_id: str, user_id: int) -> bool:
    key = (fed_id, user_id)
    cached = _fed_ban_cache.get(key)
    if cached is not None:
        return cached
    banned = bool(
        db.fetchone(
            "SELECT 1 FROM fed_bans WHERE fed_id = %s AND user_id = %s",
            (fed_id, user_id),
        )
    )
    if len(_fed_ban_cache) > 5000:
        _fed_ban_cache.clear()
    _fed_ban_cache[key] = banned
    return banned


def invalidate_fed_ban(fed_id: str, user_id: int) -> None:
    _fed_ban_cache.pop((fed_id, user_id), None)


def fed_known_banned(chat_id: int, fed_id: str) -> List[Tuple[int, str]]:
    """Usuarios que el bot ya vio en ese grupo y que la federación tiene baneados.

    Telegram no permite listar miembros, así que solo se revisa a quienes han
    escrito desde que el bot está en el grupo (tabla de estadísticas).
    """
    conocidos = db.fetchall("SELECT user_id FROM stats WHERE chat_id = %s", (chat_id,))
    if not conocidos:
        return []
    baneados = db.fetchall(
        "SELECT user_id, reason FROM fed_bans WHERE fed_id = %s", (fed_id,)
    )
    lista = {int(b["user_id"]): (b.get("reason") or "") for b in baneados}
    return [
        (int(r["user_id"]), lista[int(r["user_id"])])
        for r in conocidos
        if int(r["user_id"]) in lista
    ]


async def fed_ban_on_join(chat, member) -> bool:
    """Guard de entrada: si el miembro está baneado en la federación, se expulsa.

    Devuelve True si se aplicó el baneo (no debe continuar el alta).
    """
    fed_id = chat_federation(chat.id)
    if not fed_id or not is_fed_banned(fed_id, member.id):
        return False
    try:
        await chat.ban_member(member.id)
    except TelegramError:
        pass
    await log_event(
        chat.id,
        f"🏛️ {_format_user_mention(member)} fue baneado por la federación "
        f"<code>{html.escape(fed_id)}</code> al intentar entrar.",
    )
    return True


async def _fed_hot_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Si quien escribe ya estaba baneado por la federación, se aplica al instante."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return False
    fed_id = fed_id_of(chat.id)
    if not fed_id or not is_fed_banned(fed_id, user.id):
        return False
    try:
        await chat.ban_member(user.id, revoke_messages=True)
    except TelegramError as exc:
        logger.info("Fed-ban en caliente no aplicado a %s en %s: %s", user.id, chat.id, exc)
        return False
    try:
        await msg.reply_text(
            f"🚫 {_format_user_mention(user)} estaba baneado por la federación "
            f"<b>{html.escape(_fed_name(fed_id))}</b> y acaba de ser expulsado.",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass
    await log_event(
        chat.id,
        f"🏛️ Fed-ban en caliente aplicado a <code>{user.id}</code> "
        f"(ya estaba baneado por la federación).",
    )
    return True


def _fed_owner(fed_id: str) -> Optional[int]:
    row = db.fetchone("SELECT owner_id FROM federations WHERE fed_id = %s", (fed_id,))
    return int(row["owner_id"]) if row else None


@admin_only
async def cmd_fed_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if chat_federation(chat.id):
        await msg.reply_text("🏛️ Este grupo ya pertenece a una federación. Usa /salir_federacion antes.")
        return
    name = " ".join(context.args or []).strip() or f"Federación de {chat.title or chat.id}"
    fed_id = "F" + "".join(random.choice(FED_CHARSET) for _ in range(8))
    db.execute(
        "INSERT INTO federations (fed_id, name, owner_id, created_at) VALUES (%s, %s, %s, %s) ON CONFLICT (fed_id) DO NOTHING",
        (fed_id, name[:64], user.id, int(time.time())),
    )
    db.execute(
        "INSERT INTO fed_chats (fed_id, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (fed_id, chat.id),
    )
    invalidate_fed(chat.id)
    await reply_html(
        msg,
        f"🏛️ Federación creada.\n• Nombre: <b>{html.escape(name[:64])}</b>\n"
        "• Este grupo ya es parte de ella.\n\n"
        "Para añadir otros grupos, escríbeme en privado "
        "<code>/fed_invitar</code> y manda el código al admin del otro grupo. "
        "(Si aún no hemos hablado en privado, empieza con un /start).",
    )
    await log_event(
        chat.id,
        f"🏛️ Federación <b>{html.escape(name[:64])}</b> creada por "
        f"{_format_user_mention(user)}.",
    )


def _new_fed_code() -> str:
    """Código tipo K7M2-9QXP (sin letras ni números confusos)."""
    def parte(n: int) -> str:
        return "".join(random.choice(FED_CHARSET) for _ in range(n))
    return f"{parte(4)}-{parte(4)}"


async def cmd_fed_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Genera un código de un solo uso (24 h) para unir un grupo. Solo en privado."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type != ChatType.PRIVATE:
        await reply_html(
            msg,
            "🔐 Este comando es solo para mi chat privado. Escríbeme allí con "
            "<code>/fed_invitar</code>.",
        )
        return

    fed_id = (context.args[0].strip().upper() if context.args else "") or None
    if not fed_id:
        propias = db.fetchall(
            "SELECT fed_id, name FROM federations WHERE owner_id = %s", (user.id,)
        )
        if len(propias) == 1:
            fed_id = propias[0]["fed_id"]
        elif not propias:
            await msg.reply_text(
                "No eres dueño de ninguna federación. Crea una con "
                "/crear_federacion desde un grupo."
            )
            return
        else:
            lista = "\n".join(
                f"• <code>{r['fed_id']}</code> — {html.escape(r['name'] or '')}"
                for r in propias
            )
            await reply_html(
                msg,
                f"Tienes varias federaciones. Indica cuál quieres invitar:\n{lista}\n\n"
                "<code>/fed_invitar [ID]</code>",
            )
            return

    owner = _fed_owner(fed_id)
    if not owner or (owner != user.id and user.id not in SUDO_USERS):
        await msg.reply_text("⛔ Solo el dueño de la federación puede generar invitaciones.")
        return

    code = _new_fed_code()
    ahora = int(time.time())
    db.execute(
        "INSERT INTO fed_invites (code, fed_id, created_by, created_at, expires_at, used_at) "
        "VALUES (%s, %s, %s, %s, %s, 0)",
        (code, fed_id, user.id, ahora, ahora + 24 * 3600),
    )
    await reply_html(
        msg,
        f"🔐 <b>Código de invitación:</b> <code>{code}</code>\n\n"
        "• Vale para <b>una sola unión</b> y caduca en <b>24 horas</b>.\n"
        "• Mándaselo por privado al admin del otro grupo.\n"
        f"• Ese admin escribe en su grupo: <code>/unirse_federacion {code}</code>\n"
        "• Después tú apruebas la solicitud desde aquí con los botones.\n\n"
        "⚠️ No lo publiques en grupos: aunque alguien lo vea, nadie entra sin tu aprobación.",
    )


@admin_only
async def cmd_fed_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Une este grupo con un código de invitación (queda pendiente de aprobación)."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args:
        await reply_html(msg, "🏛️ Uso: <code>/unirse_federacion [código]</code>.")
        return
    code = args[0].strip().upper()
    invite = db.fetchone("SELECT * FROM fed_invites WHERE code = %s", (code,))
    if not invite:
        await msg.reply_text("Ese código no existe. Pídele uno nuevo al dueño de la federación.")
        return
    ahora = int(time.time())
    if int(invite["used_at"] or 0):
        await msg.reply_text("Ese código ya fue usado. Pídele uno nuevo al dueño.")
        return
    if int(invite["expires_at"] or 0) < ahora:
        await msg.reply_text("Ese código caducó. Pídele uno nuevo al dueño de la federación.")
        return
    if chat_federation(chat.id):
        await msg.reply_text("Este grupo ya está en una federación. Usa /salir_federacion primero.")
        return
    fed_id = invite["fed_id"]
    owner = _fed_owner(fed_id)
    if not owner:
        await msg.reply_text("Esa federación ya no existe.")
        return

    # El código se gasta al usarlo: solo vale para esta unión.
    db.execute("UPDATE fed_invites SET used_at = %s WHERE code = %s", (ahora, code))
    try:
        member_count = int(await chat.get_member_count())
    except TelegramError:
        member_count = 0
    db.execute(
        "INSERT INTO fed_join_requests "
        "(request_id, code, fed_id, chat_id, chat_title, member_count, requested_by, "
        "requested_at, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending') "
        "ON CONFLICT (request_id) DO NOTHING",
        (code, code, fed_id, chat.id, (chat.title or "")[:128], member_count, user.id, ahora),
    )

    # El mensaje con el código no debe quedar a la vista del grupo.
    try:
        await msg.delete()
    except TelegramError:
        pass

    nombre_fed = html.escape(_fed_name(fed_id))
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Aprobar", callback_data=f"fedjoin:A:{code}"),
            InlineKeyboardButton("❌ Rechazar", callback_data=f"fedjoin:R:{code}"),
        ]]
    )
    try:
        await context.bot.send_message(
            owner,
            "🏛️ <b>Solicitud para unirse a tu federación</b>\n"
            f"• Federación: <b>{nombre_fed}</b>\n"
            f"• Grupo: <b>{html.escape(chat.title or str(chat.id))}</b>\n"
            f"• Miembros: <b>{member_count}</b>\n"
            f"• Solicitado por: {_format_user_mention(user)}\n\n"
            "Si apruebas, los baneos de la federación se aplicarán también en ese grupo.",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except TelegramError:
        # El dueño nunca abrió el bot en privado: devolvemos el código.
        db.execute("UPDATE fed_invites SET used_at = 0 WHERE code = %s", (code,))
        db.execute("DELETE FROM fed_join_requests WHERE request_id = %s", (code,))
        await chat.send_message(
            "⚠️ No pude contactar al dueño de la federación. Que me escriba en privado "
            "(basta con un /start) y vuelve a intentarlo con el mismo código.",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        await chat.send_message(
            "🏛️ <b>Solicitud enviada.</b>\nEl dueño de la federación debe aprobarla. "
            "Te aviso aquí cuando se resuelva.",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass
    await log_event(
        chat.id,
        f"🏛️ Solicitud de unión a la federación <code>{html.escape(fed_id)}</code> "
        f"enviada a su dueño.",
    )


async def _handle_fed_join_callback(query, data: str) -> None:
    """Botones ✅ Aprobar / ❌ Rechazar de una solicitud (solo el dueño de la fed)."""
    partes = data.split(":", 2)
    if len(partes) != 3:
        await query.answer("Solicitud no válida.", show_alert=True)
        return
    accion, code = partes[1], partes[2]
    row = db.fetchone("SELECT * FROM fed_join_requests WHERE request_id = %s", (code,))
    if not row:
        await query.answer("Esa solicitud ya no existe.", show_alert=True)
        return
    fed_id = row["fed_id"]
    owner = _fed_owner(fed_id)
    if query.from_user.id != owner and query.from_user.id not in SUDO_USERS:
        await query.answer("⛔ Solo el dueño de la federación puede aprobar.", show_alert=True)
        return
    if row["status"] != "pending":
        await query.answer("Esa solicitud ya fue resuelta.", show_alert=True)
        return

    chat_id = int(row["chat_id"])
    grupo = html.escape(row["chat_title"] or str(chat_id))
    nombre_fed = html.escape(_fed_name(fed_id))
    if accion == "A":
        db.execute(
            "UPDATE fed_join_requests SET status = 'approved' WHERE request_id = %s",
            (code,),
        )
        db.execute(
            "INSERT INTO fed_chats (fed_id, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (fed_id, chat_id),
        )
        invalidate_fed(chat_id)
        texto_grupo = (
            f"🏛️ ¡Listo! Este grupo se unió a la federación <b>{nombre_fed}</b>.\n"
            "Los baneos de la federación se aplicarán también aquí."
        )
        texto_dueño = f"✅ Aprobaste la unión de <b>{grupo}</b> a <b>{nombre_fed}</b>."
        # Telegram no deja listar miembros: reviso a los que el bot ya conoce aquí.
        hallados = fed_known_banned(chat_id, fed_id)
        if hallados:
            lineas = [
                "",
                "⚠️ <b>Atención: aquí hay usuarios baneados por la federación</b>",
                "",
            ]
            for uid, motivo in hallados[:10]:
                extra = f" — <i>{html.escape(motivo)}</i>" if motivo else ""
                lineas.append(f"• <code>{uid}</code>{extra}")
            if len(hallados) > 10:
                lineas.append(f"… y {len(hallados) - 10} más.")
            lineas += [
                "",
                "Están baneados en los demás grupos de la federación. "
                "Los expulsaré automáticamente si escriben en este grupo.",
            ]
            texto_grupo += "\n".join(lineas)
            texto_dueño += (
                f"\n\n⚠️ Detecté <b>{len(hallados)}</b> usuarios de este grupo que ya "
                "estaban baneados por la federación: se los avisé al grupo."
            )
    else:
        db.execute(
            "UPDATE fed_join_requests SET status = 'rejected' WHERE request_id = %s",
            (code,),
        )
        texto_grupo = "🏛️ La solicitud para unirse a la federación fue rechazada."
        texto_dueño = f"❌ Rechazaste la unión de <b>{grupo}</b>."

    try:
        await query.bot.send_message(chat_id, texto_grupo, parse_mode=ParseMode.HTML)
    except TelegramError as exc:
        logger.warning("No se pudo avisar al grupo %s: %s", chat_id, exc)
    try:
        await query.edit_message_text(texto_dueño, parse_mode=ParseMode.HTML)
    except TelegramError:
        pass
    await query.answer("Hecho.")


@admin_only
async def cmd_fed_leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    fed_id = chat_federation(chat.id)
    if not fed_id:
        await msg.reply_text("Este grupo no pertenece a ninguna federación.")
        return
    db.execute("DELETE FROM fed_chats WHERE fed_id = %s AND chat_id = %s", (fed_id, chat.id))
    invalidate_fed(chat.id)
    await msg.reply_text(f"🏛️ Grupo fuera de la federación <code>{fed_id}</code>.")
    await log_event(chat.id, f"🏛️ El grupo salió de la federación <code>{fed_id}</code>.")


async def cmd_fed_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    # En privado sin argumentos: muestro las federaciones que posees (con su ID).
    if chat.type == ChatType.PRIVATE and not context.args:
        propias = db.fetchall(
            "SELECT fed_id, name FROM federations WHERE owner_id = %s", (user.id,)
        )
        if not propias:
            await msg.reply_text("No eres dueño de ninguna federación.")
            return
        lineas = ["🏛️ <b>Tus federaciones</b>", ""]
        for r in propias:
            lineas.append(
                f"• <b>{html.escape(r['name'] or '—')}</b> — ID: <code>{r['fed_id']}</code>"
            )
        lineas.append("")
        lineas.append("Usa <code>/fed_info [ID]</code> para ver el detalle.")
        await reply_html(msg, "\n".join(lineas))
        return
    fed_id = chat_federation(chat.id) if chat.type != ChatType.PRIVATE else None
    if not fed_id and context.args:
        fed_id = context.args[0].strip().upper()
    if not fed_id:
        await msg.reply_text("Este grupo no pertenece a ninguna federación.")
        return
    row = db.fetchone("SELECT * FROM federations WHERE fed_id = %s", (fed_id,))
    if not row:
        await msg.reply_text("No existe esa federación.")
        return
    n_chats = db.fetchone("SELECT COUNT(*) AS n FROM fed_chats WHERE fed_id = %s", (fed_id,))
    n_bans = db.fetchone("SELECT COUNT(*) AS n FROM fed_bans WHERE fed_id = %s", (fed_id,))
    # El ID solo se muestra en privado: en el grupo sería una llave a la vista.
    id_line = f"\n• ID: <code>{fed_id}</code>" if chat.type == ChatType.PRIVATE else ""
    await reply_html(
        msg,
        f"🏛️ <b>Federación</b>\n• Nombre: <b>{html.escape(row['name'] or '—')}</b>"
        f"{id_line}\n• Dueño: <code>{int(row['owner_id'])}</code>\n"
        f"• Grupos: <b>{int(n_chats['n']) if n_chats else 0}</b>\n"
        f"• Baneos compartidos: <b>{int(n_bans['n']) if n_bans else 0}</b>",
    )


async def _fed_require_owner(update: Update, context) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Devuelve (fed_id, target_id, args_restantes) validando que el autor dirija la federación."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    fed_id = chat_federation(chat.id)
    if not fed_id:
        await msg.reply_text("🏛️ Este grupo no pertenece a ninguna federación. Crea una con /crear_federacion.")
        return None, None, None
    owner = _fed_owner(fed_id)
    if user.id != owner and user.id not in SUDO_USERS:
        await msg.reply_text("⛔ Solo el dueño de la federación puede usar este comando.")
        return None, None, None
    target_id, _name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(msg, "👤 Responde al mensaje del usuario o indica <code>@usuario</code> / ID.")
        return None, None, None
    return fed_id, target_id, rest


@admin_only
def _fed_name(fed_id: str) -> str:
    row = db.fetchone("SELECT name FROM federations WHERE fed_id = %s", (fed_id,))
    return ((row.get("name") if row else "") or fed_id)


async def _fed_require_ban_rights(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[Optional[str], Optional[int], Optional[str], Optional[str]]:
    """(fed_id, target_id, nombre, args) para los fed-bans.

    Puede usarlo cualquier admin con permiso de banear en este grupo: si el
    dueño de Telegram no le dio permiso de restringir, no puede fed-banear.
    """
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    fed_id = chat_federation(chat.id)
    if not fed_id:
        await msg.reply_text(
            "🏛️ Este grupo no pertenece a ninguna federación. Crea una con /crear_federacion."
        )
        return None, None, None, None

    if user.id not in SUDO_USERS:
        try:
            member = await chat.get_member(user.id)
        except TelegramError:
            member = None
        es_creador = member is not None and member.status == ChatMemberStatus.OWNER
        puede_restringir = bool(member) and getattr(member, "can_restrict_members", False)
        if not (es_creador or puede_restringir):
            await reply_html(
                msg,
                "⛔ Necesitas permiso de <b>banear usuarios</b> en este grupo "
                "para usar este comando.",
            )
            return None, None, None, None

    target_id, target_name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(
            msg, "👤 Responde al mensaje del usuario o indica <code>@usuario</code> / ID."
        )
        return None, None, None, None
    return fed_id, target_id, target_name, rest


@admin_only
async def cmd_fed_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    fed_id, target_id, target_name, rest = await _fed_require_ban_rights(update, context)
    if not fed_id or target_id is None:
        return
    if target_id == context.bot.id or await is_admin_member(chat, target_id):
        await msg.reply_text("⛔ No puedo fed-banear a un administrador ni a mí mismo.")
        return

    reason = " ".join(rest or []).strip()
    ahora = int(time.time())
    db.execute(
        "INSERT INTO fed_bans (fed_id, user_id, reason, banned_by, banned_at) "
        "VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (fed_id, user_id) DO UPDATE SET reason = EXCLUDED.reason, "
        "banned_by = EXCLUDED.banned_by, banned_at = EXCLUDED.banned_at",
        (fed_id, target_id, reason, user.id, ahora),
    )
    invalidate_fed_ban(fed_id, target_id)

    nombre_fed = html.escape(_fed_name(fed_id))
    nombre_objetivo = html.escape(target_name or str(target_id))
    motivo_txt = f"\n📝 Motivo: <i>{html.escape(reason)}</i>" if reason else ""
    aviso = (
        "🚫 <b>Baneo de federación</b>\n"
        f"<b>{nombre_objetivo}</b> (<code>{target_id}</code>) fue baneado de todos "
        f"los grupos de la federación <b>{nombre_fed}</b>.\n"
        f"👮 Ordenado por: {_format_user_mention(user)}{motivo_txt}"
    )

    chats = db.fetchall("SELECT chat_id FROM fed_chats WHERE fed_id = %s", (fed_id,))
    aplicados: List[int] = []
    fallidos: List[int] = []
    for row in chats:
        chat_id = int(row["chat_id"])
        try:
            await context.bot.ban_chat_member(chat_id, target_id)
            aplicados.append(chat_id)
        except TelegramError as exc:
            logger.info("Fed-ban no aplicado en %s: %s", chat_id, exc)
            fallidos.append(chat_id)
        try:
            await context.bot.send_message(chat_id, aviso, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    resumen = (
        f"🚫 <b>{nombre_objetivo}</b> baneado de la federación en "
        f"<b>{len(aplicados)}</b>/<b>{len(chats)}</b> grupos.{motivo_txt}"
    )
    if fallidos:
        resumen += (
            "\n⚠️ No se pudo aplicar en: <code>"
            + "</code>, <code>".join(str(c) for c in fallidos)
            + "</code> — revisa que yo sea admin con permiso de banear ahí."
        )
    await reply_html(msg, resumen)
    await log_event(
        chat.id,
        f"🏛️ Fed-ban de <code>{target_id}</code> por {_format_user_mention(user)} "
        f"en {len(aplicados)}/{len(chats)} grupos.{motivo_txt}",
    )


@admin_only
async def cmd_fed_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    fed_id, target_id, target_name, _rest = await _fed_require_ban_rights(update, context)
    if not fed_id or target_id is None:
        return
    db.execute(
        "DELETE FROM fed_bans WHERE fed_id = %s AND user_id = %s", (fed_id, target_id)
    )
    invalidate_fed_ban(fed_id, target_id)

    nombre_fed = html.escape(_fed_name(fed_id))
    nombre_objetivo = html.escape(target_name or str(target_id))
    aviso = (
        "✅ <b>Perdón de federación</b>\n"
        f"<b>{nombre_objetivo}</b> (<code>{target_id}</code>) ya puede volver a todos "
        f"los grupos de la federación <b>{nombre_fed}</b>.\n"
        f"👮 Ordenado por: {_format_user_mention(user)}"
    )

    chats = db.fetchall("SELECT chat_id FROM fed_chats WHERE fed_id = %s", (fed_id,))
    aplicados = 0
    for row in chats:
        chat_id = int(row["chat_id"])
        try:
            await context.bot.unban_chat_member(chat_id, target_id, only_if_banned=True)
            aplicados += 1
        except TelegramError:
            continue
        try:
            await context.bot.send_message(chat_id, aviso, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
    await reply_html(
        msg,
        f"✅ <b>{nombre_objetivo}</b> perdonado en <b>{aplicados}</b>/<b>{len(chats)}</b> "
        f"grupos de la federación.",
    )
    await log_event(
        chat.id,
        f"🏛️ Fed-unban de <code>{target_id}</code> por {_format_user_mention(user)}.",
    )


async def cmd_fed_banlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    fed_id = chat_federation(chat.id) if chat.type != ChatType.PRIVATE else None
    if fed_id:
        # En grupo: basta con ser admin de un grupo de la federación.
        if not await is_user_admin(update, context):
            await msg.reply_text("⛔ Este comando es solo para administradores del grupo.")
            return
    elif context.args:
        # En privado: solo el dueño de la federación (el ID no es público).
        fed_id = context.args[0].strip().upper()
        owner = _fed_owner(fed_id)
        if not owner or (user.id != owner and user.id not in SUDO_USERS):
            await msg.reply_text(
                "⛔ En privado solo el dueño de la federación puede consultar los baneos."
            )
            return
    if not fed_id:
        await msg.reply_text("Este grupo no pertenece a ninguna federación.")
        return
    rows = db.fetchall(
        "SELECT user_id, reason FROM fed_bans WHERE fed_id = %s ORDER BY user_id LIMIT 20",
        (fed_id,),
    )
    if not rows:
        await msg.reply_text("✅ Esta federación no tiene baneos registrados.")
        return
    lines = [f"🚫 <b>Baneos de la federación</b> <code>{html.escape(fed_id)}</code>", ""]
    for row in rows:
        motivo = f" — <i>{html.escape(row['reason'])}</i>" if row.get("reason") else ""
        lines.append(f"• <code>{int(row['user_id'])}</code>{motivo}")
    await reply_html(msg, "\n".join(lines))

# ==============================================================================
# 19. ACCIONES CON GIF Y DIVERSIÓN
# ==============================================================================

# ==============================================================================
# 3. MOTOR DE ACCIONES / REACCIONES CON GIF + TEXTO (INCLUYE NSFW / /cum)
# ==============================================================================

# Pools de GIFs verificados (CDN público de nekos.life). Cada uso elige uno al
# azar, así el mismo comando nunca manda siempre el mismo GIF.
GIF_POOLS: Dict[str, List[str]] = {
    "hug": [
        "https://cdn.nekos.life/hug/hug_001.gif",
        "https://cdn.nekos.life/hug/hug_002.gif",
        "https://cdn.nekos.life/hug/hug_003.gif",
        "https://cdn.nekos.life/hug/hug_004.gif",
        "https://cdn.nekos.life/hug/hug_005.gif",
        "https://cdn.nekos.life/hug/hug_006.gif",
        "https://cdn.nekos.life/hug/hug_007.gif",
        "https://cdn.nekos.life/hug/hug_009.gif",
        "https://cdn.nekos.life/hug/hug_010.gif",
        "https://cdn.nekos.life/hug/hug_011.gif",
        "https://cdn.nekos.life/hug/hug_012.gif",
        "https://cdn.nekos.life/hug/hug_013.gif",
    ],
    "kiss": [
        "https://cdn.nekos.life/kiss/kiss_001.gif",
        "https://cdn.nekos.life/kiss/kiss_002.gif",
        "https://cdn.nekos.life/kiss/kiss_003.gif",
        "https://cdn.nekos.life/kiss/kiss_004.gif",
        "https://cdn.nekos.life/kiss/kiss_005.gif",
        "https://cdn.nekos.life/kiss/kiss_006.gif",
        "https://cdn.nekos.life/kiss/kiss_007.gif",
        "https://cdn.nekos.life/kiss/kiss_008.gif",
        "https://cdn.nekos.life/kiss/kiss_009.gif",
        "https://cdn.nekos.life/kiss/kiss_010.gif",
        "https://cdn.nekos.life/kiss/kiss_011.gif",
        "https://cdn.nekos.life/kiss/kiss_012.gif",
    ],
    "pat": [
        "https://cdn.nekos.life/pat/pat_001.gif",
        "https://cdn.nekos.life/pat/pat_002.gif",
        "https://cdn.nekos.life/pat/pat_003.gif",
        "https://cdn.nekos.life/pat/pat_004.gif",
        "https://cdn.nekos.life/pat/pat_005.gif",
        "https://cdn.nekos.life/pat/pat_006.gif",
        "https://cdn.nekos.life/pat/pat_007.gif",
        "https://cdn.nekos.life/pat/pat_008.gif",
        "https://cdn.nekos.life/pat/pat_009.gif",
        "https://cdn.nekos.life/pat/pat_010.gif",
        "https://cdn.nekos.life/pat/pat_011.gif",
        "https://cdn.nekos.life/pat/pat_012.gif",
    ],
    "slap": [
        "https://cdn.nekos.life/slap/slap_001.gif",
        "https://cdn.nekos.life/slap/slap_002.gif",
        "https://cdn.nekos.life/slap/slap_003.gif",
        "https://cdn.nekos.life/slap/slap_004.gif",
        "https://cdn.nekos.life/slap/slap_005.gif",
        "https://cdn.nekos.life/slap/slap_006.gif",
        "https://cdn.nekos.life/slap/slap_007.gif",
        "https://cdn.nekos.life/slap/slap_008.gif",
        "https://cdn.nekos.life/slap/slap_009.gif",
        "https://cdn.nekos.life/slap/slap_010.gif",
        "https://cdn.nekos.life/slap/slap_011.gif",
        "https://cdn.nekos.life/slap/slap_012.gif",
    ],
    "cuddle": [
        "https://cdn.nekos.life/cuddle/cuddle_001.gif",
        "https://cdn.nekos.life/cuddle/cuddle_002.gif",
        "https://cdn.nekos.life/cuddle/cuddle_003.gif",
        "https://cdn.nekos.life/cuddle/cuddle_004.gif",
        "https://cdn.nekos.life/cuddle/cuddle_005.gif",
        "https://cdn.nekos.life/cuddle/cuddle_006.gif",
        "https://cdn.nekos.life/cuddle/cuddle_007.gif",
        "https://cdn.nekos.life/cuddle/cuddle_008.gif",
        "https://cdn.nekos.life/cuddle/cuddle_009.gif",
        "https://cdn.nekos.life/cuddle/cuddle_010.gif",
        "https://cdn.nekos.life/cuddle/cuddle_011.gif",
        "https://cdn.nekos.life/cuddle/cuddle_012.gif",
    ],
    "feed": [
        "https://cdn.nekos.life/feed/feed_001.gif",
        "https://cdn.nekos.life/feed/feed_002.gif",
        "https://cdn.nekos.life/feed/feed_003.gif",
        "https://cdn.nekos.life/feed/feed_004.gif",
        "https://cdn.nekos.life/feed/feed_005.gif",
        "https://cdn.nekos.life/feed/feed_006.gif",
        "https://cdn.nekos.life/feed/feed_007.gif",
        "https://cdn.nekos.life/feed/feed_008.gif",
        "https://cdn.nekos.life/feed/feed_009.gif",
        "https://cdn.nekos.life/feed/feed_010.gif",
        "https://cdn.nekos.life/feed/feed_011.gif",
        "https://cdn.nekos.life/feed/feed_012.gif",
    ],
    "tickle": [
        "https://cdn.nekos.life/tickle/tickle_001.gif",
        "https://cdn.nekos.life/tickle/tickle_002.gif",
        "https://cdn.nekos.life/tickle/tickle_003.gif",
        "https://cdn.nekos.life/tickle/tickle_004.gif",
        "https://cdn.nekos.life/tickle/tickle_005.gif",
        "https://cdn.nekos.life/tickle/tickle_006.gif",
        "https://cdn.nekos.life/tickle/tickle_007.gif",
        "https://cdn.nekos.life/tickle/tickle_008.gif",
        "https://cdn.nekos.life/tickle/tickle_009.gif",
        "https://cdn.nekos.life/tickle/tickle_010.gif",
        "https://cdn.nekos.life/tickle/tickle_011.gif",
        "https://cdn.nekos.life/tickle/tickle_012.gif",
    ],
    "smug": [
        "https://cdn.nekos.life/smug/smug_001.gif",
        "https://cdn.nekos.life/smug/smug_002.gif",
        "https://cdn.nekos.life/smug/smug_003.gif",
        "https://cdn.nekos.life/smug/smug_004.gif",
        "https://cdn.nekos.life/smug/smug_005.gif",
        "https://cdn.nekos.life/smug/smug_006.gif",
        "https://cdn.nekos.life/smug/smug_007.gif",
        "https://cdn.nekos.life/smug/smug_009.gif",
        "https://cdn.nekos.life/smug/smug_010.gif",
        "https://cdn.nekos.life/smug/smug_011.gif",
        "https://cdn.nekos.life/smug/smug_012.gif",
        "https://cdn.nekos.life/smug/smug_013.gif",
    ],
    "spank": [
        "https://cdn.nekos.life/spank/13606.gif",
        "https://cdn.nekos.life/spank/13607.gif",
        "https://cdn.nekos.life/spank/13608.gif",
        "https://cdn.nekos.life/spank/13609.gif",
        "https://cdn.nekos.life/spank/13610.gif",
        "https://cdn.nekos.life/spank/13611.gif",
    ],
}

# Acciones con GIF (campo "pool") o solo texto (sin "pool").
# {actor} = quien escribe, {target} = a quien se dirige.
ACTION_COMMANDS: Dict[str, Dict[str, Any]] = {
    # ------------------------- Con GIF aleatorio -------------------------
    "abrazar": {
        "aliases": ["hug"],
        "pool": "hug",
        "texts": [
            "🤗 <b>{actor}</b> le dio un abrazo bien fuerte a <b>{target}</b>.",
            "🫂 <b>{target}</b> recibió un abrazo enorme de <b>{actor}</b>. ¡Qué bonito!",
            "💕 <b>{actor}</b> abrazó a <b>{target}</b> con todo el cariño.",
        ],
    },
    "acurrucar": {
        "aliases": ["cuddle"],
        "pool": "cuddle",
        "texts": [
            "🫂 <b>{actor}</b> se acurrucó con <b>{target}</b>.",
            "🥰 <b>{actor}</b> y <b>{target}</b> se acurrucaron un ratito.",
            "💤 <b>{actor}</b> se quedó acurrucado con <b>{target}</b>. ¡Qué paz!",
        ],
    },
    "besar": {
        "aliases": ["kiss"],
        "pool": "kiss",
        "texts": [
            "💋 <b>{actor}</b> le dio un beso a <b>{target}</b>.",
            "😘 <b>{actor}</b> besó a <b>{target}</b> sin previo aviso.",
            "💋 <b>{target}</b> recibió un beso de <b>{actor}</b>.",
        ],
    },
    "besito": {
        "aliases": ["peck"],
        "pool": "kiss",
        "texts": [
            "😚 <b>{actor}</b> le dio un besito cariñoso a <b>{target}</b>.",
            "😗 <b>{actor}</b> mandó un besito a <b>{target}</b>.",
        ],
    },
    "acariciar": {
        "aliases": ["pat"],
        "pool": "pat",
        "texts": [
            "🤗 <b>{actor}</b> acarició la cabeza de <b>{target}</b>.",
            "🫳 <b>{actor}</b> le acarició el pelo a <b>{target}</b>.",
            "😊 <b>{target}</b> fue acariciado por <b>{actor}</b>.",
        ],
    },
    "cachetear": {
        "aliases": ["slap"],
        "pool": "slap",
        "texts": [
            "👋 <b>{actor}</b> le soltó una cachetada a <b>{target}</b>.",
            "🫢 <b>{target}</b> recibió una cachetada de <b>{actor}</b>.",
            "👋 ¡Pum! <b>{actor}</b> cacheteó a <b>{target}</b>.",
        ],
    },
    "cosquillas": {
        "aliases": ["tickle"],
        "pool": "tickle",
        "texts": [
            "😆 <b>{actor}</b> le hizo cosquillas a <b>{target}</b>.",
            "🤭 <b>{target}</b> no aguantó las cosquillas de <b>{actor}</b>.",
        ],
    },
    "dar_comida": {
        "aliases": ["feed"],
        "pool": "feed",
        "texts": [
            "🍰 <b>{actor}</b> le dio de comer a <b>{target}</b>.",
            "😋 <b>{actor}</b> alimentó a <b>{target}</b> con cariño.",
        ],
    },
    "sonrisilla": {
        "aliases": ["smug"],
        "pool": "smug",
        "texts": [
            "😏 <b>{actor}</b> le lanzó una sonrisilla a <b>{target}</b>.",
            "😼 <b>{actor}</b> sonríe con cara de pícara a <b>{target}</b>.",
        ],
    },
    "nalguear": {
        "aliases": ["spank"],
        "pool": "spank",
        "texts": [
            "🍑 <b>{actor}</b> le dio una nalgada a <b>{target}</b>.",
            "😳 <b>{target}</b> recibió una nalgada de <b>{actor}</b>.",
        ],
    },
    "consolar": {
        "aliases": ["comfort"],
        "pool": "hug",
        "texts": [
            "🥺 <b>{actor}</b> abrazó a <b>{target}</b> para consolarlo.",
            "🫂 Ánimo, <b>{target}</b>. <b>{actor}</b> está contigo.",
        ],
    },
    # ------------------------- Acciones de texto -------------------------
    "bailar": {
        "aliases": ["dance"],
        "texts": [
            "💃 <b>{actor}</b> invita a <b>{target}</b> a bailar 🎶",
            "🕺 ¡A bailar! <b>{actor}</b> y <b>{target}</b> toman la pista ♪",
            "🎶 <b>{actor}</b> baila con <b>{target}</b> └(・。・)┐♪",
        ],
    },
    "llorar": {
        "aliases": ["cry"],
        "texts": [
            "😢 <b>{actor}</b> llora un ratito...",
            "😭 <b>{actor}</b> se largó a llorar. <b>{target}</b>, dale un abrazo.",
            "💧 <b>{actor}</b> está llorando (╥﹏╥)",
        ],
    },
    "morder": {
        "aliases": ["bite"],
        "texts": [
            "😬 <b>{actor}</b> mordió a <b>{target}</b>.",
            "🦷 ¡Ñam! <b>{actor}</b> mordisqueó a <b>{target}</b>.",
        ],
    },
    "tocar": {
        "aliases": ["poke"],
        "texts": [
            "👉 <b>{actor}</b> tocó a <b>{target}</b> para llamar su atención.",
            "🫵 <b>{actor}</b> le tocó el hombro a <b>{target}</b>.",
        ],
    },
    "saludar": {
        "aliases": ["wave"],
        "texts": [
            "👋 <b>{actor}</b> saluda a <b>{target}</b> con la mano.",
            "😄 ¡Hola, <b>{target}</b>! Saludos de <b>{actor}</b>.",
        ],
    },
    "guinar": {
        "aliases": ["wink"],
        "texts": [
            "😉 <b>{actor}</b> le guiñó un ojo a <b>{target}</b>.",
            "🫣 <b>{actor}</b> guiña a <b>{target}</b>... ¿qué querrá?",
        ],
    },
    "sonreir": {
        "aliases": ["smile"],
        "texts": [
            "😊 <b>{actor}</b> le sonríe a <b>{target}</b>.",
            "😁 Sonrisa de oreja a oreja por parte de <b>{actor}</b>.",
        ],
    },
    "feliz": {
        "aliases": ["happy"],
        "texts": [
            "🥰 <b>{actor}</b> está feliz gracias a <b>{target}</b>.",
            "🎉 ¡Qué alegría! <b>{actor}</b> está que no cabe en sí.",
        ],
    },
    "dar_mano": {
        "aliases": ["handhold"],
        "texts": [
            "🤝 <b>{actor}</b> y <b>{target}</b> se dieron la mano.",
            "🫱‍🫲 Trato hecho: <b>{actor}</b> y <b>{target}</b>.",
        ],
    },
    "choca5": {
        "aliases": ["highfive"],
        "texts": [
            "✋ ¡Choca esos cinco! <b>{actor}</b> y <b>{target}</b>.",
            "🖐️ <b>{actor}</b> chocó los cinco con <b>{target}</b>.",
        ],
    },
    "molestar": {
        "aliases": ["bully"],
        "texts": [
            "😈 <b>{actor}</b> está molestando a <b>{target}</b>.",
            "🙃 <b>{actor}</b> no deja en paz a <b>{target}</b>.",
        ],
    },
    "patear": {
        "aliases": ["kick"],
        "texts": [
            "🦶 <b>{actor}</b> le metió una patada a <b>{target}</b>.",
            "🦵 ¡Pum! Patada de <b>{actor}</b> a <b>{target}</b>.",
        ],
    },
    "matar": {
        "aliases": ["kill"],
        "texts": [
            "⚔️ <b>{actor}</b> derrotó a <b>{target}</b> en combate.",
            "💀 <b>{target}</b> fue vencido por <b>{actor}</b> (era en un juego, claro).",
        ],
    },
    "lanzar": {
        "aliases": ["yeet"],
        "texts": [
            "🚀 <b>{actor}</b> lanzó a <b>{target}</b> por los aires.",
            "🪃 ¡Yeet! <b>{actor}</b> lanzó a <b>{target}</b>.",
        ],
    },
    "bonk": {
        "aliases": [],
        "texts": [
            "🔨 ¡Bonk! <b>{actor}</b> castigó a <b>{target}</b>.",
            "🏏 <b>{actor}</b> le dio un bonk a <b>{target}</b>.",
        ],
    },
    "cringe": {
        "aliases": ["verguenza_ajena"],
        "texts": [
            "😬 <b>{actor}</b> sintió vergüenza ajena por <b>{target}</b>.",
            "🫣 <b>{target}</b> provocó cringe en <b>{actor}</b>.",
        ],
    },
    # ------------------------- Solo adultos (opt-in por grupo) -------------------------
    "lamer": {
        "aliases": ["lick"],
        "nsfw": True,
        "gifs": [
            "CgACAgEAAyEFAAMBZqFHewAD3msVGHLozlWnc8ODXDIfT_mRtAJ6AAJSBwAC3VABRYuDIb-K2pt6PQQ",
            "CgACAgEAAyEFAAMBZqFHewAD4WsVGIJi-bpvFoDsW8Tn9YPgDUjOAAJLBwAC3VABRWqDruhlzgAB2j0E",
            "CgACAgEAAyEFAAMBZqFHewAD5WsVGI9Lv9ZkasmA-V7sdNy_4klIAAJNBwAC3VABRZ0Fl3vEtcrSPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD52sVGKE5i-HHuuCPEmNVTF4XYeUyAAJWBwAC3VABRV2oPnKdW20nPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD6msVGKtQXj6PNN1V_quraZIoBUG5AAJOBwAC3VABReYQiLCcvLB3PQQ",
            "CgACAgEAAyEFAAMBZqFHewAD7WsVGLNEk2TiHvkoo0nMEFz7ICy2AAJZBwAC3VABRc_QVSw_ENCmPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD72sVGLuhZRtbVFnXLuJQ84y_hjqcAAJVBwAC3VABRark5yFDWCEMPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD8WsVGMGUxdiaPdkO_93JLdgxdDaUAAJbBwAC3VABRSV_VmJOoh3IPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD82sVGM5WiNShd4i3S4JMZ3m6ybwgAAJUBwAC3VABRaX30Is0UDKEPQQ",
            "CgACAgEAAyEFAAMBZqFHewAD4WsVGIJi-bpvFoDsW8Tn9YPgDUjOAAJLBwAC3VABRWqDruhlzgAB2j0E",
            "CgACAgEAAyEFAAMBZqFHewAD_msVGOfYoduRLrEdt8vx7y4Ty0qiAAJPBwAC3VABRQti4Fd1YO40PQQ",
        ],
        "texts": [
            "👅 <b>{actor}</b> le dio un buen lametón a <b>{target}</b>.",
            "😏 <b>{actor}</b> comenzó a lamer a <b>{target}</b> sin piedad.",
            "🔥 <b>{target}</b> se estremeció con la lengua de <b>{actor}</b>.",
        ],
    },
    "coger": {
        "aliases": ["fuck"],
        "nsfw": True,
        "gifs": [
            "CgACAgEAAyEFAAMBZqFHewADWGsVDEc-Aqva6_KigL1JqQ8jeh06AALtEAACjkupRJgTTd08OtnBPQQ",
            "CgACAgEAAyEFAAMBZqFHewADUmsVC7dJB9Ou35p80D1C-bsdS3HwAALoEAACjkupRNCJ4VN4k_YUPQQ",
            "CgACAgEAAyEFAAMBZqFHewADU2sVC_EXRPh-tG47EuGuVtPIkgGaAALqEAACjkupREmoHa5-SSXbPQQ",
            "CgACAgEAAyEFAAMBZqFHewADVGsVC_JiLRi5bpIlvARlnHjWRPUOAALrEAACjkupRPFXFoAIjyMsPQQ",
            "CgACAgEAAyEFAAMBZqFHewADVWsVDERXI0KBaiB4cwABrG5VAAHjR-YAAuwQAAKOS6lECpeGUyYasdY9BA",
            "CgACAgEAAyEFAAMBZqFHewADWWsVDEgJI3Vx0u1OQ7LgHMOauw41AALuEAACjkupRGuMP4HKlkm1PQQ",
            "CgACAgEAAyEFAAMBZqFHewADWmsVDElMjE0ItGoX157rvnOU6IuEAALvEAACjkupRETFpu7C6o6mPQQ",
            "CgACAgEAAyEFAAMBZqFHewADW2sVDEu81XvWP53BDE8kVkCT51X7AALwEAACjkupRJimMpw967bqPQQ",
            "CgACAgEAAyEFAAMBZqFHewADXGsVDExK21-1UZaBOLa8CJJHNiiXAALxEAACjkupREBg1MUOXmUwPQQ",
            "CgACAgEAAyEFAAMBZqFHewADXWsVDE7z21Oi-UZx62smKeatQOTMAALyEAACjkupRN1ibD4YzkKpPQQ",
            "CgACAgEAAyEFAAMBZqFHewADXmsVDFIZn-xFsZKEJco1gm5VSql5AALzEAACjkupRDrywNTsqfwQPQQ",
            "CgACAgEAAyEFAAMBZqFHewADX2sVDFSjZMio5FV92G88CFRsxxDFAAL0EAACjkupRE8AAbm4nfVeIT0E",
            "CgACAgEAAyEFAAMBZqFHewADYGsVDFQpUKSQckDOs2B7uRjan-jnAAL1EAACjkupRCzh9nAcR7tUPQQ",
        ],
        "texts": [
            "😈 <b>{actor}</b> cogió a <b>{target}</b> con ganas y sin aviso.",
            "🔥 <b>{actor}</b> le dio duro a <b>{target}</b> toda la noche.",
            "💦 <b>{target}</b> no aguantó las ganas de <b>{actor}</b>.",
        ],
    },
    "correrse": {
        "aliases": ["cum"],
        "nsfw": True,
        "gifs": [
            "CgACAgEAAyEFAAMBZqFHewADkmsVEwyyfpzdnOq47n0chwtLzONzAAK4BwAChKUQRSIk_ff-p_PPPQQ",
            "CgACAgEAAyEFAAMBZqFHewADlWsVFFvxsGVlR2ThFFDqtwI1SzHDAALVBwAChKUQRRuITTSzjTr2PQQ",
            "CgACAgEAAyEFAAMBZqFHewADl2sVFGJZzdcrlsoAASL2umRGEtotywACuwcAAoSlEEX3yOAUi5azzz0E",
            "CgACAgEAAyEFAAMBZqFHewADmmsVFGzmjNUTUKjC2xj96fAP8lsKAAK5BwAChKUQRTUTWtPGwGx9PQQ",
            "CgACAgEAAyEFAAMBZqFHewADnGsVFLyd4ktxkTIVWwIxgHrQOIotAALcBwAChKUQRa5NjM8xKDBkPQQ",
            "CgACAgEAAyEFAAMBZqFHewADoWsVFMNEs1R2w4rMqnrf-Y7xBdgyAALhBwAChKUQReY7Z3lmNedPPQQ",
            "CgACAgEAAyEFAAMBZqFHewADpWsVFMybeERhYFyLfi0ktxri5xXMAALUBwAChKUQRdbHsMxYDbPpPQQ",
            "CgACAgEAAyEFAAMBZqFHewADtmsVFNscPM7ZyvTWGT_C516Dtgk3AALZBwAChKUQRQk42lVD6xHZPQQ",
            "CgACAgEAAyEFAAMBZqFHewADuWsVFON3qs-vNgkU0ZHGtcdhLnDBAALjBwAChKUQRbFgF2uQahDzPQQ",
            "CgACAgEAAyEFAAMBZqFHewADu2sVFOsn-inIT41P8jk5twnqq5_GAALbBwAChKUQRYZgIiSmcRTMPQQ",
        ],
        "texts": [
            "💦 <b>{actor}</b> se vino sobre <b>{target}</b>.",
            "🔥 <b>{actor}</b> le dio todo a <b>{target}</b> sin aviso.",
        ],
    },
}

# Alias en inglés para no romper hábitos o enlaces antiguos.
ACTION_ALIASES: Dict[str, str] = {
    alias: name
    for name, cfg in ACTION_COMMANDS.items()
    for alias in cfg.get("aliases", [])
}

# Textos de las acciones según el idioma del grupo (/idioma). Si falta la
# traducción de una acción, se usan los textos en español de ACTION_COMMANDS.
ACTION_TEXTS_I18N: Dict[str, Dict[str, List[str]]] = {
    "en": {
        "abrazar": [
            "🤗 <b>{actor}</b> gave <b>{target}</b> a big, warm hug.",
            "🫂 <b>{target}</b> got a huge hug from <b>{actor}</b>. Aww!",
        ],
        "acurrucar": [
            "🫂 <b>{actor}</b> snuggled up with <b>{target}</b>.",
            "🥰 <b>{actor}</b> and <b>{target}</b> cuddled for a while.",
        ],
        "besar": [
            "💋 <b>{actor}</b> gave <b>{target}</b> a kiss.",
            "😘 <b>{actor}</b> kissed <b>{target}</b> out of nowhere.",
        ],
        "besito": [
            "😚 <b>{actor}</b> gave <b>{target}</b> a little peck.",
            "😗 <b>{actor}</b> blew a kiss to <b>{target}</b>.",
        ],
        "acariciar": [
            "🤗 <b>{actor}</b> patted <b>{target}</b> on the head.",
            "🫳 <b>{actor}</b> stroked <b>{target}</b>'s hair.",
        ],
        "cachetear": [
            "👋 <b>{actor}</b> slapped <b>{target}</b>.",
            "🫢 <b>{target}</b> got a slap from <b>{actor}</b>.",
            "👋 Bam! <b>{actor}</b> slapped <b>{target}</b>.",
        ],
        "cosquillas": [
            "😆 <b>{actor}</b> tickled <b>{target}</b>.",
            "🤭 <b>{target}</b> couldn't handle <b>{actor}</b>'s tickles.",
        ],
        "dar_comida": [
            "🍰 <b>{actor}</b> fed <b>{target}</b>.",
            "😋 <b>{actor}</b> lovingly fed <b>{target}</b>.",
        ],
        "sonrisilla": [
            "😏 <b>{actor}</b> gave <b>{target}</b> a sly smile.",
            "😼 <b>{actor}</b> smirks mischievously at <b>{target}</b>.",
        ],
        "nalguear": [
            "🍑 <b>{actor}</b> gave <b>{target}</b> a spank.",
            "😳 <b>{target}</b> got a spank from <b>{actor}</b>.",
        ],
        "consolar": [
            "🥺 <b>{actor}</b> hugged <b>{target}</b> to comfort them.",
            "🫂 Cheer up, <b>{target}</b>. <b>{actor}</b> is here for you.",
        ],
        "bailar": [
            "💃 <b>{actor}</b> invites <b>{target}</b> to dance 🎶",
            "🕺 Let's dance! <b>{actor}</b> and <b>{target}</b> hit the floor ♪",
            "🎶 <b>{actor}</b> dances with <b>{target}</b> └(・。・)┐♪",
        ],
        "llorar": [
            "😢 <b>{actor}</b> cries for a bit...",
            "😭 <b>{actor}</b> burst into tears. <b>{target}</b>, give them a hug.",
            "💧 <b>{actor}</b> is crying (╥﹏╥)",
        ],
        "morder": [
            "😬 <b>{actor}</b> bit <b>{target}</b>.",
            "🦷 Chomp! <b>{actor}</b> nibbled on <b>{target}</b>.",
        ],
        "tocar": [
            "👉 <b>{actor}</b> poked <b>{target}</b> to get their attention.",
            "🫵 <b>{actor}</b> tapped <b>{target}</b> on the shoulder.",
        ],
        "saludar": [
            "👋 <b>{actor}</b> waves at <b>{target}</b>.",
            "😄 Hi, <b>{target}</b>! Greetings from <b>{actor}</b>.",
        ],
        "guinar": [
            "😉 <b>{actor}</b> winked at <b>{target}</b>.",
            "🫣 <b>{actor}</b> winks at <b>{target}</b>... what could that mean?",
        ],
        "sonreir": [
            "😊 <b>{actor}</b> smiles at <b>{target}</b>.",
            "😁 Big grin from <b>{actor}</b>.",
        ],
        "feliz": [
            "🥰 <b>{actor}</b> is happy thanks to <b>{target}</b>.",
            "🎉 Yay! <b>{actor}</b> is over the moon.",
        ],
        "dar_mano": [
            "🤝 <b>{actor}</b> and <b>{target}</b> shook hands.",
            "🫱🫲 Deal! <b>{actor}</b> and <b>{target}</b>.",
        ],
        "choca5": [
            "✋ High five! <b>{actor}</b> and <b>{target}</b>.",
            "🖐️ <b>{actor}</b> high-fived <b>{target}</b>.",
        ],
        "molestar": [
            "😈 <b>{actor}</b> is teasing <b>{target}</b>.",
            "🙃 <b>{actor}</b> won't leave <b>{target}</b> alone.",
        ],
        "patear": [
            "🦶 <b>{actor}</b> kicked <b>{target}</b>.",
            "🦵 Bam! Kick from <b>{actor}</b> to <b>{target}</b>.",
        ],
        "matar": [
            "⚔️ <b>{actor}</b> defeated <b>{target}</b> in battle.",
            "💀 <b>{target}</b> was beaten by <b>{actor}</b> (in a game, of course).",
        ],
        "lanzar": [
            "🚀 <b>{actor}</b> launched <b>{target}</b> into the air.",
            "🪃 Yeet! <b>{actor}</b> threw <b>{target}</b>.",
        ],
        "bonk": [
            "🔨 Bonk! <b>{actor}</b> bonked <b>{target}</b>.",
            "🏏 <b>{actor}</b> gave <b>{target}</b> a bonk.",
        ],
        "cringe": [
            "😬 <b>{actor}</b> cringed at <b>{target}</b>.",
            "🫣 <b>{target}</b> made <b>{actor}</b> cringe.",
        ],
        "lamer": [
            "👅 <b>{actor}</b> gave <b>{target}</b> a big lick.",
            "😏 <b>{actor}</b> started licking <b>{target}</b> mercilessly.",
        ],
        "coger": [
            "😈 <b>{actor}</b> grabbed <b>{target}</b> with no warning.",
            "🔥 <b>{actor}</b> went all in on <b>{target}</b>.",
        ],
        "correrse": [
            "💦 <b>{actor}</b> finished all over <b>{target}</b>.",
            "🔥 <b>{actor}</b> gave <b>{target}</b> everything with no warning.",
        ],
    },
    "pt": {
        "abrazar": [
            "🤗 <b>{actor}</b> deu um abraço apertado em <b>{target}</b>.",
            "🫂 <b>{target}</b> recebeu um abraço enorme de <b>{actor}</b>. Que fofo!",
        ],
        "acurrucar": [
            "🫂 <b>{actor}</b> se aconchegou com <b>{target}</b>.",
            "🥰 <b>{actor}</b> e <b>{target}</b> ficaram aconchegados por um tempo.",
        ],
        "besar": [
            "💋 <b>{actor}</b> deu um beijo em <b>{target}</b>.",
            "😘 <b>{actor}</b> beijou <b>{target}</b> sem aviso.",
        ],
        "besito": [
            "😚 <b>{actor}</b> deu um beijinho carinhoso em <b>{target}</b>.",
            "😗 <b>{actor}</b> mandou um beijinho para <b>{target}</b>.",
        ],
        "acariciar": [
            "🤗 <b>{actor}</b> acariciou a cabeça de <b>{target}</b>.",
            "🫳 <b>{actor}</b> acariciou o cabelo de <b>{target}</b>.",
        ],
        "cachetear": [
            "👋 <b>{actor}</b> deu uma tapa em <b>{target}</b>.",
            "🫢 <b>{target}</b> recebeu uma tapa de <b>{actor}</b>.",
            "👋 Pum! <b>{actor}</b> deu um tapa em <b>{target}</b>.",
        ],
        "cosquillas": [
            "😆 <b>{actor}</b> fez cócegas em <b>{target}</b>.",
            "🤭 <b>{target}</b> não aguentou as cócegas de <b>{actor}</b>.",
        ],
        "dar_comida": [
            "🍰 <b>{actor}</b> deu de comer a <b>{target}</b>.",
            "😋 <b>{actor}</b> alimentou <b>{target}</b> com carinho.",
        ],
        "sonrisilla": [
            "😏 <b>{actor}</b> lançou um sorrisinho para <b>{target}</b>.",
            "😼 <b>{actor}</b> sorri de forma marota para <b>{target}</b>.",
        ],
        "nalguear": [
            "🍑 <b>{actor}</b> deu um tapa na bunda de <b>{target}</b>.",
            "😳 <b>{target}</b> recebeu uma palmada de <b>{actor}</b>.",
        ],
        "consolar": [
            "🥺 <b>{actor}</b> abraçou <b>{target}</b> para consolar.",
            "🫂 Força, <b>{target}</b>. <b>{actor}</b> está com você.",
        ],
        "bailar": [
            "💃 <b>{actor}</b> convida <b>{target}</b> para dançar 🎶",
            "🕺 Vamos dançar! <b>{actor}</b> e <b>{target}</b> ocupam a pista ♪",
            "🎶 <b>{actor}</b> dança com <b>{target}</b> └(・。・)┐♪",
        ],
        "llorar": [
            "😢 <b>{actor}</b> chora um pouco...",
            "😭 <b>{actor}</b> começou a chorar. <b>{target}</b>, dê um abraço.",
            "💧 <b>{actor}</b> está chorando (╥﹏╥)",
        ],
        "morder": [
            "😬 <b>{actor}</b> mordeu <b>{target}</b>.",
            "🦷 Ñam! <b>{actor}</b> deu uma mordidinha em <b>{target}</b>.",
        ],
        "tocar": [
            "👉 <b>{actor}</b> tocou <b>{target}</b> para chamar a atenção.",
            "🫵 <b>{actor}</b> tocou no ombro de <b>{target}</b>.",
        ],
        "saludar": [
            "👋 <b>{actor}</b> acena para <b>{target}</b>.",
            "😄 Olá, <b>{target}</b>! Saudações de <b>{actor}</b>.",
        ],
        "guinar": [
            "😉 <b>{actor}</b> piscou para <b>{target}</b>.",
            "🫣 <b>{actor}</b> pisca para <b>{target}</b>... o que será que quer?",
        ],
        "sonreir": [
            "😊 <b>{actor}</b> sorri para <b>{target}</b>.",
            "😁 Sorriso de orelha a orelha de <b>{actor}</b>.",
        ],
        "feliz": [
            "🥰 <b>{actor}</b> está feliz por causa de <b>{target}</b>.",
            "🎉 Que alegria! <b>{actor}</b> está nas nuvens.",
        ],
        "dar_mano": [
            "🤝 <b>{actor}</b> e <b>{target}</b> se deram as mãos.",
            "🫱🫲 Fechado! <b>{actor}</b> e <b>{target}</b>.",
        ],
        "choca5": [
            "✋ Toca esses cinco! <b>{actor}</b> e <b>{target}</b>.",
            "🖐️ <b>{actor}</b> deu um high five em <b>{target}</b>.",
        ],
        "molestar": [
            "😈 <b>{actor}</b> está perturbando <b>{target}</b>.",
            "🙃 <b>{actor}</b> não deixa <b>{target}</b> em paz.",
        ],
        "patear": [
            "🦶 <b>{actor}</b> deu uma chutada em <b>{target}</b>.",
            "🦵 Pum! Chute de <b>{actor}</b> em <b>{target}</b>.",
        ],
        "matar": [
            "⚔️ <b>{actor}</b> derrotou <b>{target}</b> em combate.",
            "💀 <b>{target}</b> foi vencido por <b>{actor}</b> (era num jogo, claro).",
        ],
        "lanzar": [
            "🚀 <b>{actor}</b> lançou <b>{target}</b> pelos ares.",
            "🪃 Yeet! <b>{actor}</b> lançou <b>{target}</b>.",
        ],
        "bonk": [
            "🔨 Bonk! <b>{actor}</b> castigou <b>{target}</b>.",
            "🏏 <b>{actor}</b> deu um bonk em <b>{target}</b>.",
        ],
        "cringe": [
            "😬 <b>{actor}</b> sentiu vergonha alheia de <b>{target}</b>.",
            "🫣 <b>{target}</b> causou cringe em <b>{actor}</b>.",
        ],
        "lamer": [
            "👅 <b>{actor}</b> deu uma boa lambida em <b>{target}</b>.",
            "😏 <b>{actor}</b> começou a lamber <b>{target}</b> sem piedade.",
        ],
        "coger": [
            "😈 <b>{actor}</b> pegou <b>{target}</b> com vontade e sem aviso.",
            "🔥 <b>{actor}</b> foi fundo com <b>{target}</b>.",
        ],
        "correrse": [
            "💦 <b>{actor}</b> gozou em cima de <b>{target}</b>.",
            "🔥 <b>{actor}</b> deu tudo em <b>{target}</b> sem aviso.",
        ],
    },
}

# Utilidades rápidas (sin GIF): dados, moneda, decisiones, gritos...
BALL8_ANSWERS = [
    "Sí, totalmente ✅",
    "No lo creo ❌",
    "Las señales dicen que sí 🔮",
    "Mejor ni preguntes 😬",
    "Pregunta otra vez cuando esté de humor 😌",
    "Sin lugar a dudas ✨",
    "Mis fuentes dicen que no 📵",
    "Es muy probable 💯",
    "Yo que tú esperaría un poco ⏳",
    "¡Claro que sí! 🎉",
    "Ni lo sueñes 🙅",
    "El universo dice que tal vez 🌌",
    "Sí, pero no te confíes 😏",
    "La respuesta está dentro de ti 🧘",
]

DECIDE_ANSWERS = [
    "Sí ✅",
    "No ❌",
    "Tal vez 🤔",
    "Obvio 😏",
    "Ni de broma 🙅",
    "Pregunta otra cosa 🔮",
    "Hoy estoy indeciso 🤷",
]

SHRUGS = [
    "¯\\_(ツ)_/¯",
    "┐(´д｀)┌",
    "╮(╯▽╰)╭",
    "┐(￣ヘ￣)┌",
]

TABLE_FLIPS = [
    "╯°□°）╯︵ ┻━┻",
    "(ノಠ益ಠ)ノ彡┻━┻",
    "┻━┻ ︵ヽ(`Д´)ﾉ︵ ┻━┻",
]


@admin_only
async def cmd_nsfw_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    ensure_chat(chat.id)
    if not context.args:
        actual = bool(ensure_chat(chat.id).get("nsfw_enabled"))
        estado = "activado ✅" if actual else "desactivado ❌"
        await msg.reply_text(
            f"🔞 Contenido para adultos: {estado}\n"
            "Cambia el estado con <code>/modo_adulto on</code> o "
            "<code>/modo_adulto off</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    arg = context.args[0].lower()
    if arg not in ("on", "off", "true", "false", "1", "0", "activar", "desactivar"):
        await msg.reply_text(
            "Uso: <code>/modo_adulto on|off</code>", parse_mode=ParseMode.HTML
        )
        return
    enabled = arg in ("on", "true", "1", "activar")
    set_chat_setting(chat.id, nsfw_enabled=enabled)
    estado = "activado" if enabled else "desactivado"
    await msg.reply_text(f"🔞 Contenido para adultos {estado} en este chat.")

ACTION_COOLDOWN_SECONDS = 10
_action_cooldown: Dict[Tuple[int, int], float] = {}


async def cmd_action_gif(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("Estos comandos son para grupos. 🎉")
        return

    source = msg.text or msg.caption or ""
    raw_cmd = source.split()[0].lstrip("/").split("@")[0].lower()
    raw_cmd = ACTION_ALIASES.get(raw_cmd, raw_cmd)
    if is_command_disabled(chat.id, raw_cmd):
        return

    cfg = ACTION_COMMANDS.get(raw_cmd)
    if not cfg:
        return

    # Cooldown para que no se spammee el GIF.
    key = (chat.id, user.id)
    ahora = time.monotonic()
    ultimo = _action_cooldown.get(key, 0.0)
    if ahora - ultimo < ACTION_COOLDOWN_SECONDS:
        return
    if len(_action_cooldown) > 5000:
        _action_cooldown.clear()
    _action_cooldown[key] = ahora

    if cfg.get("nsfw"):
        settings = ensure_chat(chat.id)
        if not bool(settings.get("nsfw_enabled")):
            await msg.reply_text(
                "🔞 Los comandos para adultos están desactivados en este chat. "
                "Usa <code>/modo_adulto on</code> para activarlos.",
                parse_mode=ParseMode.HTML,
            )
            return

    # Etiquetas HTML clicables para quien ejecuta y para el objetivo del comando.
    actor = _format_user_mention(user)
    target = resolve_target(update, context)
    lang = str(ensure_chat(chat.id).get("lang") or "es")
    textos = ACTION_TEXTS_I18N.get(lang, {}).get(raw_cmd) or cfg["texts"]
    caption_tpl = random.choice(textos)
    caption = caption_tpl.format(actor=actor, target=target)

    # GIF aleatorio del pool; si no hay (o falla el envío), manda solo el texto.
    pool_name = cfg.get("pool")
    gifs = GIF_POOLS.get(pool_name, []) if pool_name else list(cfg.get("gifs") or [])
    gif = random.choice(gifs) if gifs else None
    if gif:
        try:
            await msg.reply_animation(
                animation=gif,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:  # noqa: BLE001 - GIF caído o inaccesible
            logger.warning("No se pudo enviar el GIF %s: %s", gif, exc)
    await reply_html(msg, caption)


async def cmd_fun_utils(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Utilidades rápidas de diversión: dado, moneda, decisiones, gritos..."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    source = msg.text or msg.caption or ""
    cmd = source.split()[0].lstrip("/").split("@")[0].lower()
    if is_command_disabled(chat.id, cmd):
        return
    parts = source.split(None, 1)
    args_text = parts[1].strip() if len(parts) > 1 else ""
    nombre = _format_user_mention(user)

    if cmd in ("dado", "roll"):
        caras = 6
        if args_text.isdigit() and 2 <= int(args_text) <= 100:
            caras = int(args_text)
        await reply_html(
            msg,
            f"🎲 <b>{nombre}</b> tiró el dado: salió <b>{random.randint(1, caras)}</b>.",
        )
    elif cmd in ("moneda", "toss"):
        cara = random.choice(["cara", "cruz"])
        emoji = "🌕" if cara == "cara" else "🌑"
        await reply_html(msg, f"🪙 La moneda giró... {emoji} ¡salió <b>{cara}</b>!")
    elif cmd in ("decidir", "decide"):
        sobre = f" sobre «{html.escape(args_text)}»" if args_text else ""
        await reply_html(
            msg,
            f"🤔 <b>{nombre}</b> pregunta{sobre}... mi respuesta: "
            f"<b>{random.choice(DECIDE_ANSWERS)}</b>",
        )
    elif cmd == "bola8":
        if not args_text:
            await reply_html(msg, "🔮 Uso: <code>/bola8 [tu pregunta]</code>")
            return
        await reply_html(
            msg,
            f"🎱 <b>Pregunta:</b> {html.escape(args_text)}\n"
            f"<b>La bola dice:</b> {random.choice(BALL8_ANSWERS)}",
        )
    elif cmd in ("gritar", "shout"):
        if not args_text:
            await reply_html(
                msg, "📣 Uso: <code>/gritar [lo que quieras gritar]</code>"
            )
            return
        await reply_html(
            msg,
            f"📣 <b>{nombre}</b> grita con todas sus fuerzas:\n\n"
            f"💥 <b>{html.escape(args_text.upper())}</b> 💥",
        )
    elif cmd in ("hombros", "shrug"):
        await reply_html(
            msg,
            f"🤷 <b>{nombre}</b> se encoge de hombros: <code>{random.choice(SHRUGS)}</code>",
        )
    elif cmd in ("voltear", "table"):
        await reply_html(
            msg,
            f"🙃 <b>{nombre}</b> voltea la mesa: <code>{random.choice(TABLE_FLIPS)}</code>",
        )

# ==============================================================================
# 20. CITAS
# ==============================================================================

def daily_quote_target(chat_id: int) -> int:
    """Máximo de citas de hoy para este chat (entre 3 y 5, al azar cada día).

    Es un techo, no una cuota fija: si el grupo habla poco, se publican menos
    (ver QUOTE_MIN_MSGS_PER en _auto_random_quotes).
    """
    day = int(time.time() // 86400)
    entry = _daily_quote_target.get(chat_id)
    if entry and entry[0] == day:
        return entry[1]
    target = random.randint(QUOTE_PER_DAY_MIN, QUOTE_PER_DAY_MAX)
    _daily_quote_target[chat_id] = (day, target)
    return target


async def _auto_random_quotes() -> None:
    """Citas aleatorias: 3–5 al día como máximo, según cuánto se hable en el grupo.

    Cada cita publicada «cuesta» mensajes de conversación (QUOTE_MIN_MSGS_PER):
    en un grupo tranquilo salen menos citas para no llenar el chat de stickers.
    La cita se envía siempre como respuesta a un mensaje de usuario, nunca suelta.
    """
    if bot_state.bot is None:
        return
    now = time.time()
    day = int(now // 86400)
    for chat_id, buf in list(_quote_buffer.items()):
        if not buf:
            continue
        per_day = daily_quote_target(chat_id)
        posted = _quote_posted_today(chat_id, day)
        if posted >= per_day:
            continue
        # El grupo debe haber hablado lo suficiente para merecer otra cita.
        if chat_activity_today(chat_id, day) < (posted + 1) * QUOTE_MIN_MSGS_PER:
            continue
        # No agrupar citas: mínimo 1/3 del espaciado medio entre ellas.
        min_gap = (24 * 3600 / per_day) / 3
        if now - _last_auto_quote.get(chat_id, 0) < min_gap:
            continue
        # Probabilidad por tick (cada 30 s) para lograr ~per_day citas diarias.
        if random.random() >= per_day / (24 * 60 * 2):
            continue
        # El texto citado y el mensaje al que se responde son de usuarios distintos.
        if len(buf) >= 2:
            content, target_msg = random.sample(buf, 2)
        else:
            content = target_msg = buf[0]
        avatar = await _fetch_avatar_bytes(bot_state.bot, content["user_id"])
        webp = render_quote(
            content["name"], content["username"], content["text"], avatar_bytes=avatar,
            requested_by="RemiX", command="🎲 automática",
        )
        qid = save_quote(
            chat_id, content["user_id"], content["name"], content["username"],
            content["text"],
        )
        # La cita también se guarda en el pack de citas del grupo.
        owners = [content["user_id"], target_msg.get("user_id", 0)]
        try:
            owners += list(SUDO_USERS)[:1]
        except Exception:  # noqa: BLE001
            pass
        try:
            titulo_grupo = str(ensure_chat(chat_id).get("title") or "")
        except Exception:  # noqa: BLE001
            titulo_grupo = ""
        pack = await add_quote_to_group_pack(
            bot_state.bot, chat_id, titulo_grupo, owners, webp
        )
        kb = build_quote_reaction_keyboard(qid, (0, 0, 0), pack_name=pack or "") if qid else None
        buf_io = io.BytesIO(webp)
        buf_io.name = "quote.webp"
        # Siempre como respuesta a un mensaje de usuario (si el objetivo ya no
        # se puede responder, se intenta con otros mensajes recientes del chat).
        candidatos = [target_msg] + [m for m in reversed(buf) if m is not target_msg][:4]
        sent = None
        for cand in candidatos:
            try:
                buf_io.seek(0)
                sent = await bot_state.bot.send_sticker(
                    chat_id,
                    sticker=buf_io,
                    reply_to_message_id=cand["message_id"],
                    reply_markup=kb,
                )
                break
            except TelegramError:
                continue
        if sent is None:
            continue
        _last_auto_quote[chat_id] = now
        _bump_quote_posted(chat_id)


# ---------------------------- Citas guardadas -------------------------------

_QUOTE_REACTION_COLS: Tuple[str, ...] = ("react_laugh", "react_cry", "react_angry")


def save_quote(chat_id: int, user_id: int, name: str, username: str, text: str) -> str:
    """Guarda la cita en la BD del grupo (para /buscarcita) y devuelve su id."""
    qid = hashlib.sha1(
        f"{chat_id}:{time.time()}:{random.random()}".encode()
    ).hexdigest()[:12]
    try:
        db.execute(
            "INSERT INTO quotes (id, chat_id, user_id, name, username, text, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                qid, chat_id, user_id, name[:80], username[:40],
                text[:1000], int(time.time()),
            ),
        )
    except Exception as exc:  # noqa: BLE001 — guardar citas es un extra
        logger.debug("No pude guardar la cita: %s", exc)
        return ""
    return qid


def get_quote(qid: str) -> Optional[Dict[str, Any]]:
    return db.fetchone("SELECT * FROM quotes WHERE id = %s", (qid,))


def bump_quote_reaction(qid: str, idx: int) -> List[int]:
    """Suma un voto al emoji idx y devuelve los tres contadores actualizados."""
    col = _QUOTE_REACTION_COLS[idx]
    db.execute(f"UPDATE quotes SET {col} = {col} + 1 WHERE id = %s", (qid,))
    row = db.fetchone(
        f"SELECT {', '.join(_QUOTE_REACTION_COLS)} FROM quotes WHERE id = %s", (qid,)
    )
    if not row:
        return [0, 0, 0]
    return [int(row.get(c) or 0) for c in _QUOTE_REACTION_COLS]


def set_quote_vote(qid: str, user_id: int, idx: int) -> List[int]:
    """Voto único por usuario: 1 emoji de los 3.

    - Clic en un emoji nuevo → mueve el voto (resta el anterior, suma el nuevo).
    - Clic en el emoji ya votado → retira el voto.
    Devuelve los tres contadores actualizados.
    """
    row = db.fetchone(
        f"SELECT {', '.join(_QUOTE_REACTION_COLS)} FROM quotes WHERE id = %s", (qid,)
    )
    counts = [int(row.get(c) or 0) for c in _QUOTE_REACTION_COLS] if row else [0, 0, 0]
    prev = db.fetchone(
        "SELECT emoji FROM quote_votes WHERE quote_id = %s AND user_id = %s",
        (qid, user_id),
    )
    if prev is not None and int(prev.get("emoji") or 0) == idx:
        # Ya había votado este mismo emoji: se retira el voto.
        db.execute(
            "DELETE FROM quote_votes WHERE quote_id = %s AND user_id = %s",
            (qid, user_id),
        )
        counts[idx] = max(counts[idx] - 1, 0)
    elif prev is not None:
        # Cambió de emoji: el voto se mueve de uno a otro.
        viejo = int(prev.get("emoji") or 0)
        db.execute(
            "UPDATE quote_votes SET emoji = %s WHERE quote_id = %s AND user_id = %s",
            (idx, qid, user_id),
        )
        counts[viejo] = max(counts[viejo] - 1, 0)
        counts[idx] += 1
    else:
        db.execute(
            "INSERT INTO quote_votes (quote_id, user_id, emoji) VALUES (%s, %s, %s)",
            (qid, user_id, idx),
        )
        counts[idx] += 1
    c0, c1, c2 = _QUOTE_REACTION_COLS
    db.execute(
        f"UPDATE quotes SET {c0} = %s, {c1} = %s, {c2} = %s WHERE id = %s",
        (counts[0], counts[1], counts[2], qid),
    )
    return counts


def search_quotes(chat_id: int, term: str, limit: int = 8) -> List[Dict[str, Any]]:
    """Busca citas del grupo por texto, nombre o @usuario."""
    limpio = term.lower().replace("%", "").replace("_", "")
    like = f"%{limpio}%"
    return db.fetchall(
        "SELECT * FROM quotes WHERE chat_id = %s AND ("
        "LOWER(text) LIKE %s OR LOWER(name) LIKE %s OR LOWER(username) LIKE %s"
        ") ORDER BY created_at DESC LIMIT %s",
        (chat_id, like, like, like, limit),
    )


def latest_quotes(chat_id: int, limit: int = 5) -> List[Dict[str, Any]]:
    return db.fetchall(
        "SELECT * FROM quotes WHERE chat_id = %s ORDER BY created_at DESC LIMIT %s",
        (chat_id, limit),
    )


def quotes_page(
    chat_id: int, page: int, user_id: int = 0, per: int = 5
) -> Tuple[List[Dict[str, Any]], int]:
    """(página de citas, total) para el explorador de citas del grupo."""
    where = "chat_id = %s"
    params: Tuple[Any, ...] = (chat_id,)
    if user_id:
        where += " AND user_id = %s"
        params += (user_id,)
    total = int(db.fetchone(f"SELECT COUNT(*) AS n FROM quotes WHERE {where}", params)["n"])
    rows = db.fetchall(
        f"SELECT * FROM quotes WHERE {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
        params + (per, (max(1, page) - 1) * per),
    )
    return rows, total


# ------------------------- Pack de citas del grupo --------------------------

def group_pack_name(chat_id: int, bot_username: str) -> str:
    """Nombre del pack de citas del grupo (válido para t.me/addstickers/)."""
    clean_bot = re.sub(r"[^A-Za-z0-9_]", "", bot_username or "bot")
    return f"qc{abs(int(chat_id)) % 10**10}_by_{clean_bot}"[:64]


def get_quote_pack(chat_id: int) -> Optional[Dict[str, Any]]:
    return db.fetchone("SELECT * FROM quote_packs WHERE chat_id = %s", (chat_id,))


def save_quote_pack(chat_id: int, pack_name: str, title: str, owner_id: int) -> None:
    db.execute(
        "INSERT INTO quote_packs (chat_id, pack_name, title, owner_id, created_at)"
        " VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (chat_id) DO UPDATE SET pack_name = %s, title = %s, owner_id = %s",
        (
            chat_id, pack_name, title[:64], owner_id, int(time.time()),
            pack_name, title[:64], owner_id,
        ),
    )


async def add_quote_to_group_pack(
    bot, chat_id: int, chat_title: str, owner_candidates: List[int], webp_bytes: bytes
) -> Optional[str]:
    """Sube la cita al pack de citas del grupo (creándolo si es la primera).

    Devuelve el nombre del pack o None si no se pudo (la cita se envía igual).
    El pack se crea a nombre de un usuario: se prueban los candidatos hasta
    encontrar uno que pueda ser propietario (debe haberle dado /start al bot).
    """
    row = get_quote_pack(chat_id)
    pack_name = (row or {}).get("pack_name") or group_pack_name(
        chat_id, getattr(bot, "username", "") or ""
    )
    title = (row or {}).get("title") or f"RemiX {chat_title or 'Citas'}"[:64]
    owners: List[int] = []
    if row and row.get("owner_id"):
        owners.append(int(row["owner_id"]))
    for cand in owner_candidates:
        cand = int(cand or 0)
        if cand and cand not in owners:
            owners.append(cand)
    for owner in owners:
        try:
            ref = await upload_sticker_bytes(bot, owner, webp_bytes, "static", "quote.webp")
        except Exception as exc:  # noqa: BLE001 — se prueba con el siguiente
            logger.debug("No pude subir la cita al pack (owner %s): %s", owner, exc)
            continue
        one = _make_input_sticker(ref, "💬", "static")
        if row and row.get("pack_name"):
            try:
                await _pack_add(bot, owner, pack_name, one, ref)
                save_quote_pack(chat_id, pack_name, title, owner)
                return pack_name
            except Exception as exc:  # noqa: BLE001
                logger.debug("No pude añadir la cita al pack: %s", exc)
                continue
        # Primer sticker del pack: crea el pack (o añade si ya existía).
        try:
            await _pack_create(bot, owner, pack_name, title, one, ref)
        except Exception as exc:  # noqa: BLE001
            logger.debug("No pude crear el pack de citas: %s", exc)
            try:
                await _pack_add(bot, owner, pack_name, one, ref)
            except Exception as exc2:  # noqa: BLE001
                logger.debug("Tampoco pude añadir al pack existente: %s", exc2)
                continue
        save_quote_pack(chat_id, pack_name, title, owner)
        return pack_name
    return None


async def _pack_add(bot, owner: int, pack_name: str, one, ref) -> None:
    """Añade un sticker al pack (API nueva o antigua)."""
    if one is not None:
        await bot.add_sticker_to_set(user_id=owner, name=pack_name, sticker=one)
    else:
        await bot.add_sticker_to_set(
            user_id=owner, name=pack_name, png_sticker=ref, emojis="💬"
        )


async def _pack_create(bot, owner: int, pack_name: str, title: str, one, ref) -> None:
    """Crea el pack con su primer sticker (API nueva o antigua)."""
    if one is not None:
        await bot.create_new_sticker_set(
            user_id=owner, name=pack_name, title=title, stickers=[one]
        )
    else:
        await bot.create_new_sticker_set(
            user_id=owner, name=pack_name, title=title, png_sticker=ref, emojis="💬"
        )


async def _fetch_avatar_bytes(bot, user_id: int) -> Optional[bytes]:
    """Descarga la foto de perfil del usuario (None si no tiene o si falla)."""
    if not user_id:
        return None
    try:
        photos = await bot.get_user_profile_photos(user_id, limit=1)
        if photos and photos.total_count:
            archivo = await photos.photos[0][-1].get_file()
            return bytes(await archivo.download_as_bytearray())
    except TelegramError:
        pass
    return None


# --------------------------------- Citas ------------------------------------

# Diseño fijo de la cita: bocadillos de chat sobre fondo oscuro (estilo mensajería).
QUOTE_BG = (11, 11, 20)          # fondo casi negro
QUOTE_PATTERN = (42, 42, 58)     # garabatos line-art del fondo
QUOTE_BUBBLE = (26, 26, 46)      # bocadillo de la cita
QUOTE_BUBBLE2 = (45, 52, 70)     # bocadillo del que pide la cita
QUOTE_CHIP = (61, 61, 70)        # caja de la hora
QUOTE_NAME = (255, 51, 153)      # nombre del citado (rosa magenta)
QUOTE_TEXT = (255, 255, 255)     # texto de la cita
QUOTE_SUB = (143, 143, 168)      # texto secundario (@usuario, comando)
QUOTE_AVA1 = ((255, 105, 180), (255, 182, 193))  # degradado del avatar principal
QUOTE_AVA2 = ((123, 47, 247), (224, 24, 153))    # degradado del icono de chat

_FONT_CACHE: Dict[Tuple[int, bool], Any] = {}


def _get_font(size: int, bold: bool = True) -> Any:
    from PIL import ImageFont

    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    suffix = "Bold" if bold else "Regular"
    candidates = [
        f"/usr/share/fonts/truetype/liberation/LiberationSans-{suffix}.ttf",
        f"/usr/share/fonts/truetype/dejavu/DejaVuSans{'-Bold' if bold else ''}.ttf",
        f"/usr/share/fonts/truetype/freefont/FreeSans{'Bold' if bold else ''}.ttf",
    ]
    candidates += sorted(glob.glob("/usr/share/fonts/**/*.ttf", recursive=True))[:20]
    font = None
    for path in candidates:
        try:
            font = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _text_w(draw, text: str, font) -> int:
    """Ancho de un texto con cualquier versión de Pillow."""
    try:
        return int(draw.textlength(text, font=font))
    except Exception:  # noqa: BLE001
        try:
            return int(font.getlength(text))
        except Exception:  # noqa: BLE001
            return len(text) * 12


def _wrap_text(draw, text: str, font, max_width: int, max_lines: int = 9) -> List[str]:
    """Ajusta el texto al ancho dado conservando los saltos de línea originales."""
    lines: List[str] = []
    for paragraph in text.split("\n"):
        if not paragraph.strip():
            # Línea vacía del mensaje original: se respeta.
            if lines and len(lines) < max_lines:
                lines.append("")
            continue
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}".strip()
            if _text_w(draw, trial, font) <= max_width:
                line = trial
                continue
            if line:
                lines.append(line)
            # Palabra más ancha que la línea (p. ej. CJK sin espacios): se corta.
            while _text_w(draw, word, font) > max_width and len(word) > 1:
                cut = len(word)
                while cut > 1 and _text_w(draw, word[:cut], font) > max_width:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
                if len(lines) >= max_lines:
                    lines[-1] += " …"
                    return lines
            line = word
            if len(lines) >= max_lines:
                lines[-1] += " …"
                return lines
        if line:
            lines.append(line)
        if len(lines) >= max_lines:
            lines[-1] += " …"
            return lines
    return lines


def _fit_text(draw, text: str, font, max_width: int) -> str:
    """Corta con puntos suspensivos si el texto no cabe en el ancho dado."""
    if _text_w(draw, text, font) <= max_width:
        return text
    while len(text) > 1:
        text = text[:-1]
        if _text_w(draw, text + "…", font) <= max_width:
            return text + "…"
    return "…"


def _rounded_rect(draw, box, radius: int, **kw) -> None:
    """Rectángulo redondeado (con respaldo para Pillow muy antiguo)."""
    fn = getattr(draw, "rounded_rectangle", None)
    if fn is not None:
        fn(box, radius=radius, **kw)
    else:
        draw.rectangle(box, **kw)


def _gradient_circle(size: int, c1, c2):
    """Círculo con degradado vertical y su máscara (para los avatares)."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (size, size), c1)
    d = ImageDraw.Draw(img)
    for y in range(size):
        ratio = y / size
        col = tuple(int(a + (b - a) * ratio) for a, b in zip(c1, c2))
        d.line([(0, y), (size, y)], fill=col)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    return img, mask


def render_quote(
    name: str,
    username: str,
    text: str,
    avatar_bytes: Optional[bytes] = None,
    requested_by: str = "",
    command: str = "/q",
) -> bytes:
    """Dibuja la cita como sticker WebP estilo chat (máx. 512 px).

    Fondo oscuro con garabatos line-art, avatar circular arriba a la izquierda,
    bocadillo con el nombre (rosa) y el texto (blanco), bocadillo del que pide
    la cita, icono de chat decorativo y la hora. Sin nombre de grupo.
    El texto se muestra completo y respeta los saltos de línea originales.
    """
    from PIL import Image, ImageDraw, ImageFilter, ImageOps

    W = 512
    m = 26                      # margen exterior
    av = 84                     # diámetro de los avatares
    b_x0 = m + av + 12          # el bocadillo empieza tras el avatar
    b_x1 = W - m
    pad = 20

    probe = Image.new("RGB", (8, 8))
    pdraw = ImageDraw.Draw(probe)

    # Texto de la cita: se muestra COMPLETO. Se respeta el salto de línea del
    # mensaje original y la fuente se encoge hasta que todo cabe (máx. 512 px).
    text_w = b_x1 - b_x0 - 2 * pad
    avail_h = 512 - m - 36 - 12 - 14 - av - m   # alto máximo para el texto
    lines: List[str] = []
    font_text = _get_font(34, True)
    line_h = 42
    for size_txt in (34, 30, 27, 24, 22, 20, 18):
        font_text = _get_font(size_txt, True)
        line_h = size_txt + 8
        max_lines = max(2, int(avail_h // line_h))
        lines = _wrap_text(pdraw, text, font_text, text_w, max_lines=1000)
        if len(lines) <= max_lines:
            break
    else:
        # Texto gigante (más de ~4000 caracteres): se corta al final.
        lines = _wrap_text(pdraw, text, font_text, text_w, max_lines=max_lines)

    # Disposición vertical.
    bubble_y0 = m
    name_y = bubble_y0 + 14
    text_y0 = name_y + 36
    bubble_y1 = text_y0 + len(lines) * line_h + 12
    row_y = bubble_y1 + 14                      # fila inferior (icono, hora, /q)
    H = int(max(288, min(512, row_y + av + m)))
    row_y = H - m - av

    # 1) Fondo casi negro con garabatos line-art de muy bajo contraste.
    img = Image.new("RGB", (W, H), QUOTE_BG)
    pat = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pdrw = ImageDraw.Draw(pat)
    col_pat = tuple(QUOTE_PATTERN) + (70,)
    for _ in range(26):
        x, y = random.randint(0, W), random.randint(0, H)
        s = random.randint(10, 24)
        kind = random.randint(0, 4)
        if kind == 0:      # mando de consola
            pdrw.rounded_rectangle(
                (x, y, x + s * 2, y + s), radius=s // 3, outline=col_pat, width=2
            )
            pdrw.ellipse((x + 4, y + s // 2 - 2, x + 8, y + s // 2 + 2), outline=col_pat, width=2)
        elif kind == 1:    # destello / estrella
            pdrw.line((x, y - s, x, y + s), fill=col_pat, width=2)
            pdrw.line((x - s, y, x + s, y), fill=col_pat, width=2)
        elif kind == 2:    # píxeles
            for k in range(3):
                dx = x + (k % 2) * s // 2
                dy = y + (k // 2) * s // 2
                pdrw.rectangle((dx, dy, dx + s // 2, dy + s // 2), outline=col_pat, width=2)
        elif kind == 3:    # bocadillo
            pdrw.rounded_rectangle(
                (x, y, x + s * 2, y + s), radius=s // 2, outline=col_pat, width=2
            )
        else:              # anillo
            pdrw.ellipse((x, y, x + s, y + s), outline=col_pat, width=2)
    img = Image.alpha_composite(img.convert("RGBA"), pat).convert("RGB")

    # 2) Sombras suaves de los bocadillos y la caja de la hora.
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sdrw = ImageDraw.Draw(sh)
    req_x0, req_x1 = W - m - 160, W - m
    req_y0, req_y1 = row_y + 4, row_y + av - 4
    hora = time.strftime("%H:%M")
    font_hora = _get_font(18, False)
    chip_w = _text_w(pdraw, hora, font_hora) + 30
    chip_x0, chip_y0 = 244, row_y + 24
    for box, radius in (
        ((b_x0, bubble_y0, b_x1, bubble_y1), 24),
        ((req_x0, req_y0, req_x1, req_y1), 20),
        ((chip_x0, chip_y0, chip_x0 + chip_w, chip_y0 + 36), 12),
    ):
        sdrw.rounded_rectangle(
            (box[0] + 2, box[1] + 4, box[2] + 2, box[3] + 4),
            radius=radius, fill=(0, 0, 0, 90),
        )
    sh = sh.filter(ImageFilter.GaussianBlur(6))
    img = Image.alpha_composite(img.convert("RGBA"), sh).convert("RGB")
    draw = ImageDraw.Draw(img)

    # 3) Bocadillo de la cita, con la cola apuntando al avatar.
    _rounded_rect(draw, (b_x0, bubble_y0, b_x1, bubble_y1), 24, fill=QUOTE_BUBBLE)
    draw.polygon(
        [(b_x0 + 2, bubble_y0 + 22), (b_x0 - 8, bubble_y0 - 4), (b_x0 + 24, bubble_y0 + 2)],
        fill=QUOTE_BUBBLE,
    )

    # 4) Avatar principal: foto del usuario o inicial sobre degradado rosa.
    if avatar_bytes:
        try:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            ava = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
            ava = ImageOps.fit(ava, (av, av), resample)
            mask = Image.new("L", (av, av), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, av, av), fill=255)
            img.paste(ava, (m, m), mask)
        except Exception:  # noqa: BLE001
            avatar_bytes = None
    if not avatar_bytes:
        circ, mask = _gradient_circle(av, *QUOTE_AVA1)
        img.paste(circ, (m, m), mask)
        inicial = ((name or "A").strip() or "A")[:1].upper()
        font_ini = _get_font(46, True)
        iw = _text_w(draw, inicial, font_ini)
        draw.text(
            (m + (av - iw) // 2, m + (av - 52) // 2),
            inicial, font=font_ini, fill=QUOTE_TEXT,
        )

    # 5) Nombre completo del citado (rosa) + @usuario pequeño.
    label = (name or "Alguien").strip()
    avail = text_w
    size = 22
    font_name = _get_font(size, True)
    while size > 15 and _text_w(draw, label, font_name) > avail:
        size -= 2
        font_name = _get_font(size, True)
    label = _fit_text(draw, label, font_name, avail)
    draw.text((b_x0 + pad, name_y), label, font=font_name, fill=QUOTE_NAME)
    if username:
        font_user = _get_font(17, False)
        name_w = _text_w(draw, label, font_name)
        uw = _text_w(draw, username, font_user)
        if name_w + 10 + uw < avail:
            draw.text(
                (b_x0 + pad + name_w + 10, name_y + 5),
                username, font=font_user, fill=QUOTE_SUB,
            )

    # 6) Texto de la cita, centrado en el bocadillo.
    ty = text_y0
    for line in lines:
        lw = _text_w(draw, line, font_text)
        draw.text(
            (b_x0 + (b_x1 - b_x0 - lw) // 2, ty),
            line, font=font_text, fill=QUOTE_TEXT,
        )
        ty += line_h

    # 7) Icono de chat decorativo abajo a la izquierda.
    circ, mask = _gradient_circle(av, *QUOTE_AVA2)
    img.paste(circ, (m, row_y), mask)
    cx, cy = m + av // 2, row_y + av // 2
    _rounded_rect(draw, (cx - 22, cy - 15, cx + 22, cy + 13), 10, outline=(255, 255, 255), width=3)
    draw.polygon([(cx - 12, cy + 12), (cx - 4, cy + 22), (cx + 2, cy + 12)], fill=(255, 255, 255))
    for dx in (-11, 0, 11):
        draw.ellipse((cx + dx - 3, cy - 4, cx + dx + 3, cy + 2), fill=(255, 255, 255))

    # 8) Bocadillo del que pide la cita (abajo a la derecha).
    _rounded_rect(draw, (req_x0, req_y0, req_x1, req_y1), 20, fill=QUOTE_BUBBLE2)
    font_req = _get_font(20, True)
    nom_req = _fit_text(draw, (requested_by or "RemiX").strip(), font_req, req_x1 - req_x0 - 32)
    draw.text((req_x0 + 16, req_y0 + 12), nom_req, font=font_req, fill=QUOTE_TEXT)
    font_cmd = _get_font(19, False)
    draw.text((req_x0 + 16, req_y0 + 42), command, font=font_cmd, fill=QUOTE_SUB)

    # 9) Caja de la hora, estilo mensaje de chat.
    _rounded_rect(draw, (chip_x0, chip_y0, chip_x0 + chip_w, chip_y0 + 36), 12, fill=QUOTE_CHIP)
    draw.text((chip_x0 + 15, chip_y0 + 8), hora, font=font_hora, fill=QUOTE_TEXT)

    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


# Reacciones de votación de las citas: 😂 cara riendo · 😭 cara llorando · 😡 cara enojada
QUOTE_REACTIONS: Tuple[str, ...] = ("😂", "😭", "😡")


def build_quote_reaction_keyboard(
    qid: str, counts, pack_name: str = ""
) -> Optional[InlineKeyboardMarkup]:
    """Emojis con contador debajo de la cita (+ botón al pack del grupo)."""
    if not qid:
        return None
    filas = [
        [
            InlineKeyboardButton(
                f"{emoji} {int(counts[i])}", callback_data=f"qr:{qid}:{i}"
            )
            for i, emoji in enumerate(QUOTE_REACTIONS)
        ]
    ]
    if pack_name:
        filas.append(
            [
                InlineKeyboardButton(
                    "📁 Citas del grupo", url=f"https://t.me/addstickers/{pack_name}"
                )
            ]
        )
    return InlineKeyboardMarkup(filas)


async def _handle_quote_reaction(query, data: str) -> None:
    """Clic en un emoji de la cita: un solo voto por usuario (cambiar o retirar)."""
    partes = data.split(":")
    if len(partes) != 3:
        await query.answer()
        return
    qid, idx_s = partes[1], partes[2]
    try:
        idx = int(idx_s)
    except ValueError:
        await query.answer()
        return
    if idx < 0 or idx >= len(QUOTE_REACTIONS):
        await query.answer()
        return
    if not get_quote(qid):
        await query.answer("Esta cita ya no está guardada.", show_alert=False)
        return
    user = query.from_user
    counts = set_quote_vote(qid, user.id if user else 0, idx)
    emoji = QUOTE_REACTIONS[idx]
    await query.answer(f"{emoji} {counts[idx]}")
    try:
        # Se reconstruye el teclado entero (conserva la fila del pack del grupo).
        pack = ""
        chat = query.message.chat if query.message else None
        if chat:
            fila = get_quote_pack(chat.id)
            pack = (fila or {}).get("pack_name") or ""
        await query.edit_message_reply_markup(
            reply_markup=build_quote_reaction_keyboard(qid, counts, pack_name=pack)
        )
    except Exception:  # noqa: BLE001 — el voto ya está contado
        pass


async def _handle_quote_view(query, data: str) -> None:
    """Botón «Ver cita» de /buscarcita: reenvía la cita guardada como sticker."""
    qid = data.split(":", 1)[1]
    row = get_quote(qid)
    if not row:
        await query.answer("Esta cita ya no está guardada.", show_alert=False)
        return
    await query.answer()
    msg = query.message
    if not msg:
        return
    try:
        import PIL  # noqa: F401
    except ImportError:
        return
    avatar = await _fetch_avatar_bytes(query.get_bot(), int(row.get("user_id") or 0))
    webp = render_quote(
        row.get("name") or "Alguien",
        row.get("username") or "",
        row.get("text") or "",
        avatar_bytes=avatar,
    )
    counts = [int(row.get(c) or 0) for c in _QUOTE_REACTION_COLS]
    buf_io = io.BytesIO(webp)
    buf_io.name = "quote.webp"
    try:
        await msg.reply_sticker(
            sticker=buf_io, reply_markup=build_quote_reaction_keyboard(qid, counts)
        )
    except TelegramError:
        pass


# Buffer de mensajes recientes por chat para las citas aleatorias.
_quote_buffer: Dict[int, List[Dict[str, Any]]] = {}
_last_auto_quote: Dict[int, float] = {}
_daily_quote_target: Dict[int, Tuple[int, int]] = {}  # chat_id -> (día, citas objetivo)
_quote_activity: Dict[int, Tuple[int, int]] = {}  # chat_id -> (día, mensajes del día)
_quote_posted: Dict[int, Tuple[int, int]] = {}    # chat_id -> (día, citas publicadas)
QUOTE_BUFFER_MAX = 120
QUOTE_MIN_TEXT = 12  # caracteres mínimos para que un mensaje sea "citable"
QUOTE_PER_DAY_MIN = 3
QUOTE_PER_DAY_MAX = 5
QUOTE_MIN_MSGS_PER = 25  # mensajes de conversación que "cuesta" cada cita automática


def _bump_quote_activity(chat_id: int) -> None:
    """Cuenta los mensajes del día para ajustar las citas automáticas al ritmo del grupo."""
    day = int(time.time() // 86400)
    d, n = _quote_activity.get(chat_id, (day, 0))
    _quote_activity[chat_id] = (day, n + 1 if d == day else 1)


def chat_activity_today(chat_id: int, day: int) -> int:
    d, n = _quote_activity.get(chat_id, (day, 0))
    return n if d == day else 0


def _bump_quote_posted(chat_id: int) -> None:
    day = int(time.time() // 86400)
    d, n = _quote_posted.get(chat_id, (day, 0))
    _quote_posted[chat_id] = (day, n + 1 if d == day else 1)


def _quote_posted_today(chat_id: int, day: int) -> int:
    d, n = _quote_posted.get(chat_id, (day, 0))
    return n if d == day else 0


def _full_name(user) -> str:
    """Nombre completo del usuario (nombre + apellido), para las citas."""
    if not user:
        return "Alguien"
    partes = [
        p for p in (getattr(user, "first_name", None), getattr(user, "last_name", None))
        if p
    ]
    return " ".join(partes).strip() or (getattr(user, "username", None) or str(user.id))


def remember_message(msg, user) -> None:
    """Guarda un mensaje reciente para poder citarlo de forma aleatoria más tarde."""
    _bump_quote_activity(msg.chat_id)
    text = (msg.text or msg.caption or "").strip()
    if not text or (msg.text or "").startswith("/") or len(text) < QUOTE_MIN_TEXT:
        return
    buf = _quote_buffer.setdefault(msg.chat_id, [])
    buf.append(
        {
            "message_id": msg.message_id,
            "user_id": user.id,
            "name": _full_name(user),
            "username": f"@{user.username}" if getattr(user, "username", None) else "",
            "text": text,
        }
    )
    if len(buf) > QUOTE_BUFFER_MAX:
        del buf[: len(buf) - QUOTE_BUFFER_MAX]


async def cmd_quote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/q — convierte un mensaje en sticker de cita (se guarda para /buscarcita)."""
    msg = update.effective_message
    if not msg:
        return
    try:
        import PIL  # noqa: F401
    except ImportError:
        await msg.reply_text("Necesito Pillow instalado para dibujar citas (pip install pillow).")
        return

    replied = msg.reply_to_message
    if replied and (replied.text or replied.caption):
        user = replied.from_user
        text = (replied.text or replied.caption or "").strip()
    else:
        user = update.effective_user
        text = " ".join(context.args or []).strip()
    if not text:
        await msg.reply_text(
            "💬 Responde a un mensaje con <code>/q</code>, "
            "o escribe <code>/q tu texto</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    name = _full_name(user)
    username = f"@{user.username}" if user and getattr(user, "username", None) else ""
    avatar = await _fetch_avatar_bytes(context.bot, user.id if user else 0)
    solicitante = update.effective_user
    webp = render_quote(
        name, username, text, avatar_bytes=avatar,
        requested_by=(solicitante.first_name if solicitante else "") or "RemiX",
        command="/q",
    )
    qid = save_quote(msg.chat_id, user.id if user else 0, name, username, text)
    # La cita también queda guardada en el pack de citas del grupo.
    chat = update.effective_chat
    pack = await add_quote_to_group_pack(
        context.bot,
        msg.chat_id,
        (chat.title if chat else "") or "",
        [user.id if user else 0, solicitante.id if solicitante else 0],
        webp,
    )
    kb = build_quote_reaction_keyboard(qid, (0, 0, 0), pack_name=pack or "") if qid else None
    buf = io.BytesIO(webp)
    buf.name = "quote.webp"
    # La cita se envía como respuesta al mensaje del usuario citado.
    reply_to = replied.message_id if replied else msg.message_id
    try:
        await context.bot.send_sticker(
            chat_id=msg.chat_id,
            sticker=buf,
            reply_to_message_id=reply_to,
            reply_markup=kb,
        )
    except BadRequest as exc:
        logger.warning("No pude enviar la cita como sticker: %s", exc)
        buf.seek(0)
        await msg.reply_document(document=buf, filename="quote.webp")


async def cmd_search_quote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/buscarcita — explora TODAS las citas del grupo (o las de un usuario).

    Sin argumentos: lista paginada de todas las citas. Con @usuario (o
    respondiendo a un mensaje): las de ese usuario. Con un número: esa página.
    """
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    term = " ".join(context.args or []).strip()
    target = 0
    page = 1
    if term.isdigit():
        page = max(1, int(term))
    elif term or (msg.reply_to_message and msg.reply_to_message.from_user):
        # ¿Es un usuario? Se busca su id entre las citas guardadas.
        clave = term
        if not clave and msg.reply_to_message and msg.reply_to_message.from_user:
            u = msg.reply_to_message.from_user
            clave = f"@{u.username}" if getattr(u, "username", None) else (u.first_name or "")
        fila = db.fetchone(
            "SELECT user_id FROM quotes WHERE chat_id = %s AND ("
            "LOWER(username) LIKE %s OR LOWER(name) LIKE %s) LIMIT 1",
            (chat.id, f"%{clave.lower()}%", f"%{clave.lower()}%"),
        )
        if fila:
            target = int(fila["user_id"] or 0)
        elif term:
            # No coincide con ningún usuario: búsqueda de texto (extra).
            rows = search_quotes(chat.id, term)
            await _send_quote_results(msg, term, rows)
            return
    texto, kb = _build_quote_browse(chat.id, target, page)
    await msg.reply_text(texto, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _send_quote_results(msg, term: str, rows: List[Dict[str, Any]]) -> None:
    """Lista simple de resultados de búsqueda por texto (sin paginación)."""
    if not rows:
        await reply_html(msg, f"🔎 No guardé ninguna cita con «{html.escape(term)}».")
        return
    lineas = [f"🔎 <b>Citas con «{html.escape(term)}»</b> ({len(rows)}):"]
    kb_rows = []
    for i, row in enumerate(rows, 1):
        snippet = (row.get("text") or "").replace("\n", " ").strip()
        if len(snippet) > 55:
            snippet = snippet[:52] + "…"
        quien = html.escape((row.get("name") or "Alguien").strip())
        lineas.append(f"{i}. «{html.escape(snippet)}» — <b>{quien}</b>")
        kb_rows.append(
            [InlineKeyboardButton(f"🖼 Ver cita {i}", callback_data=f"qv:{row['id']}")]
        )
    await msg.reply_text(
        "\n".join(lineas),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )


QUOTE_BROWSE_PER = 5  # citas por página en el explorador


def _build_quote_browse(chat_id: int, target: int, page: int):
    """(texto, teclado) del explorador de citas con paginación."""
    rows, total = quotes_page(chat_id, page, target, QUOTE_BROWSE_PER)
    pages = max(1, (total + QUOTE_BROWSE_PER - 1) // QUOTE_BROWSE_PER)
    page = max(1, min(page, pages))
    if not total:
        return (
            "🔎 Todavía no hay citas guardadas en este grupo.\n"
            "Crea una con <code>/q</code> respondiendo a un mensaje.",
            None,
        )
    titulo = (
        f"🗂 <b>Todas las citas del grupo</b> ({total}):"
        if not target
        else f"🗂 <b>Citas de este usuario</b> ({total}):"
    )
    lineas = [titulo]
    kb_rows = []
    for i, row in enumerate(rows, 1):
        snippet = (row.get("text") or "").replace("\n", " ").strip()
        if len(snippet) > 55:
            snippet = snippet[:52] + "…"
        quien = html.escape((row.get("name") or "Alguien").strip())
        lineas.append(f"• «{html.escape(snippet)}» — <b>{quien}</b>")
        kb_rows.append(
            [InlineKeyboardButton(f"🖼 Ver cita {i}", callback_data=f"qv:{row['id']}")]
        )
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"qb:{target}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page}/{pages}", callback_data=f"qb:{target}:{page}"))
    if page < pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"qb:{target}:{page + 1}"))
    kb_rows.append(nav)
    pack = get_quote_pack(chat_id)
    if pack and pack.get("pack_name"):
        kb_rows.append(
            [
                InlineKeyboardButton(
                    "📁 Pack de citas del grupo",
                    url=f"https://t.me/addstickers/{pack['pack_name']}",
                )
            ]
        )
    return "\n".join(lineas), InlineKeyboardMarkup(kb_rows)


async def _handle_quote_browse(query, data: str) -> None:
    """Botones ⬅️/➡️ del explorador de citas."""
    partes = data.split(":")
    if len(partes) != 3:
        await query.answer()
        return
    try:
        target, page = int(partes[1]), max(1, int(partes[2]))
    except ValueError:
        await query.answer()
        return
    await query.answer()
    msg = query.message
    if not msg:
        return
    texto, kb = _build_quote_browse(msg.chat.id, target, page)
    try:
        await query.edit_message_text(
            texto, parse_mode=ParseMode.HTML, reply_markup=kb
        )
    except Exception:  # noqa: BLE001
        pass


async def cmd_group_quote_pack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/packcitas — muestra (o crea) el pack de citas del grupo."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat:
        return
    if chat.type == ChatType.PRIVATE:
        await reply_html(msg, "🗂 Este comando es para grupos.")
        return
    row = get_quote_pack(chat.id)
    if row and row.get("pack_name"):
        pack_name = row["pack_name"]
    else:
        webp = render_quote(
            chat.title or "Grupo",
            "",
            "Citas guardadas del grupo 📁",
            requested_by="RemiX",
            command="🗂 /packcitas",
        )
        pack_name = await add_quote_to_group_pack(
            context.bot, chat.id, chat.title or "", [user.id if user else 0], webp
        )
    if not pack_name:
        await reply_html(
            msg,
            "❌ No pude crear el pack de citas.\n"
            "💡 Pulsa /start en mi privado e inténtalo de nuevo.",
        )
        return
    titulo = (row or {}).get("title") or f"RemiX {chat.title or 'Citas'}"
    try:
        set_actual = await context.bot.get_sticker_set(pack_name)
        cuenta: Any = len(set_actual.stickers)
    except Exception:  # noqa: BLE001
        cuenta = "?"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📁 Ver citas del grupo",
                    url=f"https://t.me/addstickers/{pack_name}",
                )
            ]
        ]
    )
    await msg.reply_text(
        f"🗂 <b>{html.escape(str(titulo))}</b> tiene <b>{cuenta}</b> citas guardadas.",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )

# ==============================================================================
# 21. KANG DE STICKERS
# ==============================================================================

# ------------------------------ Kang de stickers ----------------------------

def pack_name_for(user_id: int, bot_username: str) -> str:
    """Nombre válido de pack de Telegram (≤64, empieza por letra, termina en _by_bot)."""
    clean_bot = re.sub(r"[^A-Za-z0-9_]", "", bot_username or "bot")
    return f"st{abs(int(user_id)) % 10**10}_by_{clean_bot}"[:64]


def pack_title_for(user) -> str:
    """Título visible de la carpeta: «RemiX Nombre»."""
    return f"RemiX {_full_name(user)}"[:64]


def sticker_format_of(sticker) -> str:
    """Formato del sticker para la API: static, animated (TGS) o video (WEBM)."""
    if getattr(sticker, "is_video", False):
        return "video"
    if getattr(sticker, "is_animated", False):
        return "animated"
    return "static"


KANG_FORMAT_LABEL = {
    "static": "🖼 estático",
    "animated": "🎞 animado",
    "video": "🎬 de video",
}


async def _pack_count(bot, pack_name: str) -> int:
    """Nº de stickers del pack (0 si no existe)."""
    try:
        set_actual = await bot.get_sticker_set(pack_name)
        return len(set_actual.stickers)
    except Exception:  # noqa: BLE001
        return 0


async def _sticker_en_pack(bot, pack_name: str, unique: str) -> bool:
    """¿Está ya este sticker en el pack? (compara por file_unique_id)."""
    if not unique:
        return False
    try:
        set_actual = await bot.get_sticker_set(pack_name)
    except Exception:  # noqa: BLE001
        return False
    return any(
        getattr(s, "file_unique_id", "") == unique for s in set_actual.stickers
    )


def _make_input_sticker(sticker_ref, emoji: str, fmt: str = "static"):
    """InputSticker compatible con todas las versiones de PTB (el campo format es reciente)."""
    if InputSticker is None:
        return None
    try:
        return InputSticker(sticker=sticker_ref, emoji_list=[emoji], format=fmt)
    except TypeError:
        try:
            return InputSticker(sticker=sticker_ref, emoji_list=[emoji])
        except TypeError:
            return None


def _es_set_inexistente(exc: Exception) -> bool:
    err = str(exc).lower()
    return "sticker set not found" in err or "stickerset_invalid" in err


def _kang_error_hint(exc: Exception) -> str:
    """Consejo según el error de Telegram al guardar un sticker."""
    err = str(exc).lower()
    if "user not found" in err or "participant_id_invalid" in err or "user_is_bot" in err:
        return " 💡 Abre mi chat privado, pulsa /start y vuelve a intentarlo."
    if "too many" in err or "stickerset_full" in err or "limit" in err:
        return " 💡 Tu pack está lleno (máximo 120 stickers)."
    return ""


async def _upload_sticker(bot, user_id: int, sticker, fmt: str) -> str:
    """Sube el sticker a Telegram de nuevo y devuelve su nuevo file_id.

    Es el plan B de /kang cuando el file_id del sticker original no se acepta.
    """
    archivo = await bot.get_file(sticker.file_id)
    data = bytes(await archivo.download_as_bytearray())
    nombre = {"static": "sticker.webp", "animated": "sticker.tgs", "video": "sticker.webm"}[fmt]
    return await upload_sticker_bytes(bot, user_id, data, fmt, nombre)


async def upload_sticker_bytes(
    bot, user_id: int, data: bytes, fmt: str, filename: str
) -> str:
    """Sube bytes de sticker (API nueva o antigua) y devuelve el file_id."""
    buf = io.BytesIO(data)
    buf.name = filename
    try:  # Bot API 7.2+: .WEBP sirve para estáticos
        nuevo = await bot.upload_sticker_file(
            user_id=user_id, sticker=buf, sticker_format=fmt
        )
    except TypeError:  # PTB antiguo: estáticos en PNG + kwargs por formato
        if fmt == "static":
            from PIL import Image
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            png = io.BytesIO()
            img.save(png, format="PNG")
            buf = io.BytesIO(png.getvalue())
            buf.name = "sticker.png"
        kw = {
            "static": "png_sticker", "animated": "tgs_sticker", "video": "webm_sticker",
        }[fmt]
        nuevo = await bot.upload_sticker_file(user_id=user_id, **{kw: buf})
    return getattr(nuevo, "file_id", nuevo)


async def kang_to_pack(
    bot, user_id: int, pack_name: str, title: str, sticker, emoji: str
) -> str:
    """Añade el sticker (estático, animado o de video) al pack del usuario.

    Crea el pack si no existe. Devuelve "added" o "created". Intenta primero con
    el file_id del propio sticker; si no se acepta, lo sube de nuevo.
    """
    fmt = sticker_format_of(sticker)
    file_id = getattr(sticker, "file_id", "") or ""
    unique = getattr(sticker, "file_unique_id", "") or ""
    errores: List[str] = []

    async def _intenta(ref) -> Optional[str]:
        """Prueba con una referencia (file_id) en API nueva y antigua."""
        # A) Bot API 7.2+: InputSticker (add recibe UN sticker, create una LISTA).
        one = _make_input_sticker(ref, emoji, fmt)
        if one is not None:
            try:
                await bot.add_sticker_to_set(user_id=user_id, name=pack_name, sticker=one)
                return "added"
            except BadRequest as exc:
                if not _es_set_inexistente(exc):
                    errores.append(str(exc))
                    return None
            except (TelegramError, TypeError, ValueError) as exc:
                errores.append(str(exc))
                return None
            try:
                await bot.create_new_sticker_set(
                    user_id=user_id, name=pack_name, title=title, stickers=[one]
                )
                return "created"
            except (TelegramError, TypeError, ValueError) as exc:
                errores.append(str(exc))
                return None
        # B) PTB antiguo: png_sticker / tgs_sticker / webm_sticker.
        kw = {
            "static": "png_sticker", "animated": "tgs_sticker", "video": "webm_sticker",
        }[fmt]
        try:
            await bot.add_sticker_to_set(
                user_id=user_id, name=pack_name, emojis=emoji, **{kw: ref}
            )
            return "added"
        except BadRequest as exc:
            if not _es_set_inexistente(exc):
                errores.append(str(exc))
                return None
        except (TelegramError, TypeError, ValueError) as exc:
            errores.append(str(exc))
            return None
        try:
            await bot.create_new_sticker_set(
                user_id=user_id, name=pack_name, title=title, emojis=emoji, **{kw: ref}
            )
            return "created"
        except (TelegramError, TypeError, ValueError) as exc:
            errores.append(str(exc))
            return None
        return None

    # Se sube el sticker como archivo nuevo (más fiable que reutilizar el
    # file_id original); si falla, se usa el file_id del propio sticker. En
    # ambos casos se VERIFICA que el sticker quedó de verdad en el pack.
    refs: List[str] = []
    try:
        nuevo = await _upload_sticker(bot, user_id, sticker, fmt)
        if nuevo:
            refs.append(nuevo)
    except Exception as exc:  # noqa: BLE001
        errores.append(str(exc))
    if file_id:
        refs.append(file_id)
    for ref in refs:
        antes = await _pack_count(bot, pack_name)
        accion = await _intenta(ref)
        if not accion:
            continue
        despues = await _pack_count(bot, pack_name)
        # O creció el pack, o el sticker ya estaba dentro (repetido).
        if despues > antes or await _sticker_en_pack(bot, pack_name, unique):
            return accion
        errores.append("el sticker no llegó a guardarse en el pack")
    raise BadRequest("; ".join(errores) or "No pude guardar el sticker.")


async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/kang [emoji] — guarda un sticker (estático, animado o de video) en tu pack."""
    msg = update.effective_message
    if not msg:
        return
    replied = msg.reply_to_message
    if not replied or not replied.sticker:
        await msg.reply_text(
            "🖼️ Responde a un sticker con <code>/kang</code> para guardarlo en tu pack.",
            parse_mode=ParseMode.HTML,
        )
        return
    sticker = replied.sticker
    user = update.effective_user
    if not user:
        return
    emoji = (context.args[0] if context.args else (sticker.emoji or "😀"))[:2] or "😀"
    pack_name = pack_name_for(user.id, context.bot.username or "bot")
    title = pack_title_for(user)
    try:
        await kang_to_pack(
            context.bot, user.id, pack_name, title, sticker, emoji
        )
    except Exception as exc:  # noqa: BLE001 — el usuario siempre recibe respuesta
        logger.warning("No pude hacer kang de %s: %s", sticker.file_id, exc)
        await reply_html(
            msg,
            f"❌ No pude guardar el sticker: <i>{html.escape(str(exc))}</i>"
            + _kang_error_hint(exc),
        )
        return

    # Confirmación breve, con botón para ver el pack en el mismo mensaje.
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🖼️ Ver mi pack", url=f"https://t.me/addstickers/{pack_name}")]]
    )
    await msg.reply_text("✅ Sticker guardado exitosamente.", reply_markup=kb)


async def cmd_pack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pack — muestra la carpeta RemiX del usuario con sus stickers guardados."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    pack_name = pack_name_for(user.id, context.bot.username or "bot")
    title = pack_title_for(user)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🧷 Abrir {title}", url=f"https://t.me/addstickers/{pack_name}")]]
    )
    try:
        set_actual = await context.bot.get_sticker_set(pack_name)
    except (TelegramError, BadRequest):
        await msg.reply_text(
            "🖼️ Todavía no tienes carpeta de stickers.\n"
            "Responde a un sticker con <code>/kang</code> y te la creo.",
            parse_mode=ParseMode.HTML,
        )
        return
    await msg.reply_text(
        f"🖼️ Tu carpeta <b>{html.escape(title)}</b> tiene "
        f"<b>{len(set_actual.stickers)}</b> stickers:",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )

# ==============================================================================
# 22. TRADUCTOR
# ==============================================================================

# -------------------------------- Traductor ---------------------------------

GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"
# Google limita por IP algunos identificantes (p. ej. "gtx" se va a 429 fácil),
# así que probamos varios antes de ir al respaldo.
GOOGLE_CLIENTS: Tuple[str, ...] = ("gtx", "dict-chrome-ex", "at", "webapp")


def _parse_google_translation(data) -> Tuple[str, str]:
    """(traducción, idioma detectado) de la respuesta de Google Translate."""
    parts: List[str] = []
    for segment in data[0] or []:
        if segment and segment[0]:
            parts.append(segment[0])
    detected = ""
    if len(data) > 2 and isinstance(data[2], str):
        detected = data[2]
    return "".join(parts), detected


async def translate_text(text: str, target: str) -> Tuple[str, str]:
    """Traduce con varios motores (Google + MyMemory). Devuelve (texto, idioma detectado)."""
    timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for client in GOOGLE_CLIENTS:
            try:
                async with session.get(
                    GOOGLE_TRANSLATE_URL,
                    params={"client": client, "sl": "auto", "tl": target, "dt": "t", "q": text},
                ) as resp:
                    if resp.status == 200:
                        translated, detected = _parse_google_translation(await resp.json())
                        if translated:
                            return translated, detected
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, IndexError):
                continue
        try:
            async with session.get(
                MYMEMORY_URL, params={"q": text, "langpair": f"Autodetect|{target}"}
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    translated = (data.get("responseData") or {}).get("translatedText", "")
                    det_raw = (data.get("responseData") or {}).get("detectedLanguage")
                    if isinstance(det_raw, dict):
                        detected = det_raw.get("language", "")
                    elif isinstance(det_raw, str):
                        detected = det_raw
                    else:
                        detected = ""
                    if translated and not str(translated).upper().startswith("MYMEMORY WARNING"):
                        return translated, detected
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError):
            pass
    raise RuntimeError(
        "ningún servicio de traducción respondió (probé Google y MyMemory)"
    )


# ------------------- Traducción automática de todo el bot -------------------
# Capa de idioma universal: TODO lo que el bot envía (textos y pies de foto)
# se traduce al idioma del chat según /idioma. Se cachea en memoria y en la
# tabla i18n_cache para no repetir llamadas al traductor.

_i18n_cache_mem: Dict[Tuple[str, str], str] = {}
_i18n_auto_enabled = True

# Códigos que más se usan (el traductor acepta muchos más).
TRANSLATE_LANG_CODES: Tuple[str, ...] = (
    "es", "en", "pt", "fr", "de", "it", "ja", "ko", "zh", "ru", "ar", "tr",
    "nl", "pl", "sv", "id", "th", "vi", "hi", "uk",
)


def _i18n_hash(texto: str) -> str:
    return hashlib.sha1(texto.encode("utf-8")).hexdigest()


# Nada de esto se traduce nunca: comandos (/idioma), menciones (@usuario),
# enlaces, nombres en <a>, y lo que va dentro de <code>/<pre>.
_PROTEGER_RE = re.compile(
    r"(<a\b[^>]*>.*?</a>|<code>.*?</code>|<pre>.*?</pre>"
    r"|/[A-Za-z_][A-Za-z0-9_]*|@[A-Za-z0-9_]{3,}|https?://\S+)",
    re.DOTALL,
)
_MARCADOR = "\u27e6{}\u27e7"  # ⟦0⟧: hueco que el traductor debe respetar


def _enmascarar(texto: str) -> Tuple[str, List[str]]:
    """Sustituye lo protegido por marcadores para que el traductor no lo toque."""
    protegidos: List[str] = []

    def repl(m: "re.Match[str]") -> str:
        protegidos.append(m.group(0))
        return _MARCADOR.format(len(protegidos) - 1)

    return _PROTEGER_RE.sub(repl, texto), protegidos


def _i18n_plantilla_ok(original: str, traducido: str) -> bool:
    """El traductor no debe romper HTML, enlaces ni descuadrar el texto."""
    def etiquetas(s: str) -> List[str]:
        return sorted(re.findall(r"</?[a-zA-Z][^>]*>", s))

    if etiquetas(original) != etiquetas(traducido):
        return False
    for url in re.findall(r"https?://\S+", original):
        if url not in traducido:
            return False
    if not original.strip():
        return True
    ratio = len(traducido) / max(len(original), 1)
    return 0.2 <= ratio <= 3.0


async def _traducir_salida(chat_id: Any, texto: Any) -> Any:
    """Traduce un texto saliente al idioma del chat (con caché). Nunca revienta."""
    if not _i18n_auto_enabled or not isinstance(texto, str) or not texto.strip():
        return texto
    if chat_id is None or texto.lstrip().startswith("/"):
        return texto
    try:
        lang = str(ensure_chat(chat_id).get("lang") or "es")
    except Exception:  # noqa: BLE001
        return texto
    if lang == "es" or not re.search(r"[a-zA-ZáéíóúñüÁÉÍÓÚÑÜ]", texto):
        return texto
    clave = (lang, _i18n_hash(texto))
    if clave in _i18n_cache_mem:
        return _i18n_cache_mem[clave]
    try:
        row = db.fetchone(
            "SELECT dst FROM i18n_cache WHERE lang = %s AND src_hash = %s",
            (lang, clave[1]),
        )
        if row and row.get("dst"):
            _i18n_cache_mem[clave] = row["dst"]
            return row["dst"]
    except Exception:  # noqa: BLE001
        pass
    enmascarado, protegidos = _enmascarar(texto)
    try:
        traducido, _ = await asyncio.wait_for(
            translate_text(enmascarado, lang), timeout=6
        )
    except Exception:  # noqa: BLE001 — sin traductor, se queda como estaba
        return texto
    if (
        not isinstance(traducido, str)
        or not traducido.strip()
        or not _i18n_plantilla_ok(enmascarado, traducido)
    ):
        return texto
    # Todos los huecos protegidos deben volver intactos; si no, se aborta.
    for i in range(len(protegidos)):
        if _MARCADOR.format(i) not in traducido:
            return texto
        traducido = traducido.replace(_MARCADOR.format(i), protegidos[i])
    if not _i18n_plantilla_ok(texto, traducido):
        return texto
    _i18n_cache_mem[clave] = traducido
    try:
        db.execute(
            "INSERT INTO i18n_cache (lang, src_hash, src, dst) VALUES (%s, %s, %s, %s)",
            (lang, clave[1], texto[:4000], traducido[:4000]),
        )
    except Exception:  # noqa: BLE001 — la caché es un extra
        pass
    return traducido


async def _traducir_botones(chat_id: Any, markup: Any) -> Any:
    """Traduce las etiquetas de los botones inline (menú de ayuda, paneles…).
    Devuelve un markup nuevo (los botones de PTB son inmutables) o el mismo si
    no cambió nada. Los botones del selector de idioma se saltan: cada idioma
    se muestra con su nombre propio ("Español", "English"…).
    """
    try:
        filas = getattr(markup, "inline_keyboard", None) or []
        nuevas_filas: List[List[Any]] = []
        cambiado = False
        for fila in filas:
            nueva_fila: List[Any] = []
            for boton in fila:
                data = getattr(boton, "callback_data", None) or ""
                texto = getattr(boton, "text", None)
                if not data.startswith("lang:") and isinstance(texto, str) and texto.strip():
                    nuevo_texto = await _traducir_salida(chat_id, texto)
                    if nuevo_texto is not texto:
                        cambiado = True
                        campos = {}
                        for campo in _BOTON_CAMPOS:
                            valor = getattr(boton, campo, None)
                            if valor is not None:
                                campos[campo] = valor
                        campos["text"] = nuevo_texto
                        boton = InlineKeyboardButton(**campos)
                nueva_fila.append(boton)
            nuevas_filas.append(nueva_fila)
        return InlineKeyboardMarkup(nuevas_filas) if cambiado else markup
    except Exception:  # noqa: BLE001 — los botones nunca rompen el envío
        return markup


# Campos de InlineKeyboardButton que se conservan al reconstruirlo (sin text).
_BOTON_CAMPOS = (
    "callback_data", "callback_game", "copy_text", "icon_custom_emoji_id",
    "login_url", "pay", "style", "switch_inline_query",
    "switch_inline_query_chosen_chat", "switch_inline_query_current_chat",
    "url", "web_app",
)


def _wrap_bot_method(nombre: str, campo: str, idx_texto: int, idx_chat: int) -> None:
    """Envuelve un método de telegram.Bot para traducir los textos salientes."""
    original = getattr(telegram.Bot, nombre, None)
    if original is None or getattr(original, "_i18n_wrapped", False):
        return
    setattr(telegram.Bot, f"_i18n_orig_{nombre}", original)

    @wraps(original)
    async def wrapped(self, *args, **kwargs):
        try:
            chat_id = (
                kwargs["chat_id"]
                if "chat_id" in kwargs
                else (args[idx_chat] if len(args) > idx_chat else None)
            )
            texto = (
                kwargs[campo]
                if campo in kwargs
                else (args[idx_texto] if len(args) > idx_texto else None)
            )
            if texto is not None and chat_id is not None:
                trad = await _traducir_salida(chat_id, texto)
                if trad is not texto:
                    if campo in kwargs:
                        kwargs[campo] = trad
                    else:
                        args = args[:idx_texto] + (trad,) + args[idx_texto + 1 :]
            markup = kwargs.get("reply_markup")
            if markup is not None and chat_id is not None:
                kwargs["reply_markup"] = await _traducir_botones(chat_id, markup)
        except Exception:  # noqa: BLE001 — nunca romper un envío
            pass
        return await getattr(telegram.Bot, f"_i18n_orig_{nombre}")(self, *args, **kwargs)

    wrapped._i18n_wrapped = True  # type: ignore[attr-defined]
    setattr(telegram.Bot, nombre, wrapped)


def install_auto_i18n() -> None:
    """Instala la traducción automática en todos los envíos del bot."""
    _wrap_bot_method("send_message", "text", 1, 0)
    for metodo in (
        "send_photo",
        "send_animation",
        "send_video",
        "send_document",
        "send_audio",
        "send_voice",
    ):
        _wrap_bot_method(metodo, "caption", 2, 0)
    _wrap_bot_method("edit_message_text", "text", 0, 1)
    _wrap_bot_method("edit_message_caption", "caption", 0, 1)


install_auto_i18n()


async def cmd_translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/traducir [idioma] texto — o responde a un mensaje."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg:
        return
    args = list(context.args or [])
    if args and args[0].lower() in ("idiomas", "languages", "langs"):
        await reply_html(
            msg,
            "🈶 <b>Idiomas disponibles para traducir</b>\n"
            + ", ".join(f"<code>{c}</code>" for c in TRANSLATE_LANG_CODES)
            + "\n\n• <code>/traducir [código] texto</code> — traduce a ese idioma.\n"
            "• <code>/traducir texto</code> — traduce al idioma configurado del chat.\n"
            "• Respondiendo a un mensaje: <code>/traducir [código]</code>.",
        )
        return
    target = str(ensure_chat(chat.id).get("lang") or "es") if chat else "es"
    if args and re.fullmatch(r"[a-zA-Z]{2,3}", args[0]):
        target = args.pop(0).lower()
    replied = msg.reply_to_message
    if replied and (replied.text or replied.caption):
        text = (replied.text or replied.caption or "").strip()
    else:
        text = " ".join(args).strip()
    if not text:
        await msg.reply_text(
            "🈶 Uso: <code>/traducir [idioma] texto</code> (o responde a un mensaje).\n"
            "Sin idioma, traduce al idioma configurado del chat. "
            "Mira los idiomas con <code>/traducir idiomas</code>.\n"
            "Ejemplo: <code>/traducir en Hola mundo</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        translated, detected = await translate_text(text[:1800], target)
    except RuntimeError as exc:
        await msg.reply_text(f"No pude traducir: {exc}")
        return
    origen = f" (detectado: <code>{html.escape(detected)}</code>)" if detected else ""
    await reply_html(msg, f"🈶 <b>{html.escape(target)}</b>{origen}:\n{html.escape(translated)}")

# ==============================================================================
# 24. ESTADÍSTICAS
# ==============================================================================

# ------------------------------ Estadísticas --------------------------------

_stats_pending: Dict[Tuple[int, int], int] = {}


def bump_stats(chat_id: int, user_id: int) -> None:
    """Cuenta el mensaje en memoria; se vuelca a la BD cada poco (sin 1 escritura por mensaje)."""
    key = (chat_id, user_id)
    _stats_pending[key] = _stats_pending.get(key, 0) + 1


def _sumar_contador(
    tabla: str, clave: Dict[str, Any], columna: str, cantidad: int
) -> None:
    """Upsert tolerante a esquemas viejos (sin depender de ON CONFLICT).

    Las bases creadas por versiones antiguas no tienen la restricción única
    (command, chat_id) / (chat_id, user_id) y el ON CONFLICT revienta: este
    camino funciona con cualquier esquema.
    """
    condiciones = " AND ".join(f"{col} = %s" for col in clave)
    valores = tuple(clave.values())
    fila = db.fetchone(
        f"SELECT {columna} AS n FROM {tabla} WHERE {condiciones}", valores
    )
    if fila:
        db.execute(
            f"UPDATE {tabla} SET {columna} = {columna} + %s WHERE {condiciones}",
            (cantidad, *valores),
        )
    else:
        columnas = ", ".join((*clave, columna))
        marcadores = ", ".join(["%s"] * (len(clave) + 1))
        db.execute(
            f"INSERT INTO {tabla} ({columnas}) VALUES ({marcadores})",
            (*valores, cantidad),
        )


def flush_stats() -> None:
    global _stats_pending
    if not _stats_pending:
        return
    pending, _stats_pending = _stats_pending, {}
    for (chat_id, user_id), count in pending.items():
        try:
            _sumar_contador(
                "stats", {"chat_id": chat_id, "user_id": user_id}, "messages", count
            )
        except Exception:  # noqa: BLE001 — un registro no debe romper el resto
            logger.exception("No pude guardar la actividad del chat %s", chat_id)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/stats — actividad del grupo (admin puede /stats reset)."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if args and args[0].lower() in ("reset", "borrar"):
        if not await is_user_admin(update, context):
            await msg.reply_text("⛔ Solo un administrador puede reiniciar las estadísticas.")
            return
        db.execute("DELETE FROM stats WHERE chat_id = %s", (chat.id,))
        await msg.reply_text("📊 Estadísticas del grupo reiniciadas.")
        return

    flush_stats()
    total = db.fetchone(
        "SELECT COALESCE(SUM(messages), 0) AS n, COUNT(*) AS u FROM stats WHERE chat_id = %s",
        (chat.id,),
    )
    top = db.fetchall(
        "SELECT user_id, messages FROM stats WHERE chat_id = %s ORDER BY messages DESC LIMIT 10",
        (chat.id,),
    )
    try:
        count = await chat.get_member_count()
    except TelegramError:
        count = None
    lines = [
        "📊 <b>Estadísticas del grupo</b>",
        f"👥 Miembros: <b>{count if count is not None else '?'}</b>",
        f"💬 Mensajes contados: <b>{int(total['n']) if total else 0}</b>",
        f"👤 Usuarios activos: <b>{int(total['u']) if total else 0}</b>",
    ]
    if top:
        lines += ["", "🏆 <b>Top 10 más activos</b>"]
        medallas = ["🥇", "🥈", "🥉"]
        for i, row in enumerate(top):
            marca = medallas[i] if i < 3 else f"{i + 1}."
            lines.append(
                f"{marca} <a href=\"tg://user?id={int(row['user_id'])}\">usuario</a> "
                f"— <b>{int(row['messages'])}</b> mensajes"
            )
    await reply_html(msg, "\n".join(lines))

# ==============================================================================
# 25. SELECCIÓN DE IDIOMA
# ==============================================================================

LANG_FLAGS = {
    "es": "🇪🇸", "en": "🇬🇧", "pt": "🇧🇷", "fr": "🇫🇷", "de": "🇩🇪", "it": "🇮🇹",
    "ja": "🇯🇵", "ko": "🇰🇷", "zh": "🇨🇳", "ru": "🇷🇺", "ar": "🇸🇦", "tr": "🇹🇷",
}


LANG_PER_ROW = 3  # botones por fila en la cuadrícula (3 o 4 se ve bien)


def build_lang_keyboard() -> InlineKeyboardMarkup:
    """Cuadrícula de banderas para elegir idioma (varios botones por fila)."""
    botones = [
        InlineKeyboardButton(
            f"{LANG_FLAGS.get(code, '🌐')} {nombre}", callback_data=f"lang:{code}"
        )
        for code, nombre in LANGS.items()
    ]
    # Trocea la lista en filas de LANG_PER_ROW botones.
    filas = [
        botones[i:i + LANG_PER_ROW]
        for i in range(0, len(botones), LANG_PER_ROW)
    ]
    return InlineKeyboardMarkup(filas)


async def _handle_lang_callback(query, data: str) -> None:
    """Botón de bandera: cambia el idioma del bot (en el grupo o en el privado)."""
    code = data.split(":", 1)[1].lower()
    chat = query.message.chat if query.message else None
    if not chat:
        await query.answer("No pude identificar el chat.", show_alert=True)
        return
    if chat.type != ChatType.PRIVATE:
        # En grupos solo administradores; en el privado cada quien elige el suyo.
        user = query.from_user
        if user and not await is_admin_member(chat, user.id):
            await query.answer(
                "Solo administradores pueden cambiar el idioma.", show_alert=True
            )
            return
    if code not in LANGS:
        await query.answer("Idioma no disponible.", show_alert=True)
        return
    set_chat_setting(chat.id, lang=code)
    await query.answer(f"✅ Idioma: {LANGS[code]}")
    try:
        await query.edit_message_text(
            t(chat.id, "lang_set", lang=LANGS[code]),
            parse_mode=ParseMode.HTML,
        )
    except Exception:  # noqa: BLE001
        pass


@admin_only
async def cmd_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/idioma [código] — menú con banderas. En privado cambia TU idioma."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    args = context.args or []
    actual = str(ensure_chat(chat.id).get("lang") or "es")
    donde = "en este grupo" if chat.type != ChatType.PRIVATE else "en este chat"
    if not args:
        await msg.reply_text(
            f"🌐 Idioma actual {donde}: <b>{LANGS.get(actual, actual)}</b>\n\n"
            "Toca la bandera del idioma que prefieras:",
            parse_mode=ParseMode.HTML,
            reply_markup=build_lang_keyboard(),
        )
        return
    code = args[0].lower()
    if code not in LANGS:
        await msg.reply_text(f"Idioma no disponible. Usa: {', '.join(LANGS)}")
        return
    set_chat_setting(chat.id, lang=code)
    await reply_html(msg, t(chat.id, "lang_set", lang=LANGS[code]))

# ==============================================================================
# 26. TAREAS PERIÓDICAS
# ==============================================================================

async def run_periodic_tasks() -> None:
    flush_stats()
    flush_command_usage()
    _cleanup_rate_states()
    await _expire_verifications()
    await _check_nightmodes()
    await _auto_random_quotes()

# ==============================================================================
# 27. SERVIDOR HTTP KEEPALIVE
# ==============================================================================

# ==============================================================================
# 6. SERVIDOR HTTP PARA RENDER + UPTIMEROBOT Y ARRANQUE DEL BOT
# ==============================================================================

async def start_keepalive_server() -> web.AppRunner:
    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK - Remi Bot running")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Servidor HTTP keep-alive escuchando en puerto %s", PORT)
    return runner

# ==============================================================================
# 28. ALTA DEL BOT EN GRUPOS Y FEEDBACK DE TESTERS
# ==============================================================================

async def on_bot_added(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cuando agregan al bot a un grupo: saludo y pasos de configuración."""
    event = update.my_chat_member
    if not event:
        return
    chat = event.chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    new_status = getattr(
        event.new_chat_member.status, "value", str(event.new_chat_member.status)
    )
    old_status = getattr(
        event.old_chat_member.status, "value", str(event.old_chat_member.status)
    )
    if new_status not in ("member", "administrator") or old_status not in (
        "left",
        "kicked",
    ):
        return

    username = context.bot.username or "Its_RemiBot"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "➕ Agregar a otro grupo",
                    url=f"https://t.me/{username}?startgroup=true",
                )
            ]
        ]
    )
    try:
        await chat.send_message(
            "👋 ¡Hola! Gracias por agregarme. Soy <b>Remi</b>, el bot de "
            "administración de este grupo.\n\n"
            "📌 <b>Configúrame en 3 pasos:</b>\n"
            "1️⃣ Hazme <b>administrador</b> (permisos: borrar mensajes, banear, "
            "restringir y fijar)\n"
            "2️⃣ Escribe las reglas: <code>/poner_reglas</code>\n"
            "3️⃣ Da la bienvenida: <code>/poner_bienvenida</code>\n\n"
            "🛡️ Protección anti-spam: <code>/bloquear</code>, "
            "<code>/antiflood</code>, <code>/prohibidas</code>\n"
            "ℹ️ <code>/start</code> para el resumen · <code>/ayuda</code> para "
            "todos los comandos.",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except TelegramError as exc:
        logger.warning("No pude saludar al agregarme en %s: %s", chat.id, exc)


async def cmd_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/feedback | /sugerir | /bug [texto] — reportes directos al equipo del bot."""
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user:
        return
    texto = _template_text(msg).strip()
    comando = (msg.text or "").split()[0].split("@")[0].lstrip("/").lower()
    if not texto:
        await msg.reply_text(
            f"📨 Uso: <code>/{comando} [texto]</code> — o responde al mensaje "
            "con el problema.\nEjemplo: "
            f"<code>/{comando} El comando /quote no responde</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    kind = (
        "bug"
        if comando == "bug"
        else ("sugerencia" if comando in ("sugerir", "sugerencia") else "feedback")
    )
    db.execute(
        "INSERT INTO feedback (chat_id, user_id, kind, text, created_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (chat.id if chat else 0, user.id, kind, texto[:2000], int(time.time())),
    )

    resumen = (
        f"📨 <b>Nuevo {kind}</b>\n"
        f"• De: {_format_user_mention(user)} (<code>{user.id}</code>)\n"
        f"• Chat: <code>{chat.id if chat else 'privado'}</code>\n\n"
        f"{html.escape(texto[:1500])}"
    )
    destinos: set = set(SUDO_USERS)
    if FEEDBACK_CHAT:
        destinos.add(FEEDBACK_CHAT)
    enviados = 0
    for destino in destinos:
        try:
            await context.bot.send_message(
                destino, resumen, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
            enviados += 1
        except TelegramError:
            continue
    if enviados:
        await msg.reply_text(
            "✅ ¡Gracias! Tu reporte fue enviado al equipo del bot. 📨"
        )
    else:
        await msg.reply_text(
            "✅ ¡Gracias! Tu reporte quedó guardado para el equipo. 📨"
        )


# ==============================================================================
# 28b. DESARROLLADORES (ANALÍTICA), CONECTAR, PAREJAS, LIMPIAR BD,
#      MENCIONAR TODOS Y VERDAD O RETO
# ==============================================================================

# -------------------------- Analítica de uso (dev) ---------------------------

_cmd_usage_pending: Dict[Tuple[str, int], int] = {}
_bot_started_at = time.time()


def bump_command_usage(command: str, chat_id: int) -> None:
    """Cuenta un comando en memoria; se volca a la BD en las tareas periódicas."""
    key = (command or "?", int(chat_id or 0))
    _cmd_usage_pending[key] = _cmd_usage_pending.get(key, 0) + 1


def flush_command_usage() -> None:
    global _cmd_usage_pending
    if not _cmd_usage_pending:
        return
    pending, _cmd_usage_pending = _cmd_usage_pending, {}
    for (command, chat_id), uses in pending.items():
        try:
            _sumar_contador(
                "command_stats", {"command": command, "chat_id": chat_id}, "uses", uses
            )
        except Exception:  # noqa: BLE001 — un comando no debe romper el resto
            logger.exception("No pude guardar el uso del comando %s", command)


def dev_only(func):
    """Comandos exclusivos del equipo del bot (con aviso si no estás autorizado)."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        msg = update.effective_message
        if not user or user.id not in SUDO_USERS:
            logger.info(
                "Comando de desarrollador bloqueado para %s (SUDO_USERS=%s)",
                user.id if user else "?",
                SUDO_USERS or "vacío",
            )
            if msg and user:
                await msg.reply_text(
                    "⛔ Este comando es solo para el equipo del bot.\n\n"
                    f"Tu ID de Telegram es <code>{user.id}</code>. Si eres el "
                    "dueño del bot, añade ese número a la variable de entorno "
                    "<code>SUDO_USERS</code> del servidor (también acepta "
                    "<code>@tuusuario</code>) y reinicia el bot.",
                    parse_mode=ParseMode.HTML,
                )
            return
        try:
            return await func(update, context)
        except Exception:  # noqa: BLE001 — nunca dejar al usuario sin respuesta
            logger.exception("Error interno en el comando de desarrollador")
            if msg:
                await msg.reply_text(
                    "⚠️ El comando falló por un error interno (quedó registrado en "
                    "los logs del servidor). Inténtalo de nuevo en unos segundos."
                )
            return

    return wrapper


@dev_only
async def cmd_bot_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/botstatus — pulso general del bot para el equipo."""
    msg = update.effective_message
    if not msg:
        return
    flush_command_usage()
    flush_stats()
    filtro_grupos = (
        "chat_id < 0 OR chat_id IN (SELECT chat_id FROM chat_settings WHERE title != '')"
    )
    grupos = db.fetchone(
        f"SELECT COUNT(*) AS n FROM chat_settings WHERE {filtro_grupos}"
    )
    usuarios = db.fetchone("SELECT COUNT(*) AS n FROM stats")
    mensajes = db.fetchone("SELECT COALESCE(SUM(messages), 0) AS n FROM stats")
    usos = db.fetchone(
        f"SELECT COALESCE(SUM(uses), 0) AS n FROM command_stats WHERE {filtro_grupos}"
    )
    t0 = time.perf_counter()
    try:
        await context.bot.get_me()
        linea_api = f"• API de Telegram: <b>{(time.perf_counter() - t0) * 1000:.0f} ms</b>"
    except Exception:  # noqa: BLE001
        linea_api = "• API de Telegram: <b>sin respuesta</b>"
    t0 = time.perf_counter()
    db.fetchone("SELECT 1")
    db_ms = (time.perf_counter() - t0) * 1000
    tops_cmds = db.fetchall(
        f"SELECT command, SUM(uses) AS n FROM command_stats WHERE {filtro_grupos} "
        "GROUP BY command ORDER BY n DESC LIMIT 3"
    )
    catalogo = await _catalogo_grupos(context)
    titulos = {cid: t for cid, t in catalogo}
    tops_grupos = db.fetchall(
        "SELECT chat_id, SUM(uses) AS n FROM command_stats "
        "GROUP BY chat_id ORDER BY n DESC"
    )
    tops_grupos = [r for r in tops_grupos if int(r["chat_id"]) in titulos][:3]
    bloque = ""
    if tops_cmds:
        bloque += "\n\n🏆 <b>Comandos más usados</b>\n" + "\n".join(
            f"{i + 1}. <code>/{html.escape(r['command'])}</code> — <b>{int(r['n'])}</b>"
            for i, r in enumerate(tops_cmds)
        )
    if tops_grupos:
        bloque += "\n\n👥 <b>Grupos donde más se usa</b>\n" + "\n".join(
            f"• <b>{html.escape(titulos[int(r['chat_id'])])}</b> — {int(r['n'])} comandos"
            for r in tops_grupos
        )
    if bloque:
        bloque += "\n\n🔎 Desglose completo con <code>/uso</code>."
    uptime = int(time.time() - _bot_started_at)
    dias, resto = divmod(uptime, 86400)
    horas, resto = divmod(resto, 3600)
    minutos = resto // 60
    await reply_html(
        msg,
        "👨‍💻 <b>Estado del bot</b>\n"
        f"• Grupos con el bot: <b>{int(grupos['n']) if grupos else 0}</b>\n"
        f"• Usuarios vistos en grupos: <b>{int(usuarios['n']) if usuarios else 0}</b>\n"
        f"• Mensajes de grupo contados: <b>{int(mensajes['n']) if mensajes else 0}</b>\n"
        f"• Comandos usados en grupos: <b>{int(usos['n']) if usos else 0}</b>\n"
        f"• Base de datos: <b>{'PostgreSQL' if getattr(db, 'use_pg', False) else 'SQLite'}</b> "
        f"({db_ms:.1f} ms)\n"
        f"{linea_api}\n"
        f"• Tiempo activo: <b>{dias}d {horas}h {minutos}m</b>" + bloque,
    )


_errores_recientes: List[str] = []


@dev_only
async def cmd_bot_errors(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/errores — últimos errores internos del bot (para depurar)."""
    msg = update.effective_message
    if not msg:
        return
    if not _errores_recientes:
        await reply_html(
            msg, "🧯 <b>Errores recientes</b>\n\nNinguno registrado. ¡Todo en orden!"
        )
        return
    lineas = [f"• <code>{html.escape(e)}</code>" for e in _errores_recientes[-8:]]
    await reply_html(msg, "🧯 <b>Errores recientes</b>\n\n" + "\n".join(lineas))


@dev_only
async def cmd_bot_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ping — latencia del bot con Telegram y con la base de datos."""
    msg = update.effective_message
    if not msg:
        return
    t0 = time.perf_counter()
    try:
        await context.bot.get_me()
        api_txt = f"<b>{(time.perf_counter() - t0) * 1000:.0f} ms</b>"
    except Exception:  # noqa: BLE001
        api_txt = "<b>sin respuesta</b>"
    t0 = time.perf_counter()
    try:
        db.fetchone("SELECT 1")
        db_txt = f"<b>{(time.perf_counter() - t0) * 1000:.1f} ms</b>"
    except Exception:  # noqa: BLE001
        db_txt = "<b>sin respuesta</b>"
    await reply_html(
        msg,
        "🏓 <b>Pong!</b>\n"
        f"• API de Telegram: {api_txt}\n"
        f"• Base de datos: {db_txt}",
    )


def _norm_nombre(texto: str) -> str:
    """minúsculas, sin acentos ni espacios dobles — para comparar nombres."""
    s = unicodedata.normalize("NFKD", texto or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


_title_miss_cache: Dict[int, float] = {}
TITLE_MISS_TTL = 1800


async def _catalogo_grupos(context: ContextTypes.DEFAULT_TYPE) -> List[Tuple[int, str]]:
    """(chat_id, título) de los grupos conocidos.

    Los títulos se guardan en memoria y en chat_settings (se van rellenando
    solos conforme el bot ve mensajes); si faltan se preguntan a Telegram, con
    caché de fallos para no martillear la API.
    """
    out: List[Tuple[int, str]] = []
    # Solo grupos reales: los IDs positivos sin título son chats privados
    # (registros viejos de pruebas) y no deben aparecer como "grupos".
    rows = db.fetchall(
        "SELECT * FROM chat_settings WHERE chat_id < 0 OR title != '' ORDER BY chat_id"
    )
    ahora = time.time()
    for row in rows:
        try:
            chat_id = int(row.get("chat_id"))
        except (TypeError, ValueError):
            continue
        titulo = _chat_title_cache.get(chat_id) or str(row.get("title") or "").strip()
        if not titulo and ahora - _title_miss_cache.get(chat_id, 0.0) > TITLE_MISS_TTL:
            try:
                chat = await context.bot.get_chat(chat_id)
                titulo = (chat.title or "").strip()
                if titulo:
                    remember_chat_title(chat_id, titulo)
                else:
                    _title_miss_cache[chat_id] = ahora
            except Exception:  # noqa: BLE001 — sin acceso ≠ sin título
                _title_miss_cache[chat_id] = ahora
        out.append((chat_id, titulo or str(chat_id)))
    return out


def _buscar_grupos(consulta: str, catalogo: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """Resuelve la consulta a 0..n grupos.

    Acepta: ID exacto ("-100123"), número de la lista de /grupos ("3") o una
    parte del nombre ("soport" → «Soporte España»), sin importar mayúsculas,
    acentos ni emojis.
    """
    q = (consulta or "").strip()
    if not q:
        return []
    if q.lstrip("-").isdigit():
        valor = int(q)
        exactos = [item for item in catalogo if item[0] == valor]
        if exactos:
            return exactos
        if 1 <= valor <= len(catalogo):
            return [catalogo[valor - 1]]
        return []
    nq = _norm_nombre(q)
    return [item for item in catalogo if nq in _norm_nombre(item[1])]


@dev_only
async def cmd_bot_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/grupos — quién está usando el bot (con número, nombre e ID)."""
    msg = update.effective_message
    if not msg:
        return
    catalogo = await _catalogo_grupos(context)
    lineas: List[str] = []
    for numero, (chat_id, titulo) in enumerate(catalogo[:25], start=1):
        lineas.append(f"{numero}. <b>{html.escape(titulo)}</b> — <code>{chat_id}</code>")
    texto = f"👥 <b>Grupos que usan el bot</b> ({len(catalogo)})\n\n" + "\n".join(lineas)
    if len(catalogo) > 25:
        texto += f"\n\n… y {len(catalogo) - 25} más."
    texto += (
        "\n\n💡 Mira el uso de un grupo con <code>/uso &lt;número&gt;</code>, "
        "<code>/uso &lt;id&gt;</code> o <code>/uso &lt;parte del nombre&gt;</code>."
    )
    await reply_html(msg, texto)


@dev_only
async def cmd_bot_usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/uso [grupo] — funciones más usadas (global o de un grupo).

    El grupo se puede indicar por ID, por número de la lista de /grupos o por
    una parte de su nombre (sin distinguir mayúsculas ni acentos).
    """
    msg = update.effective_message
    if not msg:
        return
    flush_command_usage()
    consulta = " ".join(context.args or []).strip()

    grupo: Optional[Tuple[int, str]] = None
    if consulta.startswith("@") and len(consulta) > 1:
        # @username del grupo: lo resuelve Telegram directamente.
        try:
            chat = await context.bot.get_chat(consulta)
        except Exception:  # noqa: BLE001
            chat = None
        if chat is None:
            await reply_html(
                msg,
                f"🔍 No encontré el grupo <code>{html.escape(consulta)}</code>. "
                "Prueba con el número de <code>/grupos</code>, su ID o una parte "
                "del nombre.",
            )
            return
        titulo = (chat.title or "").strip() or consulta
        remember_chat_title(chat.id, titulo)
        grupo = (chat.id, titulo)
    elif consulta:
        catalogo = await _catalogo_grupos(context)
        coincidencias = _buscar_grupos(consulta, catalogo)
        if not coincidencias:
            await reply_html(
                msg,
                f"🔍 No encontré ningún grupo que coincida con «{html.escape(consulta)}».\n\n"
                "Puedes usar el <b>número</b> de la lista de <code>/grupos</code>, "
                "el <b>ID</b>, el <b>@username</b> o una <b>parte del nombre</b> "
                "(sin acentos ni mayúsculas).",
            )
            return
        if len(coincidencias) > 1:
            numeros = {cid: i + 1 for i, (cid, _) in enumerate(catalogo)}
            lineas = [
                f"{numeros.get(cid, '?')}. <b>{html.escape(t)}</b> — <code>{cid}</code>"
                for cid, t in coincidencias
            ]
            await reply_html(
                msg,
                "🔍 Encontré varios grupos:\n" + "\n".join(lineas)
                + "\n\nUsa <code>/uso &lt;número&gt;</code>, "
                "<code>/uso &lt;id&gt;</code> o una parte más específica del nombre.",
            )
            return
        grupo = coincidencias[0]

    if grupo:
        chat_id, titulo = grupo
        rows = db.fetchall(
            "SELECT command, SUM(uses) AS n FROM command_stats WHERE chat_id = %s "
            "GROUP BY command ORDER BY n DESC LIMIT 12",
            (chat_id,),
        )
        encabezado = f"📊 <b>Uso en</b> {html.escape(titulo)} <code>{chat_id}</code>"
    else:
        rows = db.fetchall(
            "SELECT command, SUM(uses) AS n FROM command_stats "
            "WHERE chat_id < 0 OR chat_id IN "
            "(SELECT chat_id FROM chat_settings WHERE title != '') "
            "GROUP BY command ORDER BY n DESC LIMIT 12"
        )
        encabezado = "📊 <b>Funciones más usadas (global)</b>"
    if not rows:
        await reply_html(msg, encabezado + "\n\nAún no hay datos de uso.")
        return
    lineas = [
        f"{i + 1}. <code>/{html.escape(r['command'])}</code> — <b>{int(r['n'])}</b>"
        for i, r in enumerate(rows)
    ]
    extra = ""
    if not grupo:
        tops = db.fetchall(
            "SELECT chat_id, SUM(uses) AS n FROM command_stats "
            "GROUP BY chat_id ORDER BY n DESC"
        )
        if tops:
            catalogo = await _catalogo_grupos(context)
            titulos = {cid: t for cid, t in catalogo}
            # Solo grupos reales: nada de IDs de chats privados viejos.
            tops = [r for r in tops if int(r["chat_id"]) in titulos][:5]
        if tops:
            catalogo = await _catalogo_grupos(context)
            titulos = {cid: t for cid, t in catalogo}
            extra = "\n\n🏆 <b>Grupos más activos</b>\n" + "\n".join(
                f"• <b>{html.escape(titulos.get(int(r['chat_id']), str(int(r['chat_id']))))}</b> "
                f"— {int(r['n'])} comandos"
                for r in tops
            )
    await reply_html(msg, encabezado + "\n" + "\n".join(lineas) + extra)


@dev_only
async def cmd_bot_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/broadcast [texto] — anuncio a todos los grupos del bot."""
    msg = update.effective_message
    if not msg:
        return
    texto = _template_text(msg).strip()
    if not texto:
        await reply_html(
            msg, "📣 Uso: <code>/broadcast [texto]</code> — se envía a todos los grupos del bot."
        )
        return
    rows = db.fetchall("SELECT chat_id FROM chat_settings")
    ok = fallo = 0
    for row in rows:
        try:
            await context.bot.send_message(int(row["chat_id"]), texto)
            ok += 1
        except TelegramError:
            fallo += 1
    await reply_html(msg, f"📣 Anuncio enviado a <b>{ok}</b> grupos ({fallo} con error).")


# ------------------------- Conectar (panel remoto) ---------------------------

_connect_cache: Dict[int, Tuple[float, List[Tuple[int, str]]]] = {}
CONNECT_CACHE_TTL = 300


async def _is_chat_admin(bot, user_id: int, chat_id: int) -> bool:
    if user_id in SUDO_USERS:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    status = getattr(member.status, "value", str(member.status))
    return status in ("creator", "administrator")


async def _user_managed_chats(bot, user_id: int) -> List[Tuple[int, str]]:
    """Grupos donde el usuario es admin y el bot está presente (con caché corta)."""
    cached = _connect_cache.get(user_id)
    if cached and time.time() - cached[0] < CONNECT_CACHE_TTL:
        return cached[1]
    rows = db.fetchall("SELECT chat_id FROM chat_settings")
    out: List[Tuple[int, str]] = []
    for row in rows[:60]:
        chat_id = int(row["chat_id"])
        if not await _is_chat_admin(bot, user_id, chat_id):
            continue
        titulo = str(chat_id)
        try:
            chat = await bot.get_chat(chat_id)
            titulo = chat.title or titulo
        except TelegramError:
            pass
        out.append((chat_id, titulo))
    _connect_cache[user_id] = (time.time(), out)
    return out


def _connect_panel_text(settings: Dict[str, Any], titulo: str) -> str:
    verif = "activada" if int(settings.get("verif_enabled") or 0) else "desactivada"
    flood = int(settings.get("flood_limit") or 0)
    flood_txt = (
        f"{flood} msg / {settings.get('flood_window') or 10}s"
        if flood > 0
        else "desactivado"
    )
    canal = (settings.get("force_channel") or "").strip() or "desactivado"
    noche = (settings.get("nightmode_start") or "").strip() or "desactivado"
    return (
        f"🔗 <b>Panel de {html.escape(titulo)}</b>\n\n"
        f"✅ Verificación: <b>{verif}</b>\n"
        f"🌊 Antiflood: <b>{flood_txt}</b>\n"
        f"📢 Canal obligatorio: <b>{html.escape(canal)}</b>\n"
        f"🌙 Modo nocturno: <b>{html.escape(noche)}</b>\n\n"
        "Elige una acción:"
    )


def _connect_panel_kb(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔇 Silenciar grupo", callback_data=f"ca:{chat_id}:silenciar"),
                InlineKeyboardButton("🔊 Abrir grupo", callback_data=f"ca:{chat_id}:abrir"),
            ],
            [
                InlineKeyboardButton("✅ Verificación ON/OFF", callback_data=f"ca:{chat_id}:verif"),
                InlineKeyboardButton("🌊 Antiflood ON/OFF", callback_data=f"ca:{chat_id}:flood"),
            ],
            [
                InlineKeyboardButton("📜 Reglas", callback_data=f"ca:{chat_id}:reglas"),
                InlineKeyboardButton("📊 Estadísticas", callback_data=f"ca:{chat_id}:stats"),
            ],
            [
                InlineKeyboardButton("🔄 Actualizar", callback_data=f"con:{chat_id}"),
                InlineKeyboardButton("⬅ Mis grupos", callback_data="con:lista"),
            ],
        ]
    )


async def cmd_connect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/conectar — panel de administración remota desde el privado."""
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user:
        return
    if chat and chat.type != ChatType.PRIVATE:
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Abrir panel en privado",
                        url=f"https://t.me/{context.bot.username or 'Its_RemiBot'}?start=conectar",
                    )
                ]
            ]
        )
        await msg.reply_text(
            "🔗 El panel remoto funciona en privado: ábrelo allí.", reply_markup=kb
        )
        return
    grupos = await _user_managed_chats(context.bot, user.id)
    if not grupos:
        await msg.reply_text(
            "🔗 Aún no administro ningún grupo tuyo. Agrégame a uno y hazme admin."
        )
        return
    filas = [
        [InlineKeyboardButton(f"👥 {titulo[:28]}", callback_data=f"con:{cid}")]
        for cid, titulo in grupos[:10]
    ]
    await msg.reply_text(
        f"🔗 <b>Panel remoto</b> — elige un grupo ({len(grupos)} disponibles):",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(filas),
    )


async def _handle_connect_callback(query, data: str, context) -> None:
    user = query.from_user
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Este panel es solo en privado.", show_alert=True)
        return
    if data == "con:lista":
        await query.answer()
        grupos = await _user_managed_chats(context.bot, user.id)
        filas = [
            [InlineKeyboardButton(f"👥 {titulo[:28]}", callback_data=f"con:{cid}")]
            for cid, titulo in grupos[:10]
        ]
        await _update_menu_message(
            query,
            f"🔗 <b>Panel remoto</b> — elige un grupo ({len(grupos)} disponibles):",
            reply_markup=InlineKeyboardMarkup(filas),
        )
        return
    try:
        chat_id = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return
    if not await _is_chat_admin(context.bot, user.id, chat_id):
        await query.answer("No administras ese grupo.", show_alert=True)
        return
    await query.answer()
    settings = ensure_chat(chat_id)
    titulo = str(chat_id)
    try:
        chat = await context.bot.get_chat(chat_id)
        titulo = chat.title or titulo
    except TelegramError:
        pass
    await _update_menu_message(
        query, _connect_panel_text(settings, titulo), reply_markup=_connect_panel_kb(chat_id)
    )


async def _handle_connect_action(query, data: str, context) -> None:
    try:
        _pref, cid_s, action = data.split(":", 2)
        chat_id = int(cid_s)
    except (ValueError, IndexError):
        await query.answer()
        return
    user = query.from_user
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        await query.answer("Este panel es solo en privado.", show_alert=True)
        return
    if not await _is_chat_admin(context.bot, user.id, chat_id):
        await query.answer("No administras ese grupo.", show_alert=True)
        return

    settings = ensure_chat(chat_id)
    if action == "silenciar":
        try:
            await context.bot.set_chat_permissions(chat_id, MUTE_PERMISSIONS)
            await query.answer("🔇 Grupo silenciado.")
        except TelegramError as exc:
            await query.answer(f"No pude: {exc}", show_alert=True)
            return
    elif action == "abrir":
        try:
            await context.bot.set_chat_permissions(chat_id, UNMUTE_PERMISSIONS)
            await query.answer("🔊 Grupo abierto.")
        except TelegramError as exc:
            await query.answer(f"No pude: {exc}", show_alert=True)
            return
    elif action == "verif":
        nuevo = 0 if int(settings.get("verif_enabled") or 0) else 1
        set_chat_setting(chat_id, verif_enabled=nuevo)
        await query.answer("✅ Verificación " + ("activada" if nuevo else "desactivada."))
    elif action == "flood":
        if int(settings.get("flood_limit") or 0) > 0:
            set_chat_setting(chat_id, flood_limit=0)
            await query.answer("🌊 Antiflood desactivado.")
        else:
            set_chat_setting(
                chat_id, flood_limit=5, flood_window=10, flood_action="silenciar"
            )
            await query.answer("🌊 Antiflood activado (5 msgs / 10s → silencio).")
    elif action in ("reglas", "stats"):
        await query.answer()
        if action == "reglas":
            rules = (ensure_chat(chat_id).get("rules") or "").strip() or "(sin reglas)"
            await query.message.reply_text(f"📜 Reglas del grupo:\n\n{rules[:3500]}")
        else:
            flush_stats()
            total = db.fetchone(
                "SELECT COALESCE(SUM(messages), 0) AS n, COUNT(*) AS u "
                "FROM stats WHERE chat_id = %s",
                (chat_id,),
            )
            await query.message.reply_text(
                f"📊 Mensajes contados: <b>{int(total['n']) if total else 0}</b>\n"
                f"👤 Usuarios activos: <b>{int(total['u']) if total else 0}</b>",
                parse_mode=ParseMode.HTML,
            )
        return
    else:
        await query.answer()
        return

    settings = ensure_chat(chat_id)
    titulo = str(chat_id)
    try:
        chat = await context.bot.get_chat(chat_id)
        titulo = chat.title or titulo
    except TelegramError:
        pass
    await _update_menu_message(
        query, _connect_panel_text(settings, titulo), reply_markup=_connect_panel_kb(chat_id)
    )


# --------------------------------- Parejas -----------------------------------

_last_ship: Dict[int, float] = {}
SHIP_COOLDOWN = 20 * 3600  # una pareja cada 20 h por grupo


async def _user_label(bot, user_id: int) -> str:
    try:
        u = await bot.get_chat(user_id)
        nombre = html.escape(u.first_name or u.username or str(user_id))
        return f'<a href="tg://user?id={user_id}">{nombre}</a>'
    except TelegramError:
        return f'<a href="tg://user?id={user_id}">usuario</a>'


async def cmd_ship(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pareja — la pareja del día entre miembros activos."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if time.time() - _last_ship.get(chat.id, 0) < SHIP_COOLDOWN and not await is_user_admin(
        update, context
    ):
        await msg.reply_text("⏳ La pareja del día ya salió; vuelve mañana 💘")
        return
    users = db.fetchall(
        "SELECT user_id FROM stats WHERE chat_id = %s ORDER BY messages DESC LIMIT 60",
        (chat.id,),
    )
    candidatos = [int(r["user_id"]) for r in users]
    if len(candidatos) < 2:
        await msg.reply_text(
            "💘 Necesito al menos dos miembros activos para formar una pareja."
        )
        return
    a, b = random.sample(candidatos, 2)
    semilla = f"{chat.id}:{time.strftime('%Y-%m-%d')}:{min(a, b)}:{max(a, b)}"
    compat = random.Random(semilla).randint(50, 100)
    _last_ship[chat.id] = time.time()
    label_a = await _user_label(context.bot, a)
    label_b = await _user_label(context.bot, b)
    corazones = "💞" * max(1, compat // 20)
    await reply_html(
        msg,
        f"💘 <b>Pareja del día</b>\n\n{label_a} 💝 {label_b}\n"
        f"💍 Compatibilidad: <b>{compat}%</b> {corazones}\n\n"
        "<i>Que vivan felices… hasta mañana 😌</i>",
    )


# -------------------------------- Limpiar BD --------------------------------

CLEAN_DB_TABLES: Dict[str, str] = {
    "advertencias": "warns",
    "stats": "stats",
    "filtros": "filters",
    "notas": "notes",
    "verificaciones": "verifications",
    "feedback": "feedback",
    "comandos": "disabled_commands",
}


def _clean_db_execute(chat_id: int, key: str) -> Tuple[int, str]:
    if key == "todo":
        total = 0
        partes: List[str] = []
        for nombre, tabla in CLEAN_DB_TABLES.items():
            row = db.fetchone(
                f"SELECT COUNT(*) AS n FROM {tabla} WHERE chat_id = %s", (chat_id,)
            )
            n = int(row["n"]) if row else 0
            total += n
            if n:
                db.execute(f"DELETE FROM {tabla} WHERE chat_id = %s", (chat_id,))
            partes.append(f"• {nombre}: {n}")
        invalidate_filters(chat_id)
        return total, "🧽 Limpieza completa ✅\n" + "\n".join(partes)
    tabla = CLEAN_DB_TABLES.get(key)
    if not tabla:
        return 0, "No conozco ese tipo de registros."
    row = db.fetchone(f"SELECT COUNT(*) AS n FROM {tabla} WHERE chat_id = %s", (chat_id,))
    n = int(row["n"]) if row else 0
    db.execute(f"DELETE FROM {tabla} WHERE chat_id = %s", (chat_id,))
    if key == "filtros":
        invalidate_filters(chat_id)
    return n, f"🧽 Borrados <b>{n}</b> registros de <b>{key}</b> ✅"


@admin_only
async def cmd_clean_db(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/limpiar_bd [qué] — con botones de confirmación si no se indica nada."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    if not args:
        filas = [
            [InlineKeyboardButton(f"🧽 {nombre}", callback_data=f"bd:{chat.id}:{nombre}")]
            for nombre in CLEAN_DB_TABLES
        ]
        filas.append(
            [InlineKeyboardButton("💣 Borrar TODO", callback_data=f"bd:{chat.id}:todo")]
        )
        await msg.reply_text(
            "🧽 <b>Limpiar registros del grupo</b>\n\n"
            "Elige qué borrar (no se puede deshacer):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(filas),
        )
        return
    key = args[0].lower()
    if key not in CLEAN_DB_TABLES and key != "todo":
        await reply_html(
            msg,
            "🧽 Uso: <code>/limpiar_bd [" + "|".join(CLEAN_DB_TABLES) + "|todo]</code>",
        )
        return
    _count, texto = _clean_db_execute(chat.id, key)
    await reply_html(msg, texto)


async def _handle_clean_db_callback(query, data: str, context) -> None:
    try:
        _pref, cid_s, key = data.split(":", 2)
        chat_id = int(cid_s)
    except (ValueError, IndexError):
        await query.answer()
        return
    if not await _is_chat_admin(context.bot, query.from_user.id, chat_id):
        await query.answer("Solo administradores pueden borrar.", show_alert=True)
        return
    count, texto = _clean_db_execute(chat_id, key)
    await query.answer(f"Borrados {count} registros.")
    try:
        await query.edit_message_text(texto, parse_mode=ParseMode.HTML)
    except BadRequest:
        pass


# ------------------------------ Mencionar Todos ------------------------------

_last_announce: Dict[int, float] = {}
ANNOUNCE_COOLDOWN = 600  # 10 minutos entre anuncios


@admin_only
async def cmd_announce(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/anuncio [texto] — anuncio con menciones a los miembros activos."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    texto = _template_text(msg).strip()
    if not texto:
        await msg.reply_text(
            "📣 Uso: <code>/anuncio [texto]</code> (o responde a un mensaje).",
            parse_mode=ParseMode.HTML,
        )
        return
    if time.time() - _last_announce.get(chat.id, 0) < ANNOUNCE_COOLDOWN and not await is_user_admin(
        update, context
    ):
        await msg.reply_text("⏳ Espera unos minutos entre anuncios.")
        return
    _last_announce[chat.id] = time.time()
    await reply_html(msg, f"📢 <b>Anuncio</b>\n\n{html.escape(texto)[:2500]}")
    users = db.fetchall(
        "SELECT user_id FROM stats WHERE chat_id = %s ORDER BY messages DESC LIMIT 60",
        (chat.id,),
    )
    menciones = [f'<a href="tg://user?id={int(r["user_id"])}">👤</a>' for r in users]
    if not menciones:
        return
    for i in range(0, len(menciones), 30):
        await reply_html(msg, "🔔 " + " ".join(menciones[i : i + 30]))


# ------------------------------ Verdad o Reto -------------------------------

VERDADES: Tuple[str, ...] = (
    "¿Cuál fue tu primera impresión de este grupo?",
    "¿A quién del grupo le escribirías si solo pudieras elegir a una persona?",
    "¿Cuál es tu emoji favorito y por qué?",
    "¿Cuánto tiempo pasas al día con el teléfono?",
    "¿Si pudieras cambiar tu nombre, cuál elegirías?",
    "¿Cuál es tu miedo más raro?",
    "¿Qué canción te da vergüenza que te guste?",
    "¿Cuál es el mejor consejo que te han dado?",
    "¿Alguna vez has leído los mensajes de alguien sin responder a propósito?",
    "Si tuvieras que borrar una app de tu teléfono, ¿cuál sería?",
    "¿Cuál es tu sueño pendiente este año?",
    "¿A quién admiras más de las personas que conoces?",
    "¿Cuál es la cosa más vergonzosa que has buscado en internet?",
    "¿Cuántas alarmas pones para levantarte?",
    "¿Cuál es tu snack favorito para madrugar?",
)

RETOS: Tuple[str, ...] = (
    "Envía la última foto de tu galería (sin borrar nada 😌).",
    "Cambia tu nombre en el grupo por 'Leyenda' durante 1 hora.",
    "Manda un audio diciendo 'soy la leyenda del grupo' con voz de locutor.",
    "Escribe un poema de 4 versos para el grupo.",
    "Hazle un cumplido sincero a la última persona que escribió.",
    "Reacciona con 😂 a los últimos 5 mensajes del chat.",
    "Cuenta un chiste malo a propósito.",
    "Dibuja algo y mándalo como foto.",
    "Usa solo emojis durante los próximos 10 minutos en el grupo.",
    "Manda un sticker que describa cómo te sientes hoy.",
    "Escribe tu frase motivacional más cliché.",
    "Saluda a alguien del grupo con un texto largo y dramático.",
    "Pon el estado de tu perfil algo relacionado con este grupo.",
    "Cuenta algo que hayas aprendido esta semana.",
    "Manda un mensaje de voz cantando el coro de tu canción favorita.",
)


async def _pick_game_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Optional[Tuple[int, str]]:
    target_id, target_name, _rest = await resolve_mod_target(update, context)
    if target_id is not None:
        return target_id, target_name or str(target_id)
    chat = update.effective_chat
    if not chat:
        return None
    users = db.fetchall(
        "SELECT user_id FROM stats WHERE chat_id = %s ORDER BY messages DESC LIMIT 60",
        (chat.id,),
    )
    candidatos = [int(r["user_id"]) for r in users]
    if not candidatos:
        return None
    uid = random.choice(candidatos)
    return uid, await _user_label(context.bot, uid)


async def cmd_truth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/verdad [usuario]"""
    msg = update.effective_message
    if not msg:
        return
    target = await _pick_game_target(update, context)
    if not target:
        await msg.reply_text("🎲 No encontré a nadie para la verdad.")
        return
    uid, nombre = target
    await reply_html(
        msg,
        f"🎲 <b>Verdad para {nombre}</b>\n\n"
        f"{random.choice(VERDADES)}",
    )


async def cmd_dare(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/reto [usuario]"""
    msg = update.effective_message
    if not msg:
        return
    target = await _pick_game_target(update, context)
    if not target:
        await msg.reply_text("🔥 No encontré a nadie para el reto.")
        return
    uid, nombre = target
    await reply_html(
        msg,
        f"🔥 <b>Reto para {nombre}</b>\n\n{random.choice(RETOS)}",
    )


async def cmd_truth_or_dare(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/verdadoreto [usuario] — el usuario elige con botones."""
    msg = update.effective_message
    if not msg:
        return
    target = await _pick_game_target(update, context)
    if not target:
        await msg.reply_text("🎲 No encontré a nadie para jugar.")
        return
    uid, nombre = target
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎲 Verdad", callback_data=f"vt:{uid}:v"),
                InlineKeyboardButton("🔥 Reto", callback_data=f"vt:{uid}:r"),
            ]
        ]
    )
    await msg.reply_text(
        f"🎲 <b>Verdad o Reto para {nombre}</b>\n\n"
        "Que elija pulsando un botón (solo le sirve a esa persona):",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def _handle_truth_dare(query, data: str, context) -> None:
    try:
        _pref, uid_s, tipo = data.split(":", 2)
        uid = int(uid_s)
    except (ValueError, IndexError):
        await query.answer()
        return
    user = query.from_user
    if not user or user.id != uid:
        await query.answer("¡Esto no va para ti! 😅", show_alert=True)
        return
    titulo, pregunta = (
        ("🎲 Verdad", random.choice(VERDADES))
        if tipo == "v"
        else ("🔥 Reto", random.choice(RETOS))
    )
    await query.answer()
    try:
        await query.edit_message_text(
            f"{titulo} para <b>{html.escape(user.first_name or 'ti')}</b>:\n\n{pregunta}",
            parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        pass


# ==============================================================================
# 29. ARRANQUE DEL BOT Y REGISTRO DE HANDLERS
# ==============================================================================

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Error no controlado: %s", context.error)


async def on_chat_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Al volverse supergrupo, Telegram cambia el chat_id: hay que mover los datos."""
    msg = update.effective_message
    if not msg or not msg.migrate_to_chat_id:
        return
    old_id, new_id = msg.chat.id, msg.migrate_to_chat_id
    for table in ("chat_settings", "warns", "notes", "filters", "disabled_commands",
                  "fed_chats", "fed_bans", "verifications", "stats"):
        try:
            db.execute(
                f"UPDATE {table} SET chat_id = %s WHERE chat_id = %s",
                (new_id, old_id),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Migración de %s falló: %s", table, exc)
    invalidate_chat(old_id)
    invalidate_chat(new_id)
    invalidate_filters(old_id)
    invalidate_filters(new_id)
    invalidate_fed(old_id)
    invalidate_fed(new_id)
    logger.info("Chat migrado %s -> %s (configuración conservada)", old_id, new_id)

async def main() -> None:
    if not TOKEN:
        raise RuntimeError("Falta la variable de entorno TOKEN.")

    runner = await start_keepalive_server()

    try:
        db.init_schema()
        logger.info(
            "Base de datos inicializada en %s",
            "Neon PostgreSQL" if USE_POSTGRES else "SQLite local",
        )
    except Exception as exc:
        logger.exception("Error inicializando la base de datos al arrancar: %s", exc)
    builder = Application.builder().token(TOKEN)
    # El rate limiter es opcional: si el paquete aiolimiter no está instalado,
    # AIORateLimiter puede fallar al construirse (no solo al importarse).
    rate_limiter_ok = False
    if AIORateLimiter is not None:
        try:
            builder = builder.rate_limiter(AIORateLimiter())
            rate_limiter_ok = True
        except Exception as exc:
            logger.warning("Rate limiter no disponible: %s", exc)
    if rate_limiter_ok:
        logger.info("Rate limiter activado.")
    else:
        logger.warning(
            "El bot arranca sin rate limiter. Instala "
            "'python-telegram-bot[rate-limiter]' (o aiolimiter) para activarlo."
        )
    application = builder.build()

    # Comandos principales (nombres en español; el inglés queda como alias)
    application.add_handler(CommandHandler(["inicio", "start"], cmd_start))
    application.add_handler(CommandHandler(["ayuda", "help"], cmd_help))
    application.add_handler(CallbackQueryHandler(on_callback))

    # Advertencias
    application.add_handler(CommandHandler(["advertir", "warn"], cmd_warn))
    application.add_handler(CommandHandler(["perdonar", "unwarn"], cmd_unwarn))
    application.add_handler(CommandHandler(["advertencias", "warns"], cmd_warns))
    application.add_handler(
        CommandHandler(["limite_advertencias", "warnlimit"], cmd_warnlimit)
    )

    # Notas y filtros
    application.add_handler(CommandHandler(["guardar", "save"], cmd_save))
    application.add_handler(CommandHandler(["nota", "notas", "get"], cmd_get))
    application.add_handler(CommandHandler(["filtro", "filter"], cmd_filter))
    application.add_handler(CommandHandler(["quitar_filtro", "stopfilter"], cmd_unfilter))
    application.add_handler(CommandHandler(["filtros", "filters"], cmd_listfilters))
    application.add_handler(CommandHandler(["modo_adulto", "nsfw"], cmd_nsfw_toggle))
    application.add_handler(CommandHandler("id", cmd_get_file_id))
    application.add_handler(
        CommandHandler(["administradores", "admins"], cmd_admins)
    )

    # Sanciones (banear / expulsar / silenciar)
    application.add_handler(CommandHandler(["banear", "ban", "tban"], cmd_ban))
    application.add_handler(CommandHandler(["desbanear", "unban"], cmd_unban))
    application.add_handler(CommandHandler(["expulsar", "kick"], cmd_kick))
    application.add_handler(
        CommandHandler(["silenciar", "mute", "tmute"], cmd_mute)
    )
    application.add_handler(CommandHandler(["quitar_silencio", "unmute"], cmd_unmute))
    application.add_handler(CommandHandler(["limpiar", "purge"], cmd_purge))
    application.add_handler(CommandHandler(["reportar", "report"], cmd_report))

    # Reglas y bienvenida / despedida
    application.add_handler(CommandHandler(["poner_reglas", "setrules"], cmd_setrules))
    application.add_handler(CommandHandler(["reglas", "rules"], cmd_rules))
    application.add_handler(CommandHandler(["borrar_reglas", "clearrules"], cmd_clearrules))
    application.add_handler(
        CommandHandler(["poner_bienvenida", "setwelcome"], cmd_setwelcome)
    )
    application.add_handler(
        CommandHandler(["borrar_bienvenida", "resetwelcome"], cmd_resetwelcome)
    )
    application.add_handler(
        CommandHandler(["poner_despedida", "setgoodbye"], cmd_setgoodbye)
    )
    application.add_handler(
        CommandHandler(["borrar_despedida", "resetgoodbye"], cmd_resetgoodbye)
    )

    application.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_member)
    )
    left_member_filter = (
        getattr(filters.StatusUpdate, "LEFT_CHAT_MEMBER", None)
        or getattr(filters.StatusUpdate, "LEFT_CHAT_MEMBERS", None)
    )
    if left_member_filter is not None:
        application.add_handler(MessageHandler(left_member_filter, on_left_member))
    migrate_filter = getattr(filters.StatusUpdate, "MIGRATE", None)
    if migrate_filter is not None:
        application.add_handler(MessageHandler(migrate_filter, on_chat_migrate))

    # Cuando alguien agrega al bot a un grupo: saludo y configuración rápida.
    application.add_handler(
        ChatMemberHandler(on_bot_added, ChatMemberHandler.MY_CHAT_MEMBER)
    )

    # Reportes de testers: /feedback · /sugerir · /bug
    application.add_handler(
        CommandHandler(["feedback", "sugerir", "sugerencia", "bug"], cmd_feedback)
    )

    # Desarrolladores (analítica del bot; solo para SUDO_USERS)
    application.add_handler(
        CommandHandler(["botstatus", "estado_bot"], cmd_bot_status)
    )
    application.add_handler(CommandHandler(["grupos", "botgroups"], cmd_bot_groups))
    application.add_handler(CommandHandler(["uso", "botusage"], cmd_bot_usage))
    application.add_handler(
        CommandHandler(["broadcast", "anuncio_global"], cmd_bot_broadcast)
    )
    application.add_handler(
        CommandHandler(["errores", "errors", "log_errores"], cmd_bot_errors)
    )
    application.add_handler(CommandHandler(["ping", "latencia"], cmd_bot_ping))

    # Conectar (panel remoto desde privado)
    application.add_handler(
        CommandHandler(["conectar", "connect", "panel"], cmd_connect)
    )

    # Parejas, limpiar BD, mencionar todos y verdad o reto
    application.add_handler(CommandHandler(["pareja", "ship"], cmd_ship))
    application.add_handler(CommandHandler(["limpiar_bd", "cleandb"], cmd_clean_db))
    application.add_handler(
        CommandHandler(
            ["anuncio", "mencionar_todos", "mentionall", "avisar"], cmd_announce
        )
    )
    application.add_handler(CommandHandler(["verdad", "truth"], cmd_truth))
    application.add_handler(CommandHandler(["reto", "dare"], cmd_dare))
    application.add_handler(
        CommandHandler(["verdadoreto", "vrd", "tord"], cmd_truth_or_dare)
    )

    for action_name, action_cfg in ACTION_COMMANDS.items():
        names = [action_name] + list(action_cfg.get("aliases", []))
        application.add_handler(CommandHandler(names, cmd_action_gif))

    # Utilidades de diversión (dado, moneda, decisiones, gritos...)
    application.add_handler(
        CommandHandler(
            [
                "dado", "roll", "moneda", "toss", "decidir", "decide",
                "bola8", "gritar", "shout", "hombros", "shrug",
                "voltear", "table",
            ],
            cmd_fun_utils,
        )
    )

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_filters)
    )

    # Antispam (bloqueos, antiflood y palabras prohibidas). Va en grupo -1 para
    # procesarse antes que el resto y poder borrar el mensaje a tiempo.
    application.add_handler(
        MessageHandler(
            filters.ALL
            & ~filters.COMMAND
            & ~STATUS_UPDATE_FILTER
            & ~filters.ChatType.PRIVATE,
            on_antispam,
        ),
        group=-1,
    )

    # Bloqueos, antiflood y lista negra
    application.add_handler(CommandHandler(["bloquear", "bloqueos", "lock", "locks"], cmd_lock))
    application.add_handler(CommandHandler(["desbloquear", "unlock"], cmd_unlock))
    application.add_handler(
        CommandHandler(["bloqueo_accion", "lockaction"], cmd_lock_action)
    )
    application.add_handler(CommandHandler(["antiflood", "flood"], cmd_antiflood))
    application.add_handler(CommandHandler(["prohibidas", "blacklist"], cmd_blacklist))
    application.add_handler(
        CommandHandler(["prohibida_accion", "blacklistaction"], cmd_blacklist_action)
    )

    # Gestión del grupo
    application.add_handler(CommandHandler(["promover", "promote"], cmd_promote))
    application.add_handler(CommandHandler(["degradar", "demote"], cmd_demote))
    application.add_handler(CommandHandler(["fijar", "pin"], cmd_pin))
    application.add_handler(CommandHandler(["desfijar", "unpin"], cmd_unpin))

    # Información
    application.add_handler(
        CommandHandler(["info", "informacion", "quien"], cmd_info)
    )

    # Verificación de miembros y canal obligatorio (los botones van en on_callback)
    application.add_handler(
        CommandHandler(["verificacion", "captcha", "verification"], cmd_verification)
    )
    application.add_handler(
        CommandHandler(
            ["canal_obligatorio", "fsub", "forcesubscribe"], cmd_force_channel
        )
    )

    # Canal de registros (logs)
    application.add_handler(
        CommandHandler(["registros", "logs", "logchannel"], cmd_logchannel)
    )

    # Modo nocturno
    application.add_handler(
        CommandHandler(["modo_nocturno", "nightmode"], cmd_nightmode)
    )

    # Desactivar comandos por grupo
    application.add_handler(CommandHandler(["desactivar", "disable"], cmd_disable))
    application.add_handler(CommandHandler(["activar", "enable"], cmd_enable))
    application.add_handler(
        CommandHandler(["desactivados", "disabled"], cmd_disabled_list)
    )

    # Federaciones (baneos compartidos entre grupos)
    application.add_handler(
        CommandHandler(["crear_federacion", "newfed"], cmd_fed_create)
    )
    application.add_handler(
        CommandHandler(["unirse_federacion", "joinfed"], cmd_fed_join)
    )
    application.add_handler(
        CommandHandler(["fed_invitar", "fedinvite"], cmd_fed_invite)
    )
    application.add_handler(
        CommandHandler(["salir_federacion", "leavefed"], cmd_fed_leave)
    )
    application.add_handler(CommandHandler(["fed_info", "fedinfo"], cmd_fed_info))
    application.add_handler(CommandHandler(["fed_banear", "fedban"], cmd_fed_ban))
    application.add_handler(
        CommandHandler(["fed_desbanear", "fedunban"], cmd_fed_unban)
    )
    application.add_handler(
        CommandHandler(["fed_banlist", "fedbans"], cmd_fed_banlist)
    )

    # Citas, stickers, idioma, traductor y estadísticas
    application.add_handler(CommandHandler(["q", "quote", "cita", "citar"], cmd_quote))
    application.add_handler(
        CommandHandler(["buscarcita", "bq", "findquote"], cmd_search_quote)
    )
    application.add_handler(
        CommandHandler(["packcitas", "qcitas", "quotepack"], cmd_group_quote_pack)
    )
    application.add_handler(CommandHandler(["kang", "robar"], cmd_kang))
    application.add_handler(CommandHandler(["pack", "mipack"], cmd_pack))
    application.add_handler(CommandHandler(["idioma", "lang", "language"], cmd_lang))
    application.add_handler(
        CommandHandler(["traducir", "translate", "tr"], cmd_translate)
    )
    application.add_handler(CommandHandler(["stats", "estadisticas"], cmd_stats))
    application.add_error_handler(on_error)

    # Desactivar comandos por grupo: construimos el mapa de alias y envolvemos
    # los callbacks de todos los CommandHandler para respetar disabled_commands.
    for handlers in application.handlers.values():
        for handler in handlers:
            if isinstance(handler, CommandHandler):
                names = sorted(handler.commands)
                canonical = names[0]
                for name in names:
                    _CMD_ALIASES.setdefault(name, canonical)
                handler.callback = gate_disabled(handler.callback)

    await application.initialize()
    await application.start()
    await application.updater.start_polling(drop_pending_updates=True)
    bot_state.bot = application.bot
    logger.info("Bot iniciado correctamente.")
    if SUDO_USERS or SUDO_USERNAMES:
        await resolve_sudo_usernames(application.bot)
        logger.info("Equipo del bot (SUDO_USERS): %s", sorted(SUDO_USERS))
    else:
        logger.warning(
            "⚠️ SUDO_USERS está vacío: /botstatus, /grupos, /uso y /broadcast "
            "no funcionarán para nadie. Configura la variable en el servidor."
        )

    try:
        while True:
            await asyncio.sleep(30)
            try:
                await run_periodic_tasks()
            except Exception:
                logger.exception("Error en las tareas periódicas")
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
