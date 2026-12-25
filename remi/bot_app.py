"""Remi — lógica principal del bot (handlers, menús, servicios)."""
from __future__ import annotations

import asyncio
import glob
import hashlib
import html
import io
import json
import os
import random
import re
import time
import unicodedata
import aiohttp
import telegram
from collections import deque
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple
from aiohttp import web
from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeDefault,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatAction, ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    BaseRateLimiter,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from telegram import InputSticker
except ImportError:
    InputSticker = None

from remi.config import (
    ANNOUNCE_URL,
    BAN_GIF_PATH,
    FEEDBACK_CHAT,
    PORT,
    SUDO_USERNAMES,
    SUDO_USERS,
    SUPPORT_URL,
    TOKEN,
    WEDDING_GIF_PATH,
    USE_POSTGRES,
    WELCOME_GIF_PATH,
    WELCOME_VIDEO_PATH,
    logger,
)
from remi.database import db
from remi.ai import ask_ai, close_session as close_ai_session, generate_image

STATUS_UPDATE_FILTER = getattr(filters.StatusUpdate, "ALL", None) or filters.StatusUpdate


# ==============================================================================

_settings_cache: Dict[int, Dict[str, Any]] = {}
_filters_cache: Dict[int, Dict[str, str]] = {}
_SETTINGS_CACHE_MAX = 2000
_FILTERS_CACHE_MAX = 500


def as_bool(value: Any) -> bool:
    """Normaliza booleanos de Postgres (bool) y SQLite (0/1/'t'/'f')."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}
    return bool(value)


def _trim_cache(cache: dict, max_size: int) -> None:
    extra = len(cache) - max_size
    if extra <= 0:
        return
    for key in list(cache.keys())[:extra]:
        cache.pop(key, None)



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
        _trim_cache(_filters_cache, _FILTERS_CACHE_MAX)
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
    _trim_cache(_settings_cache, _SETTINGS_CACHE_MAX)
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


async def safe_reply_html(msg, text: str, chat=None, bot=None) -> None:
    """Manda un mensaje SÍ o SÍ (reintentos + respaldos). Nunca lanza.

    Se usa en los avisos importantes (p. ej. el resumen de /aceptar_todas):
    si el 'reply' falla (flood-wait, mensaje borrado…) se manda suelto al chat
    y, en último caso, con el bot directamente.
    """
    for _ in (1, 2):
        try:
            await msg.reply_text(text, parse_mode=ParseMode.HTML)
            return
        except BadRequest:
            try:
                await msg.reply_text(text)
                return
            except RetryAfter as exc:
                await asyncio.sleep(min(int(exc.retry_after) + 1, 30))
            except TelegramError:
                break
        except RetryAfter as exc:
            await asyncio.sleep(min(int(exc.retry_after) + 1, 30))
        except TelegramError:
            break
    destino = chat or getattr(msg, "chat", None)
    try:
        if destino is not None:
            await destino.send_message(text, parse_mode=ParseMode.HTML)
            return
    except Exception:  # noqa: BLE001 — se prueba el último recurso
        pass
    try:
        cid = getattr(msg, "chat_id", None)
        if bot is not None and cid:
            await bot.send_message(cid, text, parse_mode=ParseMode.HTML)
            return
    except Exception:  # noqa: BLE001
        pass
    logger.warning("No pude enviar el mensaje: %s", text[:120])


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
PROTECTED_COMMANDS = {"inicio", "start", "ayuda", "help", "privacidad", "privacy", "activar", "enable", "desactivar", "disable"}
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
            ("Botones del panel", "Tras usar /conectar: silenciar/abrir el chat, activar verificación o antiflood, ver reglas y estadísticas."),
        ],
        "examples": "/conectar",
    },
    "Parejas": {
        "emoji": "👫",
        "status": "done",
        "desc": "La pareja del día: dos miembros activos al azar con su compatibilidad. Y matrimonios reales (globales): propón boda, la otra persona acepta con botones, sale GIF de celebración, y puedes ver la relación o divorciarte.",
        "commands": [
            ("/pareja", "Publica la pareja del día del grupo."),
            ("/casar @usuario", "Propone matrimonio (o responde a su mensaje). Aceptan con botones."),
            ("/relacion", "Tarjeta de la pareja: fecha de boda, días juntos e historial."),
            ("/divorciar", "Se acabó el amor (con confirmación). Admins pueden forzarlo."),
        ],
        "examples": "/casar @usuario\n/relacion\n/divorciar",
    },
    "IA Gratis": {
        "emoji": "🤖",
        "status": "done",
        "desc": "Una IA que se llama Remi: responde cuando la nombras en el chat, sabe qué hace cada comando del bot y además genera imágenes. Todo sin coste y sin configurar nada.",
        "commands": [
            ("Nombrar a Remi", "Escribe 'Remi' en el mensaje (o respóndele) y la IA contesta sola."),
            ("/ia <pregunta>", "Pregunta directa a la IA (también sabe los comandos)."),
            ("/imagen <descripción>", "Genera una imagen con IA a partir del texto."),
            ("/resumen [cantidad]", "Resume con IA los últimos mensajes recientes del grupo (en memoria)."),
            ("/chatbot on|off", "Admins: enciende/apaga las respuestas automáticas al nombrar a Remi."),
        ],
        "examples": "oye Remi, ¿qué hace /banear?\n/ia ¿cómo pongo bienvenidas?\n/resumen 50\n/imagen un gato astronauta en la luna",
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
            ("/limpiar_bd [qué]", "Borra directo: advertencias, stats, actividad, filtros, notas, verificaciones, feedback, comandos, bloqueos, listanegra, citas, afk, solicitudes, karma o todo."),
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
            ("/iaestado", "Comprueba qué IA está configurada y si responde (solo equipo)."),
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
    "Solicitudes de Unión": {
        "emoji": "🚪",
        "status": "done",
        "desc": "Aprueba o rechaza en lote todas las solicitudes de unión pendientes del grupo (con un solo resumen al terminar).",
        "commands": [
            ("/aceptar_todas", "Acepta de una vez todas las solicitudes pendientes del grupo. (Solo administradores)"),
            ("/rechazar_todas", "Rechaza de una vez todas las solicitudes pendientes. (Solo administradores)"),
            ("/solicitudes", "Abre esta sección; los administradores además ven las pendientes y el estado del lote."),
        ],
        "examples": "/aceptar_todas\n/solicitudes",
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
        "desc": "Moderación compartida entre varios grupos: un solo baneo vale para todos. Flujo simple con código de invitación (sin aprobaciones extra).",
        "commands": [
            ("/federacion crear [nombre]", "Crea la federación en este grupo."),
            ("/federacion invitar", "Genera un código de un solo uso (24 h)."),
            ("/federacion unir CODIGO", "Une este grupo al momento (el código autoriza)."),
            ("/federacion agregar", "Si eres el dueño, añade este grupo sin código."),
            ("/federacion", "Estado de la federación del grupo."),
            ("/fedban [@usuario] [motivo]", "Banea en TODOS los grupos de la federación."),
            ("/fedunban [@usuario]", "Quita el baneo global."),
            ("/federacion baneos", "Lista los baneos compartidos."),
            ("/federacion salir", "Saca este grupo de la federación."),
        ],
        "examples": "/federacion crear Mi Comunidad\n/federacion invitar\n/federacion unir ABC123\n/fedban @spammer publicidad",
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
            ("/promover [título]", "Promueve a administrador al usuario (responde a su mensaje o indica su @usuario)."),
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
        "examples": "/silenciar 30m flood\n/silenciar 1d spam\n/banear 7d publicidad constante\nDuraciones: 30s, 15m, 2h, 1d, 1w",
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
        "desc": "Gestiona el grupo automáticamente por horarios, con la zona horaria de tu país. Dos modos: full (cierra el grupo salvo admins) o parcial (eliges qué no se puede enviar, con botones). La primera vez te guía paso a paso. Con /free dejas hablar a alguien y le quitas las sanciones.",
        "commands": [
            ("/modo_nocturno on", "Activa el modo nocturno; la 1.ª vez te guía paso a paso."),
            ("/modo_nocturno [inicio] [fin] [full|parcial]", "Horario y modo de una vez, p. ej. 23:00 07:00 parcial."),
            ("/modo_nocturno zona [país]", "Pone tu zona horaria y confirma con la hora actual."),
            ("/modo_nocturno modo full|parcial", "Full cierra todo; parcial eliges qué bloquear."),
            ("/modo_nocturno bloquear", "Botones para elegir qué no enviar (texto, videos, audios…)."),
            ("/modo_nocturno off", "Desactiva el modo nocturno sin borrar la configuración."),
            ("/free [usuario]", "Deja hablar a ese usuario (incluso de noche) y le quita advertencias."),
        ],
        "examples": "/modo_nocturno on\n/modo_nocturno zona Colombia\n/modo_nocturno 23:00 07:00 parcial\n/free",
    },
    "Notas": {
        "emoji": "📝",
        "status": "done",
        "desc": "Guarda información importante del grupo y recupérala cuando la necesites. Soporta botones: [Etiqueta](buttonurl://https://enlace)",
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
        "desc": "Convierte cualquier mensaje en un sticker de cita: la foto y el nombre de quien habla, su texto tal cual (con negrita, cursiva, código y emojis) y la foto o sticker del mensaje. Cada cita se puede votar con 😂😭😡 (un voto por persona) y todas quedan guardadas en el grupo: pack de citas descargable y explorador paginado.",
        "commands": [
            ("/q", "Responde a un mensaje y el bot lo convierte en sticker de cita."),
            ("/q [texto]", "Crea una cita con tu propio texto."),
            ("/buscarcita", "Explora todas las citas del grupo (o las de un usuario con @usuario)."),
            ("/packcitas", "Muestra el pack del grupo con todas las citas guardadas."),
            ("/citasfrecuencia", "Cada cuántos mensajes salen citas automáticas (off/a menudo/a veces/rara vez)."),
        ],
        "examples": "/q\n/buscarcita\n/packcitas",
    },
    "AFK": {
        "emoji": "🌙",
        "status": "done",
        "desc": "Avisa de quién está ausente: al ponerse AFK se notifica en el chat y, al volver a escribir, se celebra su regreso con el tiempo que estuvo fuera. Si al ponerte AFK respondes a un sticker, GIF o foto, se usa como pantalla de ausencia.",
        "commands": [
            ("/afk", "Te marca como ausente."),
            ("/afk <motivo>", "Te marca como ausente con un motivo."),
            ("/afk (respondiendo a sticker/GIF/foto)", "Usa ese archivo como pantalla de ausencia (acepta motivo)."),
            ("brb", "Activa AFK automáticamente sin comando."),
            ("brb <motivo>", "Activa AFK sin comando y añade un motivo."),
        ],
        "examples": "/afk\n/afk vuelvo en 10\nbrb",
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
        "desc": "Envía tus comentarios, sugerencias o errores al equipo del bot. Los reportes llegan al tema (topic) «Feedback / Devs» del grupo de soporte y se avisa a los desarrolladores con un 🔔.",
        "commands": [
            ("/feedback [texto]", "Cualquier comentario para el equipo."),
            ("/sugerir [texto]", "Sugiere una función nueva."),
            ("/bug [texto]", "Reporta un error (puedes responder al mensaje del problema)."),
            ("/feedback_destino", "(Admin) fija el tema/grupo al que llegan los reportes."),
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
    "Karma": {
        "emoji": "✨",
        "status": "done",
        "desc": "Sistema de reputación del grupo. Responde a otro miembro con +1, ++, 👍, ❤️ o «gracias» para darle un punto de karma (cooldown de 60 s por pareja).",
        "commands": [
            ("/karma", "Muestra tus puntos y puesto (o los del usuario al que respondes)."),
            ("/topkarma", "Ranking Top 10 de los miembros con más karma del grupo."),
        ],
        "examples": "/karma\n/topkarma",
    },
    "Ranking": {
        "emoji": "🏆",
        "status": "done",
        "desc": "Clasificación de mensajes del grupo: quién escribe más, con gráfico y periodos de 24 horas, 7 y 30 días. Cada grupo puede activarlo o desactivarlo.",
        "commands": [
            ("/ranking", "Muestra la clasificación con gráfico (24 h, 7 días, 30 días)."),
            ("/ranking hoy|semana|mes", "Abre directamente en el periodo que quieras."),
            ("/ranking on|off", "Activa o desactiva el ranking del grupo (solo admins)."),
        ],
        "examples": "/ranking\n/ranking mes\n/ranking off",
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
        "Canal Obligatorio", "Solicitudes de Unión", "Federaciones", "Modo Nocturno",
    ],
    [
        "Información", "Notas", "Filtros", "Idioma", "Traductor", "Citas", "AFK",
        "Stickers", "Ranking", "Karma", "Fuentes",
        "Limpiar BD", "Desarrolladores", "Feedback",
    ],
    [
        "Diversión", "Parejas", "Verdad o Reto", "NSFW", "IA Gratis",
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


_DESC_COL = 33   # columna donde empieza la descripción (como en Akami)
_DESC_W = 14     # ancho de la columna de descripción (líneas cortas)
_MONO_MAX = 47   # ancho máximo del recuadro (para que quepa en móvil)


def _wrap_mono(text: str, width: int, indent: str = "") -> List[str]:
    """Parte el texto en líneas del ancho dado (sangría en continuaciones)."""
    out: List[str] = []
    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            out.append("")
            continue
        trozos: List[str] = []
        line = ""
        for word in words:
            trial = f"{line} {word}".strip()
            if len(trial) <= width - len(indent):
                line = trial
                continue
            if line:
                trozos.append(line)
            while len(word) > width - len(indent):
                trozos.append(word[: width - len(indent)])
                word = word[width - len(indent) :]
            line = word
        if line:
            trozos.append(line)
        out.append(trozos[0])
        out.extend(indent + ln for ln in trozos[1:])
    return out


def _pre_block(lines: List[str]) -> str:
    """Recuadro monoespaciado de Telegram (el look de la imagen de Akami)."""
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def _row_two_col(cmd_line: str, desc: str, col: int = _DESC_COL, width: int = _DESC_W) -> List[str]:
    """Fila de la tabla: comando a la izquierda y descripción a la derecha."""
    desc_lines = _wrap_mono((desc or "").strip().upper(), width) if desc else []
    rows: List[str] = []
    if desc_lines and len(cmd_line) < col:
        rows.append(cmd_line.ljust(col) + desc_lines[0])
        resto = desc_lines[1:]
    else:
        rows.append(cmd_line)
        resto = desc_lines
    rows.extend(" " * col + ln for ln in resto)
    return rows


def build_module_text(name: str) -> str:
    """Ficha de un módulo en recuadro estilo Akami: comando | descripción."""
    mod = MODULES.get(name)
    if not mod:
        return _pre_block(
            [
                "\U0001f4e6 » COMANDOS DISPONIBLES",
                f"PARA {name} :",
                "",
                "MÓDULO DISPONIBLE EN EL BOT.",
            ]
        )
    if mod.get("action") == "quick_commands":
        return build_quick_commands_text()
    emoji = mod.get("emoji", "\U0001f4e6")
    lines = [
        f"{emoji} » COMANDOS DISPONIBLES",
        f"PARA {name} :",
        "",
    ]
    if mod.get("status") != "done":
        lines.append("\U0001f51c PRÓXIMAMENTE")
        lines.extend(
            _wrap_mono(
                "ESTE MÓDULO TODAVÍA NO ESTÁ EN EL BOT; LLEGARÁ PRONTO.", _MONO_MAX
            )
        )
        return _pre_block(lines)
    for cmd, ayuda in mod.get("commands") or []:
        if cmd.startswith("/"):
            lines.extend(_row_two_col(f"> {cmd}", ayuda))
            lines.append("")
        else:
            # Bloque especial (listas de comandos por categorías).
            lines.append(cmd.upper())
            for ln in (ayuda or "").splitlines():
                if ln.strip():
                    lines.extend(_wrap_mono(ln.strip(), _MONO_MAX))
            lines.append("")
    if mod.get("examples"):
        lines.append("\U0001f4a1 EJEMPLO:")
        for ln in mod["examples"].splitlines():
            if ln.strip():
                lines.extend(_wrap_mono(ln.strip(), _MONO_MAX))
    while lines and not lines[-1]:
        lines.pop()
    return _pre_block(lines)


_QUICK_COL = 24   # columna de la lista rápida (comandos más cortos)
_QUICK_DESC = 22  # ancho de descripción de la lista rápida

_QUICK_SECTIONS: List[Tuple[str, List[Tuple[str, str]]]] = [
    ("\U0001f528 MODERACIÓN", [
        ("banear", "BANEA; ES PERMANENTE."),
        ("desbanear", "LE DEJA VOLVER."),
        ("expulsar", "LO SACA SIN BLOQUEO."),
        ("silenciar", "LE QUITA EL HABLA."),
        ("quitar_silencio", "LE DEJA HABLAR."),
    ]),
    ("⚠️ ADVERTENCIAS", [
        ("advertir", "SUMA ADVERTENCIA."),
        ("perdonar", "QUITA ADVERTENCIA."),
        ("advertencias", "VE EL CONTADOR."),
        ("limite_advertencias", "CAMBIA EL LÍMITE."),
    ]),
    ("🌙 AFK", [
        ("afk", "TE MARCA COMO AUSENTE."),
        ("brb", "ATAJO: MISMO QUE /afk."),
    ]),
    ("\U0001f5d1\ufe0f LIMPIEZA", [
        ("limpiar", "BORRA MENSAJES."),
    ]),
    ("\U0001f4dc REGLAS Y BIENVENIDA", [
        ("reglas", "MUESTRA LAS REGLAS."),
        ("poner_reglas", "GUARDA LAS REGLAS."),
        ("borrar_reglas", "ELIMINA LAS REGLAS."),
        ("poner_bienvenida", "MENSAJE AL ENTRAR."),
        ("borrar_bienvenida", "DESACTIVA BIENVENIDA."),
        ("poner_despedida", "MENSAJE AL SALIR."),
        ("borrar_despedida", "DESACTIVA DESPEDIDA."),
    ]),
    ("\U0001f4dd NOTAS Y FILTROS", [
        ("guardar", "GUARDA UNA NOTA."),
        ("nota", "MUESTRA UNA NOTA."),
        ("filtro", "RESPUESTA POR PALABRA."),
        ("quitar_filtro", "ELIMINA UN FILTRO."),
        ("filtros", "LISTA LOS FILTROS."),
    ]),
    ("\U0001f6e1\ufe0f GRUPO", [
        ("administradores", "LISTA DE ADMINS."),
        ("promover", "DA ADMIN."),
        ("degradar", "QUITA EL ADMIN."),
        ("fijar", "FIJA EL MENSAJE."),
        ("desfijar", "QUITA EL FIJADO."),
        ("info", "DATOS DE USUARIO."),
    ]),
    ("\U0001f6e1\ufe0f PROTECCIÓN", [
        ("bloquear", "BLOQUEA CONTENIDO."),
        ("desbloquear", "LO PERMITE OTRA VEZ."),
        ("bloqueos", "ESTADO DE BLOQUEOS."),
        ("antiflood", "CORTA EL FLOOD."),
        ("prohibidas", "LISTA NEGRA."),
    ]),
    ("✅ VERIFICACIÓN Y ACCESO", [
        ("verificacion", "CAPTCHA DE ACCESO."),
        ("canal_obligatorio", "EXIGE UN CANAL."),
        ("aceptar_todas", "APRUEBA SOLICITUDES."),
        ("rechazar_todas", "RECHAZA SOLICITUDES."),
        ("solicitudes", "VE ESTA SECCIÓN."),
    ]),
    ("\U0001f3db\ufe0f FEDERACIONES", [
        ("crear_federacion", "BANEOS COMPARTIDOS."),
        ("fed_banear", "BANEA EN TODA LA FED."),
        ("fed_info", "DATOS DE LA FED."),
    ]),
    ("⚙️ CONFIGURACIÓN", [
        ("registros", "CANAL DE LOGS."),
        ("modo_nocturno", "SILENCIO POR NOCHE."),
        ("desactivar", "APAGA UN COMANDO."),
        ("activar", "LO VUELVE A PERMITIR."),
        ("idioma", "CAMBIA EL IDIOMA."),
    ]),
    ("\U0001f4ca EXTRAS", [
        ("q", "MENSAJE A STICKER."),
        ("kang", "GUARDA STICKERS."),
        ("pack", "TU PACK DE STICKERS."),
        ("traducir", "TRADUCE TEXTOS."),
        ("ia", "PREGUNTA A LA IA."),
        ("imagen", "IMAGEN CON IA."),
        ("chatbot", "IA AUTOMÁTICA ON/OFF."),
        ("ranking", "CLASIFICACIÓN DEL GRUPO."),
        ("pareja", "LA PAREJA DEL DÍA."),
        ("casar", "PROPÓN MATRIMONIO."),
        ("relacion", "LA TARJETA DE LA PAREJA."),
        ("divorciar", "FIN DEL AMOR."),
        ("conectar", "PANEL EN PRIVADO."),
    ]),
    ("\U0001f3b2 JUEGOS", [
        ("verdad · /reto · /verdadoreto", "JUEGOS DE GRUPO."),
        ("anuncio", "MENCIONA ACTIVOS."),
    ]),
    ("\U0001f4e8 AYUDA", [
        ("reportar", "AVISA A LOS ADMINS."),
        ("feedback", "COMENTARIOS AL EQUIPO."),
        ("sugerir", "SUGERIR FUNCIONES."),
        ("bug", "REPORTAR ERRORES."),
    ]),
]


def build_quick_commands_text() -> str:
    """Lista rápida con todos los comandos, en el mismo recuadro a dos columnas."""
    lines: List[str] = [
        "\U0001f6e0\ufe0f » COMANDOS DISPONIBLES",
        "PARA Administración :",
        "",
    ]
    for titulo, comandos in _QUICK_SECTIONS:
        lines.append(titulo)
        for cmd, desc in comandos:
            lines.extend(_row_two_col(f"> /{cmd}", desc, _QUICK_COL, _QUICK_DESC))
        lines.append("")
    lines.extend(
        _wrap_mono(
            "\U0001f4a1 TRUCO: RESPONDE AL MENSAJE DEL USUARIO "
            "O ESCRIBE SU @USUARIO O ID.",
            _MONO_MAX,
        )
    )
    return _pre_block(lines)

# ==============================================================================
# 11. MENÚ DE AYUDA (/inicio, /ayuda)
# ==============================================================================

def build_setup_steps() -> str:
    """Tarjeta con los 3 pasos de configuración (/start en grupo y alta del bot)."""
    return (
        "<blockquote><b>📌 3 pasos para empezar</b>\n"
        "<i>1️⃣ Hazme administrador (borrar, banear, restringir y fijar)\n"
        "2️⃣ Reglas: <code>/poner_reglas</code>\n"
        "3️⃣ Bienvenida: <code>/poner_bienvenida</code></i></blockquote>"
    )


def build_welcome_text(first_name: Optional[str] = None) -> str:
    from remi.help_cards import card, footer, header

    disponibles, proximamente = count_modules()
    return (
        header("BIENVENIDO", f"¡Hola, {first_name or 'usuario'}!")
        + "\n\n"
        + "<i>Soy <b>Remi</b>, tu bot de gestión de grupos: "
        "modero, organizo y mantengo tu grupo en orden.</i>"
        + "\n\n"
        + card(
            "📊 Estado del bot",
            f"✅ {disponibles} módulos activos  ·  🔜 {proximamente} en camino",
            mono=False,
        )
        + "\n\n"
        + card(
            "⚡ Accesos rápidos",
            "• /resumen — Resume la charla reciente con IA\n"
            "• /karma · /topkarma — Reputación del grupo\n"
            "• /limpiar_bd — Limpia registros del grupo",
            mono=False,
        )
        + "\n\n"
        + footer()
    )

def build_functions_text(first_name: Optional[str] = None, page: int = 0) -> str:
    from remi.help_cards import card, footer, header

    eyebrow = f"¡Hola, {first_name}!" if first_name else "CENTRO DE FUNCIONES"
    titulo = (
        FUNCTION_PAGE_TITLES[page]
        if 0 <= page < len(FUNCTION_PAGE_TITLES)
        else "📚 Funciones"
    )
    return (
        header(eyebrow, titulo)
        + "\n\n"
        + card(
            "🧭 Cómo usarlo",
            f"Toca un módulo para ver qué hace y cómo se usa · "
            f"Página {page + 1} de {len(FUNCTION_PAGES)}",
            mono=False,
        )
        + "\n\n"
        + "<i>✅ Disponible   ·   🔜 Próximamente</i>"
        + "\n\n"
        + footer()
    )

def build_start_keyboard(username: Optional[str] = None) -> InlineKeyboardMarkup:
    bot_user = username or "Its_RemiBot"
    rows = [
        [
            InlineKeyboardButton(
                "➕ Agregar a un grupo",
                url=f"https://t.me/{bot_user}?startgroup=true",
            )
        ],
        [
            InlineKeyboardButton("✨ Funciones", callback_data="funcs:0"),
            InlineKeyboardButton("❓ FAQ", callback_data="mod:0:FAQ"),
        ],
    ]
    if ANNOUNCE_URL:
        rows.append(
            [
                InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL),
                InlineKeyboardButton("📢 Anuncios", url=ANNOUNCE_URL),
            ]
        )
        rows.append([InlineKeyboardButton("🔒 Privacidad", callback_data="privacidad")])
    else:
        rows.append(
            [
                InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL),
                InlineKeyboardButton("🔒 Privacidad", callback_data="privacidad"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def build_privacy_text() -> str:
    from remi.help_cards import card, footer, header

    return (
        header("POLÍTICA DE PRIVACIDAD", "Remi")
        + "\n\n"
        + "<i>Remi solo guarda lo necesario para moderar y funcionar.</i>\n\n"
        + card(
            "📋 Datos que tratamos",
            "• IDs de chats/usuarios, @usernames y nombres visibles\n"
            "• Configuración, filtros, notas, bloqueos y lista negra\n"
            "• Advertencias, sanciones, verificaciones y federaciones\n"
            "• Actividad, karma, matrimonios, AFK y solicitudes de unión\n"
            "• Mensajes enviados con /feedback, /sugerir o /bug",
            mono=False,
        )
        + "\n\n"
        + card(
            "🚫 Qué NO hacemos",
            "• No pedimos ni guardamos contraseñas ni datos de pago\n"
            "• No vendemos ni cedemos tus datos a terceros\n"
            "• El búfer de /resumen solo vive en memoria (no se guarda en BD)\n"
            "• No guardamos fotos de perfil ni está dirigido a menores de 13 años",
            mono=False,
        )
        + "\n\n"
        + card(
            "🌐 Servicios externos",
            "• Traducción: Google Translate / MyMemory\n"
            "• IA: Gemini, Cerebras, OpenRouter, Groq y/o Pollinations\n"
            "• Almacenamiento: PostgreSQL o SQLite local del servidor",
            mono=False,
        )
        + "\n\n"
        + card(
            "🗑️ Tus derechos",
            "• Usa /limpiar_bd para borrar los registros de tu grupo\n"
            "• Para acceso o eliminación personal, escribe en Soporte\n"
            "• Responsable: TheBestOne · Actualizado: 21 de diciembre de 2026",
            mono=False,
        )
        + "\n\n"
        + footer()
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
        from remi.help_cards import footer, header

        await msg.reply_text(
            header("CONFIGURACIÓN RÁPIDA", "¡Hola! Soy Remi")
            + "\n\n"
            + build_setup_steps()
            + "\n\n"
            + "<i>🛡️ Prueba: <code>/bloquear</code> · <code>/antiflood</code> · "
            "<code>/prohibidas</code> · <code>/ayuda</code> para todo</i>"
            + "\n\n"
            + footer(),
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    user = update.effective_user
    caption = build_welcome_text(user.first_name if user else None)
    markup = build_start_keyboard(context.bot.username)

    if WELCOME_VIDEO_PATH and os.path.exists(WELCOME_VIDEO_PATH) and os.path.getsize(WELCOME_VIDEO_PATH) > 100:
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

    if WELCOME_GIF_PATH and os.path.exists(WELCOME_GIF_PATH) and os.path.getsize(WELCOME_GIF_PATH) > 100:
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

async def cmd_privacidad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/privacidad — política de privacidad del bot."""
    msg = update.effective_message
    if not msg:
        return
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅ Volver al inicio", callback_data="start")]]
    )
    await msg.reply_text(
        build_privacy_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )

# ---------------------- Menú de módulo (tarjetas de texto) ------------------
_MODULE_CARD_CACHE: Dict[str, List[str]] = {}


async def _module_card_pages(name: str) -> List[str]:
    """Páginas HTML del menú del módulo (estilo tarjetas, sin imágenes)."""
    if name not in _MODULE_CARD_CACHE:
        from remi.help_cards import module_card_pages, quick_commands_card_pages

        mod = MODULES.get(name) or {}
        if mod.get("action") == "quick_commands":
            _MODULE_CARD_CACHE[name] = quick_commands_card_pages(_QUICK_SECTIONS)
        else:
            _MODULE_CARD_CACHE[name] = module_card_pages(name, mod)
    return _MODULE_CARD_CACHE[name]


async def context_bot_send_text(query, text: str, reply_markup=None) -> None:
    msg = query.message
    await query.get_bot().send_message(
        chat_id=msg.chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
        message_thread_id=getattr(msg, "message_thread_id", None),
    )


async def _show_module_cards(
    query,
    page: int,
    name: str,
    card_page: int = 0,
    back_data: Optional[str] = None,
    back_label: Optional[str] = None,
) -> None:
    """Muestra el menú del módulo como texto con tarjetas (con paginación si es largo)."""
    cards = await _module_card_pages(name)
    card_page = max(0, min(card_page, len(cards) - 1))
    nav: List[InlineKeyboardButton] = []
    if len(cards) > 1:
        nav = [
            InlineKeyboardButton(
                "◁", callback_data=f"mp:{page}:{name}:{(card_page - 1) % len(cards)}"
            ),
            InlineKeyboardButton(f"{card_page + 1}/{len(cards)}", callback_data="noop"),
            InlineKeyboardButton(
                "▷", callback_data=f"mp:{page}:{name}:{(card_page + 1) % len(cards)}"
            ),
        ]
    rows = [nav] if nav else []
    rows.append(
        [
            InlineKeyboardButton(
                back_label or "⬅ Volver a funciones",
                callback_data=back_data or f"funcs:{page}",
            )
        ]
    )
    kb = InlineKeyboardMarkup(rows)
    text = cards[card_page]

    msg = query.message
    has_media = bool(msg and (msg.photo or msg.animation or msg.video or msg.document))
    if has_media:
        # Un mensaje con foto/video no se puede convertir en texto: se reemplaza.
        try:
            await msg.delete()
        except TelegramError:
            pass
        await context_bot_send_text(query, text, kb)
        return
    try:
        if msg:
            await msg.edit_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await context_bot_send_text(query, text, kb)
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return
        logger.warning("Error editando menú de módulo: %s", exc)
        await context_bot_send_text(query, text, kb)


async def _update_menu_message(
    query, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    msg = query.message
    # Si el mensaje es la imagen de un módulo, no se puede convertir en texto:
    # se borra y se manda el menú como mensaje nuevo.
    if msg and msg.photo:
        try:
            await msg.delete()
        except TelegramError:
            pass
        await context_bot_send_text(query, text, reply_markup)
        return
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
        if data.startswith("fed:"):
            await _handle_fed_callback(query, data, context)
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
        if data.startswith("ub:"):
            await _handle_unban_button(query, data)
            return
        if data.startswith("v:"):
            await handle_verify_callback(query, data, context)
            return
        if data.startswith("nm:"):
            await _handle_nightmode_callback(query, data, context)
            return
        if data.startswith("mar:"):
            await _handle_marriage_callback(query, data, context)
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
            await _show_module_cards(
                query,
                0,
                "Comandos de Administración",
                0,
                back_data="start",
                back_label="⬅ Volver al inicio",
            )
        elif data.startswith("rank:"):
            periodo = data.split(":", 1)[1]
            if periodo not in _RANK_PERIODS:
                periodo = "semana"
            await query.answer()
            await _show_ranking(query, periodo)
        elif data == "privacidad":
            await query.answer()
            await _update_menu_message(
                query,
                build_privacy_text(),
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
        elif data == "noop":
            await query.answer()
        elif data.startswith("mp:"):
            _, page_str, rest = data.split(":", 2)
            mod_name, _, ip = rest.rpartition(":")
            await query.answer()
            await _show_module_cards(query, int(page_str), mod_name, int(ip))
        elif data.startswith("mod:"):
            _, page_str, mod_name = data.split(":", 2)
            page = int(page_str)
            await query.answer()
            if mod_name == "FAQ":
                back_kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅ Volver al inicio", callback_data="start")]]
                )
                await _update_menu_message(query, FAQ_TEXT, reply_markup=back_kb)
                return
            try:
                await _show_module_cards(query, page, mod_name, 0)
            except Exception as exc:
                logger.warning("Menú de módulo falló (%s): %s", mod_name, exc)
                back_kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "⬅ Volver a funciones", callback_data=f"funcs:{page}"
                            )
                        ]
                    ]
                )
                await _update_menu_message(
                    query,
                    build_module_text(mod_name),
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
    "<code>/expulsar @usuario motivo</code>\n"
    "💡 Si no encuentra al usuario por <code>@usuario</code>, responde a uno "
    "de sus mensajes."
)


def remember_user_handle(chat_id: int, user) -> None:
    """Recuerda @usuario → id de quien escribe, para poder citarlo en comandos.

    Muchos usuarios nunca le dan /start al bot, así que la API de Telegram no
    sabe quién es @usuario; con esta caché (por grupo) sí se puede resolver."""
    if not user or not getattr(user, "username", None):
        return
    uname = str(user.username).lstrip("@").lower()
    if not uname:
        return
    now = int(time.time())
    name = _full_name(user)
    try:
        db.execute(
            "INSERT INTO user_handles (chat_id, username, user_id, name, updated_at)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (chat_id, username) DO UPDATE SET"
            " user_id = %s, name = %s, updated_at = %s",
            (chat_id, uname, user.id, name, now, user.id, name, now),
        )
    except Exception:  # noqa: BLE001 — es solo una caché, nunca rompe un comando
        pass


async def lookup_user_by_username(
    bot, chat_id: int, raw: str
) -> Tuple[Optional[int], Optional[str]]:
    """(user_id, nombre) de un @usuario: API de Telegram y, si falla, cachés."""
    uname = (raw or "").strip().lstrip("@")
    if not uname:
        return None, None
    # 1) API de Telegram (funciona si el usuario ya interactuó con el bot).
    try:
        info = await bot.get_chat(uname)
        if info.type == ChatType.PRIVATE:
            return info.id, (info.first_name or info.username or uname)
    except Exception:  # noqa: BLE001 — «chat not found» si nunca habló con el bot
        pass
    low = uname.lower()
    # 2) Quienes ya han escrito en este grupo (caché guardada).
    try:
        row = db.fetchone(
            "SELECT user_id, name FROM user_handles"
            " WHERE chat_id = %s AND username = %s",
            (chat_id, low),
        )
        if row:
            return int(row.get("user_id") or 0), (row.get("name") or f"@{uname}")
    except Exception:  # noqa: BLE001
        pass
    # 3) Citas guardadas del grupo (quien hizo una cita con /q).
    try:
        row = db.fetchone(
            "SELECT user_id, name FROM quotes"
            " WHERE chat_id = %s AND lower(username) = %s LIMIT 1",
            (chat_id, f"@{low}"),
        )
        if row:
            return int(row.get("user_id") or 0), (row.get("name") or f"@{uname}")
    except Exception:  # noqa: BLE001
        pass
    # 4) Mensajes recientes en memoria.
    for m in reversed(_quote_buffer.get(chat_id, [])):
        if (m.get("username") or "").lower() == f"@{low}":
            return int(m.get("user_id") or 0), (m.get("name") or f"@{uname}")
    return None, None


def _args_sin_mencion(msg, args: List[str]) -> List[str]:
    """Quita de los argumentos los tokens que forman la mención citada."""
    rest = list(args)
    for ent in getattr(msg, "entities", None) or []:
        if getattr(ent, "type", "") not in ("mention", "text_mention"):
            continue
        try:
            tokens = msg.parse_entity(ent).split()
        except Exception:  # noqa: BLE001
            continue
        for tok in tokens:
            if rest and rest[0] == tok:
                rest.pop(0)
        break
    return rest


async def resolve_mod_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[Optional[int], Optional[str], List[str]]:
    """Devuelve (user_id, nombre, args_restantes) desde la respuesta o @usuario / ID.

    Acepta, en este orden: responder a un mensaje del usuario, mención directa
    (incluso de quien no tiene @usuario), @usuario / ID como argumento."""
    msg = update.effective_message
    chat = update.effective_chat
    args = list(context.args or [])
    if not msg:
        return None, None, args
    chat_id = chat.id if chat else 0
    if msg.reply_to_message and msg.reply_to_message.from_user:
        user = msg.reply_to_message.from_user
        remember_user_handle(chat_id, user)
        return user.id, (user.first_name or user.username or str(user.id)), args
    # Mención con usuario: Telegram la manda como entidad (con el objeto usuario
    # si el citado no tiene @usuario). Así /promote al usuario etiquetado funciona.
    for ent in getattr(msg, "entities", None) or []:
        if getattr(ent, "type", "") != "text_mention":
            continue
        user = getattr(ent, "user", None)
        if user:
            remember_user_handle(chat_id, user)
            return (
                user.id,
                (user.first_name or user.username or str(user.id)),
                _args_sin_mencion(msg, args),
            )
    if not args:
        return None, None, args
    ref, rest = args[0], args[1:]
    if ref.lstrip("-").isdigit():
        return int(ref), ref, rest
    uid, name = await lookup_user_by_username(context.bot, chat_id, ref)
    if uid:
        return uid, name, rest
    return None, None, args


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

    if action in ("ban", "mute"):
        duration, reason = split_duration_and_reason(rest)
    else:
        duration, reason = None, rest.strip()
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
            try:
                await chat.unban_member(target_id, only_if_banned=True)
            except TelegramError as unban_exc:
                logger.warning("Kick parcial en %s para %s (unban falló): %s", chat.id, target_id, unban_exc)
                await asyncio.sleep(0.5)
                try:
                    await chat.unban_member(target_id, only_if_banned=True)
                except TelegramError:
                    logger.error("Usuario %s quedó baneado tras kick en %s", target_id, chat.id)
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
    except RetryAfter as exc:
        wait_s = int(float(getattr(exc, "retry_after", 2) or 2))
        await msg.reply_text(f"⏳ Telegram pidió esperar {wait_s}s. Intenta nuevamente.")
        return
    except (BadRequest, TelegramError) as exc:
        await reply_html(msg, f"No pude completar la acción: <i>{html.escape(str(exc))}</i>")
        return

    if action == "ban":
        await _send_ban_notice(msg, text, target_id)
    else:
        await reply_html(msg, text)
    logger.info(
        "%s aplicado a %s en el chat %s por %s",
        action,
        target_id,
        chat.id,
        update.effective_user.id if update.effective_user else "?",
    )


def _ban_unban_keyboard(target_id: int) -> InlineKeyboardMarkup:
    """Botón para desbanear al recién baneado (por si el baneo fue un error)."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("\U0001f513 Desbanear", callback_data=f"ub:{target_id}")]]
    )


async def _send_ban_notice(msg, text: str, target_id: int) -> None:
    """Aviso de baneo: el GIF arriba, el mensaje debajo y botón de desbanear."""
    kb = _ban_unban_keyboard(target_id)
    gif_path = BAN_GIF_PATH if BAN_GIF_PATH and os.path.exists(BAN_GIF_PATH) else ""
    if gif_path:
        # Primero con HTML; si el texto rompe el formato, se reintenta en plano.
        for caption, parse in ((text, ParseMode.HTML), (text, None)):
            try:
                with open(gif_path, "rb") as gif_file:
                    await msg.reply_animation(
                        animation=gif_file,
                        caption=caption,
                        parse_mode=parse,
                        reply_markup=kb,
                    )
                return
            except BadRequest:
                continue
            except (TelegramError, OSError) as exc:
                logger.warning("No pude enviar el GIF de baneo %s: %s", gif_path, exc)
                break
    # Sin GIF disponible (o si falló el envío): aviso de texto con el mismo botón.
    try:
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest:
        await msg.reply_text(text, reply_markup=kb)


async def _handle_unban_button(query, data: str) -> None:
    """Botón «Desbanear» del aviso de baneo: revierte el baneo al momento."""
    partes = data.split(":")
    if len(partes) != 2 or not partes[1].lstrip("-").isdigit():
        await query.answer()
        return
    target_id = int(partes[1])
    msg = query.message
    chat = msg.chat if msg else None
    user = query.from_user
    if not msg or not chat or not user:
        await query.answer()
        return
    # Solo administradores del grupo (o el equipo del bot) pueden desbanear.
    if not await is_admin_member(chat, user.id):
        await query.answer(
            "\u26d4 Solo los administradores pueden desbanear.", show_alert=True
        )
        return
    try:
        await chat.unban_member(target_id, only_if_banned=True)
    except (Forbidden, BadRequest, TelegramError) as exc:
        await query.answer(f"No pude desbanear: {exc}", show_alert=True)
        return
    await query.answer("\u2705 Desbaneado")
    # Se quita el botón y se anota quién revirtió el baneo.
    nota = (
        "\n\n\u2705 <b>Desbaneado</b> por "
        f"{html.escape(user.first_name or 'un administrador')}"
    )
    try:
        if msg.caption is not None:
            nuevo = (msg.caption_html or msg.caption) + nota
            await query.edit_message_caption(
                caption=nuevo, parse_mode=ParseMode.HTML, reply_markup=None
            )
        else:
            nuevo = (msg.text_html or msg.text or "") + nota
            await query.edit_message_text(
                nuevo, parse_mode=ParseMode.HTML, reply_markup=None
            )
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass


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


@admin_only
async def cmd_free(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/free — deja hablar al usuario (incluso con modo nocturno) y le quita sanciones."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    target_id, target_name, _ = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(
            msg,
            "Uso: responde al mensaje del usuario con <code>/free</code> "
            "(o <code>/free @usuario</code>).",
        )
        return
    # 1) Dar permiso de hablar (aunque haya modo nocturno o silencio).
    try:
        await chat.restrict_member(target_id, permissions=UNMUTE_PERMISSIONS)
    except TelegramError as exc:
        logger.warning("No pude dar permiso de hablar a %s en %s: %s", target_id, chat.id, exc)
    # 2) Quitar advertencias.
    db.execute(
        "DELETE FROM warns WHERE chat_id = %s AND user_id = %s", (chat.id, target_id)
    )
    await reply_html(
        msg,
        f"✅ <b>{html.escape(target_name or '')}</b> ya puede hablar (incluso de noche) "
        "y se le quitaron las advertencias.",
    )
    await log_event(chat.id, f"🕊 /free: {target_name} puede hablar y sin advertencias.")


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
        start = max(msg.reply_to_message.message_id, msg.message_id - 200)
    elif context.args and context.args[0].isdigit():
        start = msg.message_id - max(1, min(int(context.args[0]), 200))
    else:
        await reply_html(
            msg,
            "🧹 Uso: <code>/limpiar 10</code> o responde a un mensaje con "
            "<code>/limpiar</code> para borrar desde ahí (máximo 200).",
        )
        return

    ids = list(range(start, msg.message_id + 1))
    deleted = 0
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        try:
            await chat.delete_messages(chunk)
            deleted += len(chunk)
        except Forbidden:
            await chat.send_message("⛔ No tengo permisos para borrar mensajes en este grupo.")
            return
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 1) or 1) + 0.5)
            try:
                await chat.delete_messages(chunk)
                deleted += len(chunk)
            except TelegramError:
                pass
        except (BadRequest, TelegramError) as exc:
            logger.warning("Fallo lote de %s mensajes (%s); reintentando uno a uno", len(chunk), exc)
            for mid in chunk:
                try:
                    await context.bot.delete_message(chat.id, mid)
                    deleted += 1
                except TelegramError:
                    pass
    try:
        await chat.send_message(
            f"🧹 Se eliminaron <b>{deleted}</b> mensajes.",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass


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
    """Suma una advertencia; incremento atómico en BD."""
    settings = ensure_chat(chat.id)
    limit = int(settings.get("warn_limit") or 3)
    new_count = db.increment_warn(chat.id, user_id)
    motivo = t(chat.id, "reason_line", reason=html.escape(reason)) if reason else ""
    if new_count >= limit:
        try:
            await chat.ban_member(user_id)
            try:
                await chat.unban_member(user_id, only_if_banned=True)
            except TelegramError as unban_exc:
                logger.warning("Unban tras warn en %s para %s falló: %s", chat.id, user_id, unban_exc)
        except TelegramError as exc:
            return t(chat.id, "warn_kick_error", error=html.escape(str(exc)))
        db.execute(
            "DELETE FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, user_id),
        )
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


def invalidate_admin_cache(chat_id: int) -> None:
    """Invalida la caché de admins (tras promover/degradar)."""
    _admin_cache.pop(chat_id, None)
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
        for a in admins:
            remember_user_handle(chat.id, a.user)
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
            try:
                await chat.unban_member(user.id, only_if_banned=True)
            except TelegramError as unban_exc:
                logger.warning("Unban tras kick antispam en %s para %s falló: %s", chat.id, user.id, unban_exc)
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
    except TelegramError as exc:
        logger.warning("No pude sancionar (%s) en %s: %s", action, chat.id, exc)
        text = t(chat.id, "punish_error", error=html.escape(str(exc)))
    try:
        notice = await _send_html(chat, text)
        if notice is not None:
            asyncio.create_task(_autodelete(notice, 8))
    except TelegramError as exc:
        logger.warning("No pude enviar aviso antispam en %s: %s", chat.id, exc)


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
    bump_stats(chat.id, user.id, user.first_name or user.username or str(user.id))
    remember_chat_title(chat.id, chat.title or "")
    remember_user_handle(chat.id, user)
    remember_message(msg, user)
    # Citas automáticas estilo quot.ly: 1 de cada N mensajes puede soltar una
    # cita guardada como respuesta al mensaje que acaba de llegar.
    texto_plano = (msg.text or "").strip()
    if texto_plano and not texto_plano.startswith("/"):
        asyncio.create_task(_auto_quote_segura(context.bot, chat.id, msg.message_id))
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
        now = time.monotonic()
        stamps = [t for t in _flood_state.get(key, []) if now - t < window]
        stamps.append(now)
        if len(stamps) > flood_limit:
            _flood_state.pop(key, None)
            try:
                await msg.delete()
            except TelegramError:
                pass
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
    now_mono = time.monotonic()
    for key in list(_flood_state.keys()):
        stamps = [t for t in _flood_state[key] if now_mono - t < 3600]
        if stamps:
            _flood_state[key] = stamps
        else:
            _flood_state.pop(key, None)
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
            "(máx. 16 caracteres).\n"
            "💡 Si el bot no encuentra a <code>@usuario</code>, responde a uno de "
            "sus mensajes con el comando.",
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
    invalidate_admin_cache(chat.id)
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
    invalidate_admin_cache(chat.id)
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

    # Datos extra del usuario (bio, si Telegram la deja ver).
    bio = ""
    try:
        full = await context.bot.get_chat(user.id)
        bio = (getattr(full, "bio", "") or "").strip()
    except (TelegramError, ValueError):
        pass

    nombre = html.escape(
        " ".join(x for x in (user.first_name, user.last_name) if x) or str(user.id)
    )
    username = f"@{user.username}" if getattr(user, "username", None) else ""
    # Pareja (matrimonio global), estilo tarjeta de info.
    row_m = _mar_get(user.id)
    if row_m:
        pareja_label = await _user_label(context.bot, _mar_partner(row_m, user.id))
        dias_m = _mar_days(row_m.get("married_at"))
        val_pareja = (
            f"💍 {pareja_label} · <b>{dias_m}</b> "
            f"{'día' if dias_m == 1 else 'días'}"
        )
    else:
        val_pareja = "NINGUNA 💔"
    filas: List[Tuple[str, str]] = [
        ("ID", f"<code>{user.id}</code> 📋"),
        ("NOMBRE", f"<b>{nombre}</b>"),
        (
            "USERNAME",
            f"<code>{html.escape(username)}</code> 📋" if username else "—",
        ),
        ("LINK", f'<a href="tg://user?id={user.id}">AQUÍ</a>'),
        ("PAREJA", val_pareja),
    ]
    # Dónde se casaron (grupo de la boda), justo debajo de la pareja.
    if row_m:
        lugar_boda = _mar_wedding_place(row_m)
        if lugar_boda:
            filas.append(("CASADOS EN", f"💒 {html.escape(lugar_boda)}"))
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
        filas.append(("ESTADO", estado))
        row = db.fetchone(
            "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, user.id),
        )
        if row and int(row["count"]) > 0:
            settings = ensure_chat(chat.id)
            limit = int(settings.get("warn_limit") or 3)
            filas.append(("ADVERTENCIAS", f"⚠️ <b>{int(row['count'])}/{limit}</b>"))
    if bio:
        filas.append(("BIO", html.escape(bio)))
    comunes = await _grupos_en_comun(context.bot, user.id)
    filas.append(
        ("GRUPOS", f"<b>{comunes if comunes is not None else '—'}</b> en común")
    )

    # Tarjeta tipo tabla: etiquetas » CAMPO a la izquierda, valores a la derecha.
    def _fila(label: str, valor: str) -> str:
        return f"│ » <b>{label}</b>{' ' * max(1, 13 - len(label))}{valor}"

    texto = "\n".join(
        [
            "✨🌿🕊️ ⋆ 🕊️🌿✨",
            "🍎 <b>INFORMACIÓN DEL USUARIO</b> 🍎",
            "┌──────────────────────────────",
            *(_fila(label, valor) for label, valor in filas),
            "└──────────────────────────────",
            "✨🌿🕊️ ⋆ 🕊️🌿✨",
        ]
    )
    botones = [[InlineKeyboardButton("🔗 Ver perfil", url=f"tg://user?id={user.id}")]]
    if username:
        botones.append(
            [
                InlineKeyboardButton(
                    "📛 Abrir username", url=f"https://t.me/{user.username}"
                )
            ]
        )
    kb = InlineKeyboardMarkup(botones)

    # Foto de perfil del usuario (si la tiene pública).
    try:
        fotos = await context.bot.get_user_profile_photos(user.id, limit=1)
        if fotos and fotos.photos:
            await msg.reply_photo(
                photo=fotos.photos[0][-1].file_id,
                caption=texto,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return
    except TelegramError:
        pass
    try:
        await msg.reply_text(texto, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest:
        await msg.reply_text(texto, reply_markup=kb)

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

        # Si tenía una solicitud de unión pendiente, ya está dentro (aunque la
        # hayan aprobado a mano): se cierra para que no se cuente de más.
        db.execute(
            "UPDATE join_requests SET status = 'approved' "
            "WHERE chat_id = %s AND user_id = %s AND status = 'pending'",
            (chat.id, member.id),
        )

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
    except TelegramError as exc:
        logger.warning("No pude restringir a %s en %s para verificación: %s", member.id, chat.id, exc)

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

    try:
        sent = await msg.reply_text(
            texto,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(botones),
        )
    except TelegramError as exc:
        logger.warning("No pude enviar captcha en %s para %s: %s", chat.id, member.id, exc)
        return False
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
    try:
        await unrestrict_user(context.bot, cb_chat.id, user.id)
    except TelegramError as exc:
        logger.warning("No pude quitar restricción a %s en %s: %s", user.id, cb_chat.id, exc)
        await query.answer(
            "No pude devolverte los permisos ahora mismo. Avisa a un admin.",
            show_alert=True,
        )
        return
    db.execute(
        "DELETE FROM verifications WHERE chat_id = %s AND user_id = %s",
        (cb_chat.id, user.id),
    )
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
        kicked = False
        try:
            await bot_state.bot.ban_chat_member(chat_id, user_id)
            kicked = True
            try:
                await bot_state.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
            except TelegramError:
                pass
        except TelegramError as exc:
            logger.warning("No pude expulsar a %s en %s al expirar verificación: %s", user_id, chat_id, exc)
        if row.get("message_id"):
            try:
                await bot_state.bot.delete_message(chat_id, int(row["message_id"]))
            except TelegramError:
                pass
        if kicked:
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

# Zona horaria por país / ciudad del administrador (para no lidiar con UTC).
_A = str.maketrans("áéíóúüñ", "aeiouun")


def _norm_zona(s: str) -> str:
    return (s or "").strip().lower().translate(_A)


_ZONA_PAISES = {
    "colombia": "America/Bogota", "mexico": "America/Mexico_City",
    "peru": "America/Lima", "chile": "America/Santiago",
    "argentina": "America/Argentina/Buenos_Aires", "espana": "Europe/Madrid",
    "madrid": "Europe/Madrid", "venezuela": "America/Caracas",
    "ecuador": "America/Guayaquil", "bolivia": "America/La_Paz",
    "paraguay": "America/Asuncion", "uruguay": "America/Montevideo",
    "costa rica": "America/Costa_Rica", "panama": "America/Panama",
    "guatemala": "America/Guatemala", "honduras": "America/Tegucigalpa",
    "el salvador": "America/El_Salvador", "nicaragua": "America/Managua",
    "republica dominicana": "America/Santo_Domingo", "cuba": "America/Havana",
    "puerto rico": "America/Puerto_Rico", "brasil": "America/Sao_Paulo",
    "brazil": "America/Sao_Paulo", "eeuu": "America/New_York",
    "usa": "America/New_York", "estados unidos": "America/New_York",
}


def _resolver_zona(txt: str) -> Optional[str]:
    """País/ciudad → zona IANA, o acepta un nombre IANA directo (America/Bogota)."""
    q = _norm_zona(txt)
    if not q:
        return None
    if q in _ZONA_PAISES:
        return _ZONA_PAISES[q]
    if "/" in (txt or ""):
        return txt.strip()
    return None


def _local_minutes(tz_name: str, offset: int) -> int:
    """Minuto del día (0..1439) en la zona del grupo; si no hay, usa desfase UTC."""
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo(tz_name))
            return now.hour * 60 + now.minute
        except Exception:  # noqa: BLE001
            pass
    now = datetime.now(timezone.utc) + timedelta(hours=offset or 0)
    return now.hour * 60 + now.minute


def _is_night(start: str, end: str, tz_name: str = "", offset: int = 0) -> bool:
    cur = _local_minutes(tz_name, offset)
    try:
        s_h, s_m = (int(x) for x in start.split(":"))
        e_h, e_m = (int(x) for x in end.split(":"))
    except (ValueError, AttributeError):
        return False
    s, e = s_h * 60 + s_m, e_h * 60 + e_m
    if s == e:
        return False
    return (cur >= s or cur < e) if s > e else (s <= cur < e)


# Tipos que se pueden bloquear en el modo «selectivo» → permiso de Telegram.
_NIGHT_TYPES: Dict[str, Tuple[str, str]] = {
    "texto": ("💬 Texto", "can_send_messages"),
    "fotos": ("📷 Fotos", "can_send_photos"),
    "videos": ("🎬 Videos", "can_send_videos"),
    "audios": ("🎵 Audios", "can_send_audios"),
    "voz": ("🎤 Notas de voz", "can_send_voice_notes"),
    "video_notas": ("📹 Videonotas", "can_send_video_notes"),
    "documentos": ("📄 Documentos", "can_send_documents"),
    "stickers": ("🖼 Stickers y GIFs", "can_send_other_messages"),
    "encuestas": ("📊 Encuestas", "can_send_polls"),
}


def _build_night_permissions(mode: str, block) -> ChatPermissions:
    """Permisos del modo nocturno: full = cerrar todo; selectivo = solo lo elegido."""
    if (mode or "full").lower() != "selectivo":
        return MUTE_PERMISSIONS
    flags = {
        "can_send_messages": True, "can_send_audios": True, "can_send_documents": True,
        "can_send_photos": True, "can_send_videos": True, "can_send_video_notes": True,
        "can_send_voice_notes": True, "can_send_polls": True, "can_send_other_messages": True,
        "can_add_web_page_previews": True, "can_change_info": True, "can_invite_users": True,
        "can_pin_messages": True, "can_manage_topics": True,
    }
    for t in (block or []):
        flag = _NIGHT_TYPES.get(t, ("", ""))[1]
        if flag:
            flags[flag] = False
    return ChatPermissions(**flags)


async def _set_group_muted(chat_id: int, muted: bool, saved: Optional[str] = None) -> bool:
    if bot_state.bot is None:
        return False
    try:
        if muted:
            chat = await bot_state.bot.get_chat(chat_id)
            perms = getattr(chat, "permissions", None)
            if perms is not None:
                try:
                    set_chat_setting(chat_id, saved_permissions=json.dumps(perms.to_dict()))
                except Exception:
                    pass
            cfg = ensure_chat(chat_id)
            mode = str(cfg.get("nightmode_mode") or "full")
            block = [t.strip() for t in (cfg.get("nightmode_block") or "").split(",") if t.strip()]
            await bot_state.bot.set_chat_permissions(
                chat_id, _build_night_permissions(mode, block)
            )
        else:
            perms = None
            if saved:
                try:
                    perms = ChatPermissions(**json.loads(saved))
                except Exception:
                    perms = None
            await bot_state.bot.set_chat_permissions(chat_id, perms or UNMUTE_PERMISSIONS)
        return True
    except TelegramError as exc:
        logger.warning("Modo nocturno (%s) en %s: %s", muted, chat_id, exc)
        return False


# --- Asistente guiado del modo nocturno (botones) ---------------------------
#
# Flujo pensado para grupos nuevos:
#   1) /modo_nocturno on          → pide el país (zona horaria) con botones.
#   2) /modo_nocturno zona X      → confirma la zona y muestra la hora actual.
#   3) modo parcial               → explica /modo_nocturno bloquear y muestra
#                                   los botones con todo lo que se puede bloquear.
#   4) /modo_nocturno 23:00 07:00 [full|parcial] → activa todo de una vez.
# Lo que se elige en «bloquear» queda guardado para el grupo.

# Selección temporal de «bloquear» mientras el admin toca los botones.
_NM_PENDING: Dict[int, List[str]] = {}

# Países ofrecidos como atajo en la configuración inicial.
_NM_PAISES_BOTONES: Tuple[str, ...] = (
    "colombia", "mexico", "argentina", "espana", "peru", "chile",
)
_NM_PAISES_LABELS = {
    "colombia": "Colombia", "mexico": "México", "argentina": "Argentina",
    "espana": "España", "peru": "Perú", "chile": "Chile",
}


def _nm_ahora(tz_name: str = "") -> datetime:
    """Fecha/hora actual en la zona del grupo (UTC si no hay zona)."""
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo(tz_name))
        except Exception:  # noqa: BLE001
            pass
    return datetime.now(timezone.utc)


def _nm_selection(chat_id: int) -> List[str]:
    """Tipos marcados para bloquear: la selección en curso o la guardada."""
    sel = _NM_PENDING.get(chat_id)
    if sel is None:
        cfg = ensure_chat(chat_id)
        sel = [
            t.strip()
            for t in (cfg.get("nightmode_block") or "").split(",")
            if t.strip()
        ]
        _NM_PENDING[chat_id] = sel
    return sel


def _nm_block_labels(block) -> str:
    return ", ".join(_NIGHT_TYPES[t][0] for t in (block or []) if t in _NIGHT_TYPES) or "nada"


def _nm_block_ready(cfg: Dict[str, Any]) -> bool:
    """¿Ya se definió qué bloquear (aunque sea «nada»)?"""
    return bool(int(cfg.get("nightmode_block_set") or 0)) or bool(
        (cfg.get("nightmode_block") or "").strip()
    )


def _nm_block_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Botones con todos los tipos que se pueden bloquear (con ✅/⬜)."""
    sel = _nm_selection(chat_id)
    rows: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for key, (label, _flag) in _NIGHT_TYPES.items():
        mark = "✅" if key in sel else "⬜"
        row.append(
            InlineKeyboardButton(f"{mark} {label}", callback_data=f"nm:bl:{key}")
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton("✅ Bloquear todo", callback_data="nm:bl:all"),
            InlineKeyboardButton("⬜ No bloquear nada", callback_data="nm:bl:none"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("💾 Guardar", callback_data="nm:bl:save"),
            InlineKeyboardButton("✖ Cancelar", callback_data="nm:bl:cancel"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _nm_country_keyboard() -> InlineKeyboardMarkup:
    """Atajos de países más comunes (para el paso de zona horaria)."""
    rows: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for key in _NM_PAISES_BOTONES:
        row.append(
            InlineKeyboardButton(
                f"🌍 {_NM_PAISES_LABELS.get(key, key.capitalize())}",
                callback_data=f"nm:pais:{key}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def _nm_mode_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔒 Modo full (cerrar el grupo)", callback_data="nm:mode:full")],
            [InlineKeyboardButton("🎛 Modo parcial (elegir qué se prohíbe)", callback_data="nm:mode:parcial")],
        ]
    )


def _nm_reconfig_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Reconfigurar", callback_data="nm:reconf:1"),
                InlineKeyboardButton("➡️ Seguir así", callback_data="nm:reconf:0"),
            ]
        ]
    )


def _nm_ask_timezone_text() -> str:
    return (
        "🌙 <b>Activa el modo nocturno</b>\n"
        "Primero debes definir el <b>país</b> para saber la zona horaria y "
        "qué hora es en tu grupo.\n\n"
        "Escribe: <code>/modo_nocturno zona [país]</code>\n"
        "Ejemplo: <code>/modo_nocturno zona Colombia</code>\n\n"
        "O toca tu país aquí abajo 👇"
    )


def _nm_ask_block_text(extra: str = "") -> str:
    if extra:
        return extra
    return (
        "🛡 <b>Modo parcial: primero define qué se prohíbe</b>\n"
        "En el modo parcial hay que elegir qué <b>no</b> se podrá enviar de noche.\n\n"
        "El comando es <code>/modo_nocturno bloquear</code> — con los botones de "
        "abajo eliges todo lo que se quiere bloquear y pulsas <b>💾 Guardar</b> "
        "(también sirve escribirlo: <code>/modo_nocturno bloquear videos audios</code>).\n"
        "Lo que elijas queda guardado para este grupo."
    )


def _nm_zona_confirm_text(tz: str, pais: str = "") -> str:
    etiqueta = html.escape(tz) + (f" · {html.escape(pais)}" if pais else "")
    return (
        f"🌍 Zona horaria configurada: <b>{etiqueta}</b>\n"
        f"🕐 Hora actual en tu grupo: <b>{_nm_ahora(tz).strftime('%H:%M')}</b>\n"
        "¿Es correcta? Si no coincide con la de tu país, cambia la zona con "
        "<code>/modo_nocturno zona [país]</code>.\n\n"
        "Siguiente paso: elige el modo 👇 (o escribe el comando completo "
        "<code>/modo_nocturno 23:00 07:00 full</code> / "
        "<code>/modo_nocturno 23:00 07:00 parcial</code>)"
    )


def _nm_status_text(settings: Dict[str, Any]) -> str:
    inicio = (settings.get("nightmode_start") or "").strip()
    fin = (settings.get("nightmode_end") or "").strip()
    zona = (settings.get("nightmode_tz") or "").strip()
    modo = (settings.get("nightmode_mode") or "full").strip()
    bloque = [
        t.strip()
        for t in (settings.get("nightmode_block") or "").split(",")
        if t.strip()
    ]
    est = f"<b>{inicio}</b> → <b>{fin}</b>" if inicio and fin else "<i>sin horario</i>"
    z = f" · 🌍 <code>{html.escape(zona)}</code>" if zona else ""
    if modo == "selectivo":
        m = "🎛 <b>Parcial</b> — bloquea: " + _nm_block_labels(bloque)
    else:
        m = "🔒 <b>Full</b> — nadie escribe salvo admins"
    if inicio and fin and int(settings.get("nightmode_enabled") or 0):
        estado = "✅ activado"
    else:
        estado = "⏸ desactivado"
    return (
        f"🌙 Modo nocturno ({estado}): {est}{z}\n• {m}\n\n"
        "<code>/modo_nocturno on</code> <i>activar (te guía la 1.ª vez)</i>\n"
        "<code>/modo_nocturno 23:00 07:00 full|parcial</code> <i>horario y modo de una vez</i>\n"
        "<code>/modo_nocturno zona Colombia</code> <i>tu país/zona horaria</i>\n"
        "<code>/modo_nocturno modo full|parcial</code> <i>tipo de modo noche</i>\n"
        "<code>/modo_nocturno bloquear</code> <i>elegir qué se prohíbe (parcial)</i>\n"
        "<code>/modo_nocturno off</code> <i>desactivar sin borrar la config</i>"
    )


def _nm_activated_text(settings: Dict[str, Any]) -> str:
    inicio = (settings.get("nightmode_start") or "").strip()
    fin = (settings.get("nightmode_end") or "").strip()
    zona = (settings.get("nightmode_tz") or "").strip()
    modo = (settings.get("nightmode_mode") or "full").strip()
    bloque = [
        t.strip()
        for t in (settings.get("nightmode_block") or "").split(",")
        if t.strip()
    ]
    ztxt = f" (hora de <code>{html.escape(zona)}</code>)" if zona else ""
    if modo == "selectivo":
        linea = f"De noche no se podrá enviar: <b>{_nm_block_labels(bloque)}</b>."
    else:
        linea = "De noche solo los administradores podrán escribir."
    return (
        f"🌙 Modo nocturno <b>{'PARCIAL' if modo == 'selectivo' else 'FULL'}</b> "
        f"activado: <b>{inicio}</b> → <b>{fin}</b>{ztxt}\n"
        f"{linea}\n"
        f"🕐 Hora actual: <b>{_nm_ahora(zona).strftime('%H:%M')}</b>."
    )


def _nm_reconfig_question() -> str:
    return "¿Quieres volver a configurar qué se prohíbe?"


def _nm_on_message(cfg: Dict[str, Any]) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Mensaje de «activado»; en modo parcial añade el botón de reconfigurar."""
    texto = _nm_activated_text(cfg)
    if (cfg.get("nightmode_mode") or "full") == "selectivo":
        return texto + "\n\n" + _nm_reconfig_question(), _nm_reconfig_keyboard()
    return texto, None


def _nm_after_mode_text(
    cfg: Dict[str, Any]
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Tras elegir modo parcial (con bloqueo ya definido): resumen + reconfigurar."""
    inicio = (cfg.get("nightmode_start") or "").strip()
    fin = (cfg.get("nightmode_end") or "").strip()
    bloque = [
        t.strip()
        for t in (cfg.get("nightmode_block") or "").split(",")
        if t.strip()
    ]
    if inicio and fin and int(cfg.get("nightmode_enabled") or 0):
        base = _nm_activated_text(cfg)
    else:
        base = (
            f"🎛 Modo parcial listo: bloquea <b>{_nm_block_labels(bloque)}</b>.\n"
            "Ahora define el horario para activarlo:\n"
            "<code>/modo_nocturno 23:00 07:00 parcial</code>"
        )
    return base + "\n\n" + _nm_reconfig_question(), _nm_reconfig_keyboard()


def _nm_after_block_saved(
    chat_id: int, sel: List[str]
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Tras guardar el bloqueo: activa si ya hay horario, o pide el horario."""
    cfg = ensure_chat(chat_id)
    inicio = (cfg.get("nightmode_start") or "").strip()
    fin = (cfg.get("nightmode_end") or "").strip()
    modo = (cfg.get("nightmode_mode") or "full").strip()
    if inicio and fin and modo == "selectivo":
        set_chat_setting(chat_id, nightmode_enabled=1, nightmode_active=0)
        cfg = ensure_chat(chat_id)
        return _nm_activated_text(cfg), None
    return (
        f"✅ Guardado: de noche no se podrá enviar: <b>{_nm_block_labels(sel)}</b>.\n\n"
        "Ahora define el horario para activarlo:\n"
        "<code>/modo_nocturno 23:00 07:00 parcial</code>",
        None,
    )


async def _nm_reply(msg, text: str, kb: Optional[InlineKeyboardMarkup] = None) -> None:
    """Como reply_html pero acepta botones."""
    try:
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest:
        await msg.reply_text(text, reply_markup=kb)


async def _nm_edit(
    query, text: str, kb: Optional[InlineKeyboardMarkup] = None
) -> None:
    """Edita el mensaje de un botón (HTML; plano si el HTML falla)."""
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        try:
            await query.edit_message_text(text, reply_markup=kb)
        except TelegramError:
            pass
    except TelegramError:
        pass


async def _handle_nightmode_callback(query, data: str, context) -> None:
    """Botones del modo nocturno: país, qué bloquear, modo y reconfigurar."""
    msg = query.message
    chat = msg.chat if msg else None
    user = query.from_user
    if not msg or not chat or not user:
        await query.answer()
        return
    if chat.type == ChatType.PRIVATE:
        await query.answer(
            "⛔ El modo nocturno se configura dentro del grupo.", show_alert=True
        )
        return
    if not await is_admin_member(chat, user.id):
        await query.answer(
            "⛔ Solo los administradores pueden configurar el modo nocturno.",
            show_alert=True,
        )
        return

    partes = data.split(":", 2)
    accion = partes[1] if len(partes) > 1 else ""
    extra = partes[2] if len(partes) > 2 else ""

    # 1) País → zona horaria (paso inicial del asistente).
    if accion == "pais":
        clave = _norm_zona(extra)
        tz = _ZONA_PAISES.get(clave) or _resolver_zona(extra)
        if not tz:
            await query.answer(
                "🌍 No conozco ese país; escribe /modo_nocturno zona [país].",
                show_alert=True,
            )
            return
        set_chat_setting(chat.id, nightmode_tz=tz)
        await query.answer(f"🌍 Zona: {tz}")
        await _nm_edit(
            query,
            _nm_zona_confirm_text(tz, _NM_PAISES_LABELS.get(clave, "")),
            _nm_mode_keyboard(),
        )
        await log_event(chat.id, f"🌙 Zona horaria: {tz}.")
        return

    # 2) Selección de qué bloquear (modo parcial).
    if accion == "bl":
        if extra == "open":
            await query.answer()
            await _nm_edit(query, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
            return
        if extra == "cancel":
            _NM_PENDING.pop(chat.id, None)
            await query.answer("Cancelado")
            await _nm_edit(
                query,
                "✖ Configuración de bloqueo cancelada: no se cambió nada.\n"
                "Puedes repetirla con <code>/modo_nocturno bloquear</code>.",
            )
            return
        if extra == "save":
            sel = _NM_PENDING.pop(chat.id, None)
            if sel is None:
                sel = [
                    t.strip()
                    for t in (ensure_chat(chat.id).get("nightmode_block") or "").split(",")
                    if t.strip()
                ]
            set_chat_setting(chat.id, nightmode_block=",".join(sel), nightmode_block_set=1)
            await query.answer("✅ Guardado")
            texto, kb = _nm_after_block_saved(chat.id, sel)
            await _nm_edit(query, texto, kb)
            await log_event(
                chat.id, f"🌙 Bloqueo de noche: {_nm_block_labels(sel)}."
            )
            return
        if extra == "all":
            _nm_selection(chat.id)[:] = list(_NIGHT_TYPES.keys())
        elif extra == "none":
            _nm_selection(chat.id).clear()
        elif extra in _NIGHT_TYPES:
            sel = _nm_selection(chat.id)
            if extra in sel:
                sel.remove(extra)
            else:
                sel.append(extra)
        else:
            await query.answer()
            return
        await query.answer()
        try:
            await query.edit_message_reply_markup(
                reply_markup=_nm_block_keyboard(chat.id)
            )
        except TelegramError:
            pass
        return

    # 3) Modo full / parcial.
    if accion == "mode":
        if extra in ("parcial", "selectivo", "selectiva"):
            nuevo = "selectivo"
        elif extra in ("full", "completo"):
            nuevo = "full"
        else:
            await query.answer()
            return
        set_chat_setting(chat.id, nightmode_mode=nuevo)
        cfg = ensure_chat(chat.id)
        await query.answer(f"🎛 Modo: {'parcial' if nuevo == 'selectivo' else 'full'}")
        if nuevo == "selectivo":
            if not _nm_block_ready(cfg):
                await _nm_edit(query, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
                return
            texto, kb = _nm_after_mode_text(cfg)
            await _nm_edit(query, texto, kb)
            return
        inicio = (cfg.get("nightmode_start") or "").strip()
        fin = (cfg.get("nightmode_end") or "").strip()
        if inicio and fin:
            set_chat_setting(chat.id, nightmode_enabled=1, nightmode_active=0)
            cfg = ensure_chat(chat.id)
            await _nm_edit(query, _nm_activated_text(cfg))
        else:
            await _nm_edit(
                query,
                "🔒 Modo full listo. Ahora define el horario:\n"
                "<code>/modo_nocturno 23:00 07:00 full</code>",
            )
        return

    # 4) «¿Reconfigurar qué se prohíbe?» tras activar el modo parcial.
    if accion == "reconf":
        if extra == "1":
            await query.answer()
            await _nm_edit(
                query,
                _nm_ask_block_text(
                    "🔄 <b>Reconfigura qué se prohíbe de noche</b>\n"
                    "Elige con los botones y pulsa <b>💾 Guardar</b>."
                ),
                _nm_block_keyboard(chat.id),
            )
            return
        await query.answer("👌")
        bloque = [
            t.strip()
            for t in (ensure_chat(chat.id).get("nightmode_block") or "").split(",")
            if t.strip()
        ]
        await _nm_edit(
            query,
            f"👌 Perfecto: el modo parcial quedó con: <b>{_nm_block_labels(bloque)}</b>.\n"
            "Puedes cambiarlo cuando quieras con <code>/modo_nocturno bloquear</code>.",
        )
        return

    await query.answer()


@admin_only
async def cmd_nightmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/modo_nocturno — asistente: zona, modo (full/parcial), bloqueo, horario y on/off."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    args = context.args or []
    cfg = ensure_chat(chat.id)

    if not args or _norm_zona(args[0]) in ("estado", "status", "info"):
        await reply_html(msg, _nm_status_text(cfg))
        return

    sub = _norm_zona(args[0])

    # on / off — activar o desactivar sin borrar la configuración.
    if sub in ("off", "desactivar", "quitar", "apagar"):
        set_chat_setting(chat.id, nightmode_enabled=0, nightmode_active=0)
        await _set_group_muted(chat.id, False, cfg.get("saved_permissions") or "")
        await reply_html(
            msg,
            "🌙 Modo nocturno <b>desactivado</b>. El grupo queda abierto.\n"
            "Tu configuración (zona, horario y bloqueos) se mantiene; "
            "reactívalo con <code>/modo_nocturno on</code>.",
        )
        await log_event(chat.id, "🌙 Modo nocturno desactivado.")
        return

    if sub in ("on", "activar", "encender", "prender"):
        if not (cfg.get("nightmode_tz") or "").strip():
            await _nm_reply(msg, _nm_ask_timezone_text(), _nm_country_keyboard())
            return
        modo = (cfg.get("nightmode_mode") or "full").strip()
        inicio = (cfg.get("nightmode_start") or "").strip()
        fin = (cfg.get("nightmode_end") or "").strip()
        if modo == "selectivo" and not _nm_block_ready(cfg):
            await _nm_reply(msg, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
            return
        if not (inicio and fin):
            await reply_html(
                msg,
                "✅ Zona y modo listos. Solo falta el horario:\n"
                "<code>/modo_nocturno 23:00 07:00 full</code> <i>o</i> "
                "<code>/modo_nocturno 23:00 07:00 parcial</code>",
            )
            return
        set_chat_setting(chat.id, nightmode_enabled=1, nightmode_active=0)
        cfg = ensure_chat(chat.id)
        texto, kb = _nm_on_message(cfg)
        await _nm_reply(msg, texto, kb)
        await log_event(chat.id, "🌙 Modo nocturno activado.")
        return

    # Zona horaria: confirma con la hora actual para poder verificarla.
    if sub in ("zona", "tz", "timezone"):
        tz = _resolver_zona(" ".join(args[1:]))
        if not tz:
            await reply_html(
                msg,
                "🌍 No reconozco esa zona. Escribe tu <b>país/ciudad</b> o una zona IANA.\n"
                "Ejemplos: <code>Colombia</code>, <code>España</code>, <code>México</code>, "
                "<code>Argentina</code>, <code>America/Bogota</code>.",
            )
            return
        set_chat_setting(chat.id, nightmode_tz=tz)
        await _nm_reply(msg, _nm_zona_confirm_text(tz), _nm_mode_keyboard())
        await log_event(chat.id, f"🌙 Zona horaria: {tz}.")
        return

    # Modo full / parcial (selectivo).
    if sub in ("modo", "mode", "tipo"):
        tipo = _norm_zona(args[1]) if len(args) > 1 else ""
        if tipo not in ("full", "completo", "selectivo", "selectiva", "parcial"):
            await reply_html(
                msg,
                "🎛 Elige el modo: <code>full</code> (cerrar el grupo salvo admins) "
                "o <code>parcial</code> (elegir qué no se puede enviar).",
            )
            return
        nuevo = "selectivo" if tipo in ("selectivo", "selectiva", "parcial") else "full"
        set_chat_setting(chat.id, nightmode_mode=nuevo)
        cfg = ensure_chat(chat.id)
        if nuevo == "selectivo":
            if not _nm_block_ready(cfg):
                await _nm_reply(msg, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
                return
            texto, kb = _nm_after_mode_text(cfg)
            await _nm_reply(msg, texto, kb)
            return
        inicio = (cfg.get("nightmode_start") or "").strip()
        fin = (cfg.get("nightmode_end") or "").strip()
        if inicio and fin:
            set_chat_setting(chat.id, nightmode_enabled=1, nightmode_active=0)
            cfg = ensure_chat(chat.id)
            await reply_html(msg, _nm_activated_text(cfg))
        else:
            await reply_html(
                msg,
                "🔒 Modo full listo. Ahora define el horario:\n"
                "<code>/modo_nocturno 23:00 07:00 full</code>",
            )
        return

    # Qué bloquear de noche (modo parcial): con botones o con texto.
    if sub in ("bloquear", "block", "bloqueo"):
        rest = [_norm_zona(a) for a in args[1:]]
        if not rest:
            await _nm_reply(msg, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
            return
        if rest[0] in ("nada", "ninguno", "off"):
            _NM_PENDING.pop(chat.id, None)
            set_chat_setting(chat.id, nightmode_block="", nightmode_block_set=1)
            await reply_html(
                msg,
                "🎛 Parcial: no se bloquea ningún tipo (todo permitido de noche).",
            )
            return
        validos = [t for t in rest if t in _NIGHT_TYPES]
        if not validos:
            lista = ", ".join(f"<code>{t}</code>" for t in _NIGHT_TYPES)
            await reply_html(msg, f"Tipos válidos para bloquear: {lista}")
            return
        _NM_PENDING.pop(chat.id, None)
        set_chat_setting(
            chat.id, nightmode_block=",".join(validos), nightmode_block_set=1
        )
        texto, kb = _nm_after_block_saved(chat.id, validos)
        await _nm_reply(msg, texto, kb)
        await log_event(chat.id, f"🌙 Bloqueo de noche: {_nm_block_labels(validos)}.")
        return

    # Horario: "23:00 07:00" o "23:00-07:00", con modo opcional: full | parcial.
    tokens = list(args)
    if len(tokens) == 1 and "-" in tokens[0]:
        tokens = tokens[0].split("-", 1)
    modo_final = ""
    if len(tokens) > 2:
        modo_final = _norm_zona(tokens[2])
        tokens = tokens[:2]
        if modo_final not in ("full", "completo", "selectivo", "selectiva", "parcial"):
            await reply_html(
                msg,
                "⏰ Uso: <code>/modo_nocturno 23:00 07:00 [full|parcial]</code>.",
            )
            return
    if len(tokens) < 2 or not TIME_RE.match(tokens[0]) or not TIME_RE.match(tokens[1]):
        await reply_html(
            msg,
            "⏰ Uso: <code>/modo_nocturno 23:00 07:00</code> — añade <code>full</code> o "
            "<code>parcial</code> para el modo. Ejemplo: "
            "<code>/modo_nocturno 23:00 07:00 parcial</code>.",
        )
        return
    if modo_final:
        nuevo = "selectivo" if modo_final in ("selectivo", "selectiva", "parcial") else "full"
        set_chat_setting(chat.id, nightmode_mode=nuevo)
        cfg = ensure_chat(chat.id)

    modo = (cfg.get("nightmode_mode") or "full").strip()
    zona = (cfg.get("nightmode_tz") or "").strip()
    if not zona:
        set_chat_setting(
            chat.id,
            nightmode_start=tokens[0],
            nightmode_end=tokens[1],
            nightmode_enabled=0,
            nightmode_active=0,
        )
        await _nm_reply(
            msg,
            "🌙 Horario guardado, pero primero necesito tu <b>país</b> para saber "
            "la zona horaria y qué hora es en tu grupo.\n"
            "Escribe: <code>/modo_nocturno zona [país]</code> — "
            "Ejemplo: <code>/modo_nocturno zona Colombia</code>",
            _nm_country_keyboard(),
        )
        return
    if modo == "selectivo" and not _nm_block_ready(cfg):
        set_chat_setting(
            chat.id,
            nightmode_start=tokens[0],
            nightmode_end=tokens[1],
            nightmode_enabled=0,
            nightmode_active=0,
        )
        await _nm_reply(msg, _nm_ask_block_text(), _nm_block_keyboard(chat.id))
        return
    set_chat_setting(
        chat.id,
        nightmode_start=tokens[0],
        nightmode_end=tokens[1],
        nightmode_enabled=1,
        nightmode_active=0,
    )
    cfg = ensure_chat(chat.id)
    texto, kb = _nm_on_message(cfg)
    await _nm_reply(msg, texto, kb)
    await log_event(chat.id, f"🌙 Modo nocturno configurado: {tokens[0]} → {tokens[1]}.")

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
        "nightmode_tz, nightmode_active, saved_permissions FROM chat_settings "
        "WHERE nightmode_start != '' AND nightmode_end != '' AND nightmode_enabled = 1"
    )
    for row in rows:
        chat_id = int(row["chat_id"])
        night = _is_night(
            row.get("nightmode_start") or "",
            row.get("nightmode_end") or "",
            row.get("nightmode_tz") or "",
            int(row.get("nightmode_utc_offset") or 0),
        )
        active = int(row.get("nightmode_active") or 0)
        if night and not active:
            if await _set_group_muted(chat_id, True):
                set_chat_setting(chat_id, nightmode_active=1)
                await log_event(chat_id, "🌙 Modo nocturno: grupo silenciado hasta la mañana.")
        elif not night and active:
            if await _set_group_muted(chat_id, False, row.get("saved_permissions") or ""):
                set_chat_setting(chat_id, nightmode_active=0)
                await log_event(chat_id, "☀️ Buenos días: el grupo vuelve a estar abierto.")

# ==============================================================================
# ==============================================================================
# 18. FEDERACIONES (flujo simple)
# ==============================================================================
#
# Idea para el usuario:
#   1) En el grupo principal:  /federacion crear Mi Comunidad
#   2) /federacion invitar     → te da un código (24 h, un solo uso)
#   3) En el otro grupo:       /federacion unir CODIGO
#   4) Para moderar:           /fedban @user motivo   ·  /fedunban @user
#   5) Ver estado:             /federacion
#
# Si eres el dueño de la federación, en otro grupo tuyo también puedes:
#   /federacion agregar
# (une ese grupo sin código).
#
# Ya no hace falta aprobación en dos pasos: el código ES la autorización.
# ==============================================================================

FED_CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def chat_federation(chat_id: int) -> Optional[str]:
    row = db.fetchone("SELECT fed_id FROM fed_chats WHERE chat_id = %s", (chat_id,))
    return row["fed_id"] if row else None


_fed_of_chat_cache: Dict[int, Optional[str]] = {}
_fed_ban_cache: Dict[Tuple[str, int], bool] = {}


def fed_id_of(chat_id: int) -> Optional[str]:
    """Federación del grupo con caché."""
    if chat_id not in _fed_of_chat_cache:
        _fed_of_chat_cache[chat_id] = chat_federation(chat_id)
    return _fed_of_chat_cache[chat_id]


def invalidate_fed(chat_id: int) -> None:
    _fed_of_chat_cache.pop(chat_id, None)


def is_fed_banned(fed_id: str, user_id: int) -> bool:
    key = (fed_id, user_id)
    if key in _fed_ban_cache:
        return _fed_ban_cache[key]
    row = db.fetchone(
        "SELECT 1 FROM fed_bans WHERE fed_id = %s AND user_id = %s",
        (fed_id, user_id),
    )
    banned = bool(row)
    _fed_ban_cache[key] = banned
    return banned


def invalidate_fed_ban(fed_id: str, user_id: int) -> None:
    _fed_ban_cache.pop((fed_id, user_id), None)


def _fed_owner(fed_id: str) -> Optional[int]:
    row = db.fetchone("SELECT owner_id FROM federations WHERE fed_id = %s", (fed_id,))
    return int(row["owner_id"]) if row else None


def _fed_name(fed_id: str) -> str:
    row = db.fetchone("SELECT name FROM federations WHERE fed_id = %s", (fed_id,))
    return ((row.get("name") if row else "") or fed_id)


def _new_fed_id() -> str:
    for _ in range(20):
        fed_id = "F" + "".join(random.choice(FED_CHARSET) for _ in range(8))
        if not db.fetchone("SELECT 1 FROM federations WHERE fed_id = %s", (fed_id,)):
            return fed_id
    return "F" + "".join(random.choice(FED_CHARSET) for _ in range(12))


def _new_fed_code(n: int = 6) -> str:
    for _ in range(30):
        code = "".join(random.choice(FED_CHARSET) for _ in range(n))
        if not db.fetchone("SELECT 1 FROM fed_invites WHERE code = %s", (code,)):
            return code
    return "".join(random.choice(FED_CHARSET) for _ in range(n + 2))


def _fed_group_count(fed_id: str) -> int:
    row = db.fetchone("SELECT COUNT(*) AS n FROM fed_chats WHERE fed_id = %s", (fed_id,))
    return int(row["n"]) if row else 0


def _fed_ban_count(fed_id: str) -> int:
    row = db.fetchone("SELECT COUNT(*) AS n FROM fed_bans WHERE fed_id = %s", (fed_id,))
    return int(row["n"]) if row else 0


async def fed_ban_on_join(chat, member) -> bool:
    """Si el miembro está baneado en la federación, se expulsa al entrar."""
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
        f"<b>{html.escape(_fed_name(fed_id))}</b> al intentar entrar.",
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
    return True


def _fed_status_text(chat_id: int) -> str:
    fed_id = chat_federation(chat_id)
    if not fed_id:
        return (
            "🏛️ <b>Federaciones</b>\n\n"
            "Este grupo <b>no</b> está en ninguna federación.\n\n"
            "Una federación comparte baneos entre varios grupos:\n"
            "• <code>/federacion crear [nombre]</code> — crea la tuya aquí\n"
            "• <code>/federacion unir CODIGO</code> — únete a una existente\n\n"
            "Si ya tienes una, genera un código con "
            "<code>/federacion invitar</code> y pégalo en el otro grupo."
        )
    nombre = html.escape(_fed_name(fed_id))
    return (
        f"🏛️ <b>Federación: {nombre}</b>\n\n"
        f"• Grupos unidos: <b>{_fed_group_count(fed_id)}</b>\n"
        f"• Baneos compartidos: <b>{_fed_ban_count(fed_id)}</b>\n\n"
        "📌 <b>Comandos útiles</b>\n"
        "• <code>/fedban @usuario motivo</code> — banear en todos los grupos\n"
        "• <code>/fedunban @usuario</code> — quitar el baneo global\n"
        "• <code>/federacion invitar</code> — código para unir otro grupo\n"
        "• <code>/federacion baneos</code> — lista de baneos\n"
        "• <code>/federacion salir</code> — sacar este grupo"
    )


def _fed_status_keyboard(chat_id: int) -> Optional[InlineKeyboardMarkup]:
    fed_id = chat_federation(chat_id)
    if not fed_id:
        return None
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔑 Invitar", callback_data="fed:invitar"),
                InlineKeyboardButton("🚫 Baneos", callback_data="fed:baneos"),
            ],
            [
                InlineKeyboardButton("🚪 Salir de la federación", callback_data="fed:salir"),
            ],
        ]
    )


@admin_only
async def cmd_federacion(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hub simple: /federacion [crear|invitar|unir|agregar|salir|baneos|info]."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    args = list(context.args or [])
    sub = (args[0].lower() if args else "")
    rest = args[1:]

    # Alias de subcomandos
    if sub in ("", "info", "estado", "status"):
        if chat.type == ChatType.PRIVATE:
            # En privado: listar federaciones propias
            rows = db.fetchall(
                "SELECT fed_id, name FROM federations WHERE owner_id = %s", (user.id,)
            )
            if not rows:
                await reply_html(
                    msg,
                    "🏛️ No eres dueño de ninguna federación.\n"
                    "Crea una desde un grupo con "
                    "<code>/federacion crear [nombre]</code>.",
                )
                return
            lineas = ["🏛️ <b>Tus federaciones</b>", ""]
            for r in rows:
                fid = r["fed_id"]
                lineas.append(
                    f"• <b>{html.escape(r['name'] or fid)}</b> — "
                    f"{_fed_group_count(fid)} grupos, {_fed_ban_count(fid)} baneos"
                )
            lineas.append(
                "\nEn un grupo escribe <code>/federacion</code> para ver el estado "
                "o <code>/federacion invitar</code> para un código."
            )
            await reply_html(msg, "\n".join(lineas))
            return
        await reply_html(msg, _fed_status_text(chat.id))
        kb = _fed_status_keyboard(chat.id)
        if kb:
            try:
                await msg.reply_text("Elige una acción rápida:", reply_markup=kb)
            except TelegramError:
                pass
        return

    if sub in ("crear", "create", "new"):
        if chat.type == ChatType.PRIVATE:
            await msg.reply_text("🏛️ Crea la federación desde un grupo, no en privado.")
            return
        if chat_federation(chat.id):
            await reply_html(
                msg,
                "Este grupo ya está en una federación.\n"
                "Sal con <code>/federacion salir</code> si quieres crear otra.",
            )
            return
        name = " ".join(rest).strip() or (chat.title or "Federación")
        fed_id = _new_fed_id()
        db.execute(
            "INSERT INTO federations (fed_id, name, owner_id, created_at) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (fed_id) DO NOTHING",
            (fed_id, name[:64], user.id, int(time.time())),
        )
        db.execute(
            "INSERT INTO fed_chats (fed_id, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (fed_id, chat.id),
        )
        invalidate_fed(chat.id)
        await reply_html(
            msg,
            f"🏛️ Federación <b>{html.escape(name[:64])}</b> creada.\n\n"
            "Para unir otro grupo:\n"
            "1️⃣ Aquí: <code>/federacion invitar</code>\n"
            "2️⃣ En el otro grupo: <code>/federacion unir CODIGO</code>",
        )
        return

    if sub in ("invitar", "invite", "codigo", "code"):
        # Código de un solo uso (24 h). Preferible en privado, pero también en grupo.
        fed_id = None
        if chat.type != ChatType.PRIVATE:
            fed_id = chat_federation(chat.id)
        if not fed_id and rest:
            # /federacion invitar (si tiene varias, no aplica aquí)
            pass
        if not fed_id:
            propias = db.fetchall(
                "SELECT fed_id, name FROM federations WHERE owner_id = %s", (user.id,)
            )
            if len(propias) == 1:
                fed_id = propias[0]["fed_id"]
            elif len(propias) > 1 and chat.type == ChatType.PRIVATE:
                await reply_html(
                    msg,
                    "Tienes varias federaciones. Usa el comando en el grupo de la que "
                    "quieras invitar, o crea un código desde ese grupo con "
                    "<code>/federacion invitar</code>.",
                )
                return
        if not fed_id:
            await reply_html(
                msg,
                "No hay federación en este chat.\n"
                "Crea una con <code>/federacion crear [nombre]</code> o usa el comando "
                "en un grupo que ya esté unido.",
            )
            return
        owner = _fed_owner(fed_id)
        if user.id != owner and user.id not in SUDO_USERS:
            await msg.reply_text("⛔ Solo el dueño de la federación puede crear códigos de invitación.")
            return
        code = _new_fed_code(6)
        ahora = int(time.time())
        db.execute(
            "INSERT INTO fed_invites (code, fed_id, created_by, created_at, expires_at, used_at) "
            "VALUES (%s, %s, %s, %s, %s, 0)",
            (code, fed_id, user.id, ahora, ahora + 24 * 3600),
        )
        await reply_html(
            msg,
            f"🔑 Código de invitación: <code>{code}</code>\n\n"
            f"Federación: <b>{html.escape(_fed_name(fed_id))}</b>\n"
            "Vale <b>24 horas</b> y es de <b>un solo uso</b>.\n\n"
            "En el otro grupo, un admin escribe:\n"
            f"<code>/federacion unir {code}</code>",
        )
        return

    if sub in ("unir", "join", "unirse"):
        if chat.type == ChatType.PRIVATE:
            await msg.reply_text("🏛️ Únete desde el grupo que quieres añadir, no en privado.")
            return
        if chat_federation(chat.id):
            await reply_html(
                msg,
                "Este grupo ya está en una federación.\n"
                "Sal antes con <code>/federacion salir</code>.",
            )
            return
        code = (rest[0].strip().upper() if rest else "")
        if not code:
            await reply_html(
                msg,
                "Uso: <code>/federacion unir CODIGO</code>\n"
                "El código te lo da el dueño con <code>/federacion invitar</code>.",
            )
            return
        inv = db.fetchone("SELECT * FROM fed_invites WHERE code = %s", (code,))
        if not inv:
            await msg.reply_text("❌ Código no válido.")
            return
        if int(inv.get("used_at") or 0) > 0:
            await msg.reply_text("❌ Ese código ya se usó.")
            return
        if int(inv.get("expires_at") or 0) < int(time.time()):
            await msg.reply_text("❌ Ese código caducó. Pide uno nuevo.")
            return
        fed_id = inv["fed_id"]
        db.execute(
            "UPDATE fed_invites SET used_at = %s WHERE code = %s",
            (int(time.time()), code),
        )
        db.execute(
            "INSERT INTO fed_chats (fed_id, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (fed_id, chat.id),
        )
        invalidate_fed(chat.id)
        # Aplicar baneos conocidos a miembros activos del grupo
        aplicados = 0
        for row in db.fetchall(
            "SELECT user_id FROM stats WHERE chat_id = %s", (chat.id,)
        ):
            uid = int(row["user_id"])
            if uid == context.bot.id or uid in SUDO_USERS or not is_fed_banned(fed_id, uid):
                continue
            try:
                if await is_admin_member(chat, uid):
                    continue
                await context.bot.ban_chat_member(chat.id, uid)
                aplicados += 1
            except RetryAfter as exc:
                await asyncio.sleep(float(getattr(exc, "retry_after", 1) or 1) + 0.5)
                try:
                    await context.bot.ban_chat_member(chat.id, uid)
                    aplicados += 1
                except TelegramError:
                    pass
            except TelegramError:
                pass
        extra = (
            f"\n🚫 Se aplicaron <b>{aplicados}</b> baneos ya existentes de la federación."
            if aplicados
            else ""
        )
        await reply_html(
            msg,
            f"✅ Este grupo se unió a la federación "
            f"<b>{html.escape(_fed_name(fed_id))}</b>.{extra}",
        )
        await log_event(
            chat.id,
            f"🏛️ Grupo unido a la federación <b>{html.escape(_fed_name(fed_id))}</b>.",
        )
        return

    if sub in ("agregar", "add", "sumar"):
        # Dueño de una fed añade el grupo actual sin código
        if chat.type == ChatType.PRIVATE:
            await msg.reply_text("Úsalo dentro del grupo que quieres añadir.")
            return
        if chat_federation(chat.id):
            await msg.reply_text("Este grupo ya está en una federación.")
            return
        propias = db.fetchall(
            "SELECT fed_id, name FROM federations WHERE owner_id = %s", (user.id,)
        )
        if not propias:
            await reply_html(
                msg,
                "No eres dueño de ninguna federación.\n"
                "Crea una con <code>/federacion crear [nombre]</code>.",
            )
            return
        if len(propias) > 1:
            await reply_html(
                msg,
                "Eres dueño de varias federaciones. Usa "
                "<code>/federacion invitar</code> en el grupo de la que quieras "
                "y luego <code>/federacion unir CODIGO</code> aquí.",
            )
            return
        fed_id = propias[0]["fed_id"]
        db.execute(
            "INSERT INTO fed_chats (fed_id, chat_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (fed_id, chat.id),
        )
        invalidate_fed(chat.id)
        await reply_html(
            msg,
            f"✅ Grupo añadido a <b>{html.escape(_fed_name(fed_id))}</b>.",
        )
        return

    if sub in ("salir", "leave", "exit"):
        if chat.type == ChatType.PRIVATE:
            await msg.reply_text("Usa este comando en el grupo que quieras sacar.")
            return
        fed_id = chat_federation(chat.id)
        if not fed_id:
            await msg.reply_text("Este grupo no está en ninguna federación.")
            return
        db.execute("DELETE FROM fed_chats WHERE chat_id = %s", (chat.id,))
        invalidate_fed(chat.id)
        await reply_html(
            msg,
            f"🚪 Este grupo salió de la federación "
            f"<b>{html.escape(_fed_name(fed_id))}</b>.",
        )
        return

    if sub in ("baneos", "bans", "banlist", "lista"):
        await cmd_fed_banlist(update, context)
        return

    await reply_html(
        msg,
        "🏛️ <b>Uso de /federacion</b>\n\n"
        "• <code>/federacion</code> — estado\n"
        "• <code>/federacion crear [nombre]</code>\n"
        "• <code>/federacion invitar</code> — código (24 h)\n"
        "• <code>/federacion unir CODIGO</code>\n"
        "• <code>/federacion agregar</code> — si eres el dueño\n"
        "• <code>/federacion baneos</code>\n"
        "• <code>/federacion salir</code>\n\n"
        "Moderación: <code>/fedban</code> · <code>/fedunban</code>",
    )


async def _handle_fed_callback(query, data: str, context) -> None:
    """Botones del panel /federacion."""
    accion = data.split(":", 1)[1] if ":" in data else ""
    chat = query.message.chat if query.message else None
    user = query.from_user
    if not chat or not user:
        await query.answer()
        return
    if chat.type == ChatType.PRIVATE:
        await query.answer("Usa estos botones en un grupo.", show_alert=True)
        return
    if not await is_admin_member(chat, user.id):
        await query.answer("Solo administradores.", show_alert=True)
        return

    # Reutiliza la lógica del comando fabricando un update mínimo no es trivial;
    # se delega con respuestas directas.
    if accion == "invitar":
        await query.answer()
        class _Ctx:
            args = ["invitar"]
            bot = context.bot
        # Simula args para cmd_federacion
        fake_args = ["invitar"]
        context.args = fake_args
        await cmd_federacion(
            Update(update_id=0, message=query.message),
            context,
        )
        return
    if accion == "baneos":
        await query.answer()
        context.args = []
        await cmd_fed_banlist(Update(update_id=0, message=query.message), context)
        return
    if accion == "salir":
        fed_id = chat_federation(chat.id)
        if not fed_id:
            await query.answer("Este grupo no está en una federación.", show_alert=True)
            return
        db.execute("DELETE FROM fed_chats WHERE chat_id = %s", (chat.id,))
        invalidate_fed(chat.id)
        await query.answer("Grupo sacado de la federación.")
        try:
            await query.edit_message_text(
                f"🚪 Este grupo salió de la federación "
                f"<b>{html.escape(_fed_name(fed_id))}</b>.",
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            pass
        return
    await query.answer()


async def _fed_require_ban_rights(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[Optional[str], Optional[int], Optional[str], Optional[str]]:
    """(fed_id, target_id, nombre, args) para fed-ban / fed-unban."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    fed_id = chat_federation(chat.id)
    if not fed_id:
        await msg.reply_text(
            "🏛️ Este grupo no está en una federación.\n"
            "Crea una con /federacion crear [nombre]"
        )
        return None, None, None, None

    if user.id not in SUDO_USERS:
        try:
            member = await chat.get_member(user.id)
        except TelegramError:
            member = None
        es_creador = member is not None and member.status in (
            ChatMemberStatus.OWNER,
            getattr(ChatMemberStatus, "CREATOR", ChatMemberStatus.OWNER),
        )
        puede_restringir = bool(member) and (
            getattr(member, "can_restrict_members", False) or es_creador
        )
        if member and member.status in (
            ChatMemberStatus.OWNER,
            getattr(ChatMemberStatus, "CREATOR", ChatMemberStatus.OWNER),
        ):
            puede_restringir = True
        if not puede_restringir:
            # OWNER siempre; admin solo si can_restrict_members
            status = getattr(member.status, "value", str(member.status)) if member else ""
            if status not in ("creator", "owner") and not getattr(
                member, "can_restrict_members", False
            ):
                await reply_html(
                    msg,
                    "⛔ Necesitas permiso de <b>banear usuarios</b> en este grupo.",
                )
                return None, None, None, None

    target_id, target_name, rest = await resolve_mod_target(update, context)
    if target_id is None:
        await reply_html(
            msg,
            "👤 Responde al mensaje del usuario o indica <code>@usuario</code> / ID.\n"
            "Ejemplo: <code>/fedban @spammer publicidad</code>",
        )
        return None, None, None, None
    return fed_id, target_id, target_name, " ".join(rest) if isinstance(rest, list) else rest


@admin_only
async def cmd_fed_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/fedban — banea en todos los grupos de la federación."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    fed_id, target_id, target_name, reason = await _fed_require_ban_rights(update, context)
    if not fed_id or target_id is None:
        return
    if target_id == context.bot.id or await is_admin_member(chat, target_id):
        await msg.reply_text("⛔ No puedo fed-banear a un administrador ni a mí mismo.")
        return
    owner_id = _fed_owner(fed_id)
    if target_id == owner_id or target_id in SUDO_USERS:
        await msg.reply_text("⛔ No se puede fed-banear al dueño de la federación ni al equipo del bot.")
        return

    reason = (reason or "").strip()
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
        f"los grupos de <b>{nombre_fed}</b>.\n"
        f"👮 Por: {_format_user_mention(user)}{motivo_txt}"
    )

    chats = db.fetchall("SELECT chat_id FROM fed_chats WHERE fed_id = %s", (fed_id,))
    aplicados: List[int] = []
    fallidos: List[int] = []
    for row in chats:
        chat_id = int(row["chat_id"])
        try:
            await context.bot.ban_chat_member(chat_id, target_id)
            aplicados.append(chat_id)
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 1) or 1) + 0.5)
            try:
                await context.bot.ban_chat_member(chat_id, target_id)
                aplicados.append(chat_id)
            except TelegramError as exc2:
                logger.info("Fed-ban no aplicado en %s: %s", chat_id, exc2)
                fallidos.append(chat_id)
        except TelegramError as exc:
            logger.info("Fed-ban no aplicado en %s: %s", chat_id, exc)
            fallidos.append(chat_id)
        if chat_id in aplicados:
            try:
                await context.bot.send_message(chat_id, aviso, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass
        await asyncio.sleep(0.05)

    resumen = (
        f"🚫 <b>{nombre_objetivo}</b> baneado en "
        f"<b>{len(aplicados)}</b>/<b>{len(chats)}</b> grupos de la federación."
        f"{motivo_txt}"
    )
    if fallidos:
        resumen += (
            "\n⚠️ No se pudo aplicar en algunos grupos: revisa que el bot sea admin "
            "con permiso de banear ahí."
        )
    await reply_html(msg, resumen)
    await log_event(
        chat.id,
        f"🏛️ Fed-ban de <code>{target_id}</code> por {_format_user_mention(user)} "
        f"en {len(aplicados)}/{len(chats)} grupos.{motivo_txt}",
    )


@admin_only
async def cmd_fed_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/fedunban — quita el baneo en toda la federación."""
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
    chats = db.fetchall("SELECT chat_id FROM fed_chats WHERE fed_id = %s", (fed_id,))
    for row in chats:
        try:
            await context.bot.unban_chat_member(int(row["chat_id"]), target_id, only_if_banned=True)
        except TelegramError:
            pass
        await asyncio.sleep(0.03)
    await reply_html(
        msg,
        f"✅ <b>{nombre_objetivo}</b> ya no está baneado en la federación "
        f"<b>{nombre_fed}</b> ({len(chats)} grupos).",
    )
    await log_event(
        chat.id,
        f"🏛️ Fed-unban de <code>{target_id}</code> por {_format_user_mention(user)}.",
    )


@admin_only
async def cmd_fed_banlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Lista de baneos de la federación del grupo."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    fed_id = chat_federation(chat.id) if chat.type != ChatType.PRIVATE else None
    if not fed_id:
        await msg.reply_text("Este grupo no está en ninguna federación.")
        return
    rows = db.fetchall(
        "SELECT user_id, reason FROM fed_bans WHERE fed_id = %s ORDER BY banned_at DESC LIMIT 30",
        (fed_id,),
    )
    if not rows:
        await msg.reply_text("✅ Esta federación no tiene baneos registrados.")
        return
    lines = [
        f"🚫 <b>Baneos — {html.escape(_fed_name(fed_id))}</b> ({len(rows)})",
        "",
    ]
    for row in rows:
        motivo = f" — <i>{html.escape(row['reason'])}</i>" if row.get("reason") else ""
        lines.append(f"• <code>{int(row['user_id'])}</code>{motivo}")
    await reply_html(msg, "\n".join(lines))


# Compatibilidad con nombres antiguos de comandos
async def cmd_fed_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["crear"] + list(context.args or [])
    await cmd_federacion(update, context)


async def cmd_fed_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["invitar"] + list(context.args or [])
    await cmd_federacion(update, context)


async def cmd_fed_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["unir"] + list(context.args or [])
    await cmd_federacion(update, context)


async def cmd_fed_leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["salir"] + list(context.args or [])
    await cmd_federacion(update, context)


async def cmd_fed_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = []
    await cmd_federacion(update, context)


async def _handle_fed_join_callback(query, data: str) -> None:
    """Compat: antiguos botones de aprobación (ya no se emiten)."""
    await query.answer(
        "Las invitaciones ahora se unen al momento con el código. "
        "Pide un código nuevo con /federacion invitar.",
        show_alert=True,
    )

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
        actual = as_bool(ensure_chat(chat.id).get("nsfw_enabled"))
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
_action_notice: Dict[Tuple[int, int], float] = {}


async def cmd_action_gif(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("Estos comandos son para grupos. 🎉")
        return

    try:
        await _action_gif_core(update, context, msg, chat, user)
    except Exception as exc:  # noqa: BLE001 — el comando NUNCA se queda callado
        logger.exception("Error en la acción %s: %s", getattr(msg, "text", ""), exc)
        try:
            await msg.reply_text(
                f"😅 No pude completar la acción. Inténtalo de nuevo en un momento."
            )
        except Exception:  # noqa: BLE001
            pass


async def _action_gif_core(update, context, msg, chat, user) -> None:
    source = msg.text or msg.caption or ""
    raw_cmd = source.split()[0].lstrip("/").split("@")[0].lower()
    raw_cmd = ACTION_ALIASES.get(raw_cmd, raw_cmd)
    if is_command_disabled(chat.id, raw_cmd):
        return

    cfg = ACTION_COMMANDS.get(raw_cmd)
    if not cfg:
        return

    # Cooldown para que no se spammee el GIF. Si toca esperar, se AVISA (en vez
    # de no responder nada, que parecía un bug).
    key = (chat.id, user.id)
    ahora = time.monotonic()
    ultimo = _action_cooldown.get(key, 0.0)
    espera = ACTION_COOLDOWN_SECONDS - (ahora - ultimo)
    if espera > 0:
        if ahora - _action_notice.get(key, 0.0) >= 3:
            _action_notice[key] = ahora
            await msg.reply_text(
                f"⏳ Espera <b>{max(1, int(round(espera)))}s</b> para usar otra acción 😉",
                parse_mode=ParseMode.HTML,
            )
        return
    if len(_action_cooldown) > 5000:
        _action_cooldown.clear()
        _action_notice.clear()
    _action_cooldown[key] = ahora

    if cfg.get("nsfw"):
        settings = ensure_chat(chat.id)
        if not as_bool(settings.get("nsfw_enabled")):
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

# ----------------- Citas automáticas estilo quot.ly (auto-gab) ------------------
#
# Igual que LyoSU/quote-bot: por cada mensaje del grupo hay una probabilidad de
# 1 entre N de soltar una cita guardada (las creadas con /q), siempre como
# RESPUESTA al mensaje que la disparó. Reglas del repo original:
#   · mínimo 60 s entre citas en el mismo grupo,
#   · solo si hay al menos 2 personas hablando (nada de monólogos),
#   · se prefieren las citas de quien está hablando ahora («¿te acuerdas cuando
#     dijiste esto?») y las que tienen votos,
#   · si el grupo no tiene citas creadas, no se manda NADA.
# La frecuencia se cambia con /citasfrecuencia (por defecto 1 de cada 800).

QUOTE_GAB_DEFAULT = 800          # 1 de cada 800 mensajes (como el repo)
QUOTE_GAB_COOLDOWN = 60.0        # segundos mínimos entre citas en el grupo
QUOTE_GAB_WINDOW = 300.0         # ventana para contar quién está hablando
QUOTE_GAB_MIN_SPEAKERS = 2       # no disparar si solo habla una persona

_quote_gab_last: Dict[int, float] = {}              # chat_id -> último disparo (s)
_quote_speakers: Dict[int, Dict[int, float]] = {}   # chat_id -> {user_id: ts}


def quote_gab_freq(chat_id: int) -> int:
    """1 de cada N mensajes; 0 = apagado (configurable con /citasfrecuencia)."""
    try:
        valor = ensure_chat(chat_id).get("quote_gab")
        return int(valor) if valor not in (None, "") else QUOTE_GAB_DEFAULT
    except Exception:  # noqa: BLE001
        return QUOTE_GAB_DEFAULT


def _gab_speaker(chat_id: int, user_id: int) -> None:
    """Anota quién está hablando (para no soltar citas en un monólogo)."""
    ahora = time.time()
    mapa = _quote_speakers.setdefault(chat_id, {})
    mapa[user_id] = ahora
    for uid in [u for u, ts in mapa.items() if ahora - ts > QUOTE_GAB_WINDOW]:
        mapa.pop(uid, None)
    if len(_quote_speakers) > 500:
        for clave in list(_quote_speakers)[:50]:
            _quote_speakers.pop(clave, None)


def _gab_active_speakers(chat_id: int) -> set:
    ahora = time.time()
    mapa = _quote_speakers.get(chat_id) or {}
    return {uid for uid, ts in mapa.items() if ahora - ts <= QUOTE_GAB_WINDOW}


def random_saved_quote(chat_id: int) -> Optional[Dict[str, Any]]:
    """Una cita creada por la gente con /q en este grupo, al azar (o None)."""
    try:
        return db.fetchone(
            "SELECT * FROM quotes WHERE chat_id = %s ORDER BY RANDOM() LIMIT 1",
            (chat_id,),
        )
    except Exception:  # noqa: BLE001
        return None


def _pick_auto_quote(chat_id: int) -> Optional[Dict[str, Any]]:
    """Cita guardada al azar, como en quot.ly:

    50% de alguien que está hablando ahora (efecto «¿te acuerdas cuando
    dijiste esto?») y, si se puede, de las que ya tienen votos; si no,
    cualquiera de las creadas con /q.
    """
    activos = _gab_active_speakers(chat_id)
    try:
        if activos and random.random() < 0.5:
            ids = sorted(activos)[:20]
            marc = ",".join(["%s"] * len(ids))
            row = db.fetchone(
                f"SELECT * FROM quotes WHERE chat_id = %s AND user_id IN ({marc})"
                " ORDER BY RANDOM() LIMIT 1",
                tuple([chat_id] + ids),
            )
            if row:
                return row
        row = db.fetchone(
            "SELECT * FROM quotes WHERE chat_id = %s"
            " AND (react_laugh + react_cry + react_angry) > 0"
            " ORDER BY RANDOM() LIMIT 1",
            (chat_id,),
        )
        if row:
            return row
    except Exception:  # noqa: BLE001
        pass
    return random_saved_quote(chat_id)


async def maybe_auto_quote(bot, chat_id: int, reply_to: int) -> None:
    """Posible cita automática estilo quot.ly (probabilidad 1/N por mensaje)."""
    try:
        freq = quote_gab_freq(chat_id)
        if freq <= 0 or not reply_to:
            return
        ahora = time.time()
        if ahora - _quote_gab_last.get(chat_id, 0.0) < QUOTE_GAB_COOLDOWN:
            return
        if len(_gab_active_speakers(chat_id)) < QUOTE_GAB_MIN_SPEAKERS:
            return
        if random.randrange(freq) != 0:
            return
        row = _pick_auto_quote(chat_id)
        if not row or not (row.get("text") or "").strip():
            return  # sin citas creadas → no se manda nada al grupo
        _quote_gab_last[chat_id] = ahora
        name = (row.get("name") or "Alguien").strip()
        username = (row.get("username") or "").strip()
        text = (row.get("text") or "").strip()
        avatar = await _fetch_avatar_bytes(bot, int(row.get("user_id") or 0))
        webp = render_quote(
            name, username, text, avatar_bytes=avatar,
            user_id=int(row.get("user_id") or 0),
        )
        counts = (
            int(row.get("react_laugh") or 0),
            int(row.get("react_cry") or 0),
            int(row.get("react_angry") or 0),
        )
        pack = get_quote_pack(chat_id)
        kb = build_quote_reaction_keyboard(
            row.get("id") or "", counts, pack_name=(pack or {}).get("pack_name") or ""
        )
        buf_io = io.BytesIO(webp)
        buf_io.name = "quote.webp"
        # Siempre como respuesta al mensaje que la disparó (nunca suelta).
        await bot.send_sticker(
            chat_id, sticker=buf_io, reply_to_message_id=reply_to, reply_markup=kb
        )
    except Exception as exc:  # noqa: BLE001 — una cita fallida no rompe el chat
        logger.debug("Cita automática falló en %s: %s", chat_id, exc)


async def _auto_quote_segura(bot, chat_id: int, reply_to: int) -> None:
    """Lanza la cita automática en segundo plano sin frenar el chat."""
    try:
        await maybe_auto_quote(bot, chat_id, reply_to)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Cita automática falló en %s: %s", chat_id, exc)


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
        logger.warning("No pude guardar la cita: %s", exc)
        return ""
    return qid


def get_quote(qid: str) -> Optional[Dict[str, Any]]:
    return db.fetchone("SELECT * FROM quotes WHERE id = %s", (qid,))


def set_quote_vote(qid: str, user_id: int, idx: int) -> List[int]:
    """Voto único por usuario: 1 emoji de los 3.

    - Clic en un emoji nuevo → mueve el voto (resta el anterior, suma el nuevo).
    - Clic en el emoji ya votado → retira el voto.
    Devuelve los tres contadores actualizados.
    """
    if not (0 <= idx < len(_QUOTE_REACTION_COLS)):
        raise ValueError(f"Índice de reacción inválido: {idx}")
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
    except Exception:  # noqa: BLE001 — sin avatar se usa la inicial; nunca rompe
        pass
    return None


async def _fetch_media_bytes(bot, msg, max_bytes: int = 4 * 1024 * 1024) -> Optional[bytes]:
    """Descarga la foto/sticker del mensaje (None si no hay media o falla)."""
    if not msg:
        return None
    file_id = ""
    if getattr(msg, "photo", None):
        file_id = msg.photo[-1].file_id
    elif getattr(msg, "sticker", None) and not getattr(msg.sticker, "is_animated", False):
        file_id = msg.sticker.file_id
    elif getattr(msg, "animation", None) and getattr(msg.animation, "thumb", None):
        file_id = msg.animation.thumb.file_id
    elif getattr(msg, "video", None) and getattr(msg.video, "thumb", None):
        file_id = msg.video.thumb.file_id
    if not file_id:
        return None
    try:
        archivo = await bot.get_file(file_id)
        data = bytes(await archivo.download_as_bytearray())
        return data if len(data) <= max_bytes else None
    except Exception:  # noqa: BLE001 — sin media la cita sale igual
        return None


def _media_icon(msg) -> str:
    """Emoji que representa la media de un mensaje (para la línea de respuesta)."""
    if not msg:
        return ""
    for attr, icon in (
        ("photo", "🖼"), ("sticker", "🎨"), ("animation", "▶️"),
        ("video", "▶️"), ("video_note", "📹"), ("voice", "🎤"),
        ("audio", "🎵"), ("document", "📄"), ("location", "📍"),
        ("contact", "👤"), ("poll", "📊"), ("dice", "🎲"),
        ("game", "🎮"), ("venue", "📍"),
    ):
        if getattr(msg, attr, None):
            return icon
    return ""


def _media_label(msg) -> str:
    """Texto corto para un mensaje que solo lleva media («🖼 Foto»)."""
    etiquetas = {
        "🖼": "Foto", "🎨": "Sticker", "▶️": "Vídeo", "📹": "Vídeo",
        "🎤": "Mensaje de voz", "🎵": "Audio", "📄": "Documento",
        "📍": "Ubicación", "👤": "Contacto", "📊": "Encuesta",
        "🎲": "Dado", "🎮": "Juego",
    }
    icono = _media_icon(msg)
    return f"{icono} {etiquetas.get(icono, 'Media')}".strip() if icono else ""


def _forward_label(msg) -> str:
    """«Reenviado de …» si el mensaje es un reenvío (estilo quot.ly)."""
    if not msg:
        return ""
    origin = getattr(msg, "forward_origin", None)
    if origin:
        su = getattr(origin, "sender_user", None)
        if su:
            return f"🔁 Reenviado de {_full_name(su)}"
        chat = getattr(origin, "chat", None)
        if chat and getattr(chat, "title", None):
            return f"🔁 Reenviado de {chat.title}"
        nm = getattr(origin, "sender_user_name", None)
        if nm:
            return f"🔁 Reenviado de {nm}"
    fa = getattr(msg, "forward_from", None)
    if fa:
        return f"🔁 Reenviado de {_full_name(fa)}"
    fc = getattr(msg, "forward_from_chat", None)
    if fc and getattr(fc, "title", None):
        return f"🔁 Reenviado de {fc.title}"
    fs = getattr(msg, "forward_sender_name", None)
    if fs:
        return f"🔁 Reenviado de {fs}"
    return ""


# --------------------------------- Citas ------------------------------------

# Diseño de la cita: bocadillo de cristal sobre fondo degradado (estilo bots clásicos).
QUOTE_BUBBLE = (42, 42, 62, 255)         # relleno sólido del bocadillo (morado oscuro)
QUOTE_BUBBLE_LINE = (255, 255, 255, 88)  # borde luminoso tipo cristal
QUOTE_NAME = (185, 155, 245)     # nombre del citado (lavanda suave)
QUOTE_TEXT = (255, 255, 255)     # texto de la cita y la inicial del avatar
QUOTE_AVA1 = ((240, 190, 255), (120, 55, 205))   # degradado del avatar (lila → violeta oscuro)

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


def _bg_gradient(w: int, h: int):
    """Fondo de la cita: azul marino oscuro con resplandor morado arriba a la
    derecha (degradado radial suave, estilo glassmorphism)."""
    from PIL import Image

    base = (26, 26, 46)      # #1a1a2e
    glow = (95, 58, 108)     # resplandor rosado/violeta del borde derecho
    sw = 128
    sh = max(2, 128 * h // w)
    small = Image.new("RGB", (sw, sh))
    px = small.load()
    cx, cy = sw * 1.02, sh * 0.35        # foco del resplandor (borde derecho)
    maxd = (sw ** 2 + sh ** 2) ** 0.5
    for y in range(sh):
        for x in range(sw):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 / maxd
            t = max(0.0, 1.0 - d * 1.15) ** 1.5
            px[x, y] = tuple(int(b + (g - b) * t) for b, g in zip(base, glow))
    resample = getattr(Image, "Resampling", Image).BICUBIC
    return small.resize((w, h), resample)


def _render_quote_legacy(
    name: str,
    username: str,
    text: str,
    avatar_bytes: Optional[bytes] = None,
) -> bytes:
    """Dibuja la cita como sticker WebP estilo bocadillo de cristal (máx. 512 px).

    Estilo clásico de cita: SIN fondo, avatar circular a la izquierda, nombre en
    lila con negrita y el mensaje en blanco dentro de un bocadillo de cristal con
    cola curva. Mejoras:
      · El bocadillo se AJUSTA al ancho real del texto (nombre + líneas): ya no
        queda un hueco vacío a la derecha cuando el mensaje es corto.
      · La composición se recorta a su contenido y se reescala para que el lado
        mayor sea 512 px => sticker más grande y sin márgenes transparentes.
    El texto se muestra completo y TAL COMO se escribió (se respetan los saltos
    de línea; solo se parte lo que desborda el ancho máximo).
    """
    from PIL import Image, ImageDraw, ImageFilter, ImageOps

    AV = 128          # diámetro del avatar
    pad = 24          # relleno interior del bocadillo
    name_h = 44       # alto de la línea del nombre
    GAP = 8           # hueco avatar-bocadillo
    M = 34            # margen para que la cola/sombra no se recorten

    probe = Image.new("RGB", (8, 8))
    pdraw = ImageDraw.Draw(probe)

    label = (name or "Alguien").strip()
    size_name = 34
    font_name = _get_font(size_name, True)

    raw_lines = (text or "").split("\n")
    while len(raw_lines) > 1 and not raw_lines[-1].strip():
        raw_lines.pop()
    lines: List[str] = raw_lines or [""]

    # 1) Fuente del texto: bajar tamaño hasta que TODO entre en el ancho máximo;
    #    si una línea es más ancha, partirla por palabras.
    MAX_TEXT_W = 512
    font_text = _get_font(38, True)
    line_h = 46
    for size_txt in (38, 34, 30, 27, 24, 22, 20, 18, 16, 14):
        font_text = _get_font(size_txt, True)
        line_h = size_txt + 8
        if all(_text_w(pdraw, ln, font_text) <= MAX_TEXT_W for ln in lines):
            break
    else:
        font_text = _get_font(14, True)
        line_h = 22
        wrapped: List[str] = []
        for ln in lines:
            if _text_w(pdraw, ln, font_text) <= MAX_TEXT_W:
                wrapped.append(ln)
            else:
                wrapped.extend(_wrap_text(pdraw, ln, font_text, MAX_TEXT_W, max_lines=1000))
        lines = wrapped

    # 2) Ancho interior del bocadillo = ancho real del contenido (sin hueco).
    content_text_w = max([_text_w(pdraw, ln, font_text) for ln in lines] + [1])
    while size_name > 18 and _text_w(pdraw, label, font_name) > max(content_text_w, 220):
        size_name -= 2
        font_name = _get_font(size_name, True)
    label = _fit_text(pdraw, label, font_name, max(content_text_w, 220))

    inner_w = max(content_text_w, _text_w(pdraw, label, font_name))
    b_x0 = M + AV + GAP               # bocadillo pegado al avatar
    tx0 = b_x0 + pad
    b_x1 = tx0 + inner_w + pad        # borde derecho pegado al texto (sin hueco)

    bubble_h = 2 * pad + name_h + 8 + len(lines) * line_h
    W = b_x1 + M
    H = bubble_h + 2 * M
    bubble_y0 = M
    bubble_y1 = M + bubble_h
    name_y = bubble_y0 + pad
    text_y0 = name_y + name_h + 8
    av_y = bubble_y0 + (bubble_h - AV) // 2

    # Lienzo transparente + bocadillo de cristal en su propia capa.
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ldrw = ImageDraw.Draw(layer)
    _rounded_rect(
        ldrw, (b_x0, bubble_y0, b_x1, bubble_y1), 44,
        fill=QUOTE_BUBBLE, outline=QUOTE_BUBBLE_LINE, width=3,
    )
    # Cola curva integrada en la esquina inferior izquierda.
    ldrw.rounded_rectangle(
        (b_x0 - 12, bubble_y1 - 52, b_x0 + 40, bubble_y1 - 6),
        radius=16, fill=QUOTE_BUBBLE,
    )
    tail_box = (b_x0 - 18, bubble_y1 - 42, b_x0 + 46, bubble_y1 + 20)
    ldrw.pieslice(tail_box, start=90, end=180, fill=QUOTE_BUBBLE)
    ldrw.arc(tail_box, start=90, end=180, fill=QUOTE_BUBBLE_LINE, width=3)
    # Sombra suave.
    sh = layer.filter(ImageFilter.GaussianBlur(1))
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (b_x0 + 2, bubble_y0 + 6, b_x1 + 2, bubble_y1 + 6),
        radius=44, fill=(0, 0, 0, 90),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(10))
    img = Image.alpha_composite(img, shadow)
    img = Image.alpha_composite(img, sh)
    draw = ImageDraw.Draw(img)

    # Avatar a la izquierda: foto del usuario o inicial sobre degradado lila.
    ax, ay = M, av_y
    if avatar_bytes:
        try:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            ava = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
            ava = ImageOps.fit(ava, (AV, AV), resample)
            mask = Image.new("L", (AV, AV), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, AV, AV), fill=255)
            img.paste(ava, (ax, ay), mask)
        except Exception:  # noqa: BLE001
            avatar_bytes = None
    if not avatar_bytes:
        circ, mask = _gradient_circle(AV, *QUOTE_AVA1)
        img.paste(circ, (ax, ay), mask)
        inicial = ((name or "A").strip() or "A")[:1].upper()
        font_ini = _get_font(64, True)
        iw = _text_w(draw, inicial, font_ini)
        draw.text(
            (ax + (AV - iw) // 2, ay + (AV - 72) // 2),
            inicial, font=font_ini, fill=QUOTE_TEXT,
        )

    # Nombre del citado (lila, negrita).
    draw.text((tx0, name_y), label, font=font_name, fill=QUOTE_NAME)

    # Texto de la cita (blanco), tal como se escribió.
    ty = text_y0
    for line in lines:
        draw.text((tx0, ty), line, font=font_text, fill=QUOTE_TEXT)
        ty += line_h

    # 3) Recortar al contenido y reescalar a 512 px (más grande, sin márgenes).
    bbox = img.getchannel("A").getbbox()
    if bbox:
        img = img.crop(bbox)
    w, h = img.size
    scale = 512.0 / max(w, h)
    resample = getattr(Image, "Resampling", Image).LANCZOS
    img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), resample)

    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


def render_quote(
    name: str,
    username: str,
    text: str,
    avatar_bytes: Optional[bytes] = None,
    user_id: int = 0,
    entities: Optional[list] = None,
    reply_name: str = "",
    reply_text: str = "",
    reply_media_icon: str = "",
    media_bytes: Optional[bytes] = None,
    forward_label: str = "",
) -> bytes:
    """Cita estilo quot.ly (LyoSU/quote-bot): bocadillo + avatar + respuesta.

    Ver `remi/quote_render.py`. Si algo falla, cae al render antiguo para que
    /q siga funcionando siempre."""
    try:
        from remi.quote_render import render_quote_image

        return render_quote_image(
            text,
            name,
            username,
            avatar_bytes=avatar_bytes,
            user_id=user_id,
            entities=entities,
            reply_name=reply_name,
            reply_text=reply_text,
            reply_media_icon=reply_media_icon,
            media_bytes=media_bytes,
            forward_label=forward_label,
        )
    except Exception as exc:  # noqa: BLE001 — nunca rompe /q
        logger.warning("Render estilo quot.ly falló, uso el clásico: %s", exc)
        return _render_quote_legacy(name, username, text, avatar_bytes=avatar_bytes)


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
QUOTE_BUFFER_MAX = 120
QUOTE_MIN_TEXT = 12  # caracteres mínimos para que un mensaje sea "citable"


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
    """Guarda un mensaje reciente (y quién habla) para las citas del grupo."""
    _gab_speaker(msg.chat_id, user.id if user else 0)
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
    if replied is not None and (replied.text or replied.caption or _media_icon(replied)):
        user = replied.from_user
        text = (replied.text or replied.caption or "").strip() or _media_label(replied)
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

    # Datos extra estilo quot.ly: entidades, cita de respuesta, media y reenvío.
    entidades = None
    reply_name = reply_text = reply_media_icon = ""
    media_bytes = None
    forward_label = ""
    if replied is not None and (replied.text or replied.caption):
        entidades = replied.entities or replied.caption_entities or None
    if replied is not None:
        media_bytes = await _fetch_media_bytes(context.bot, replied)
        forward_label = _forward_label(replied)
        rr = replied.reply_to_message
        if rr is not None:
            r_user = rr.from_user
            reply_name = (
                _full_name(r_user) if r_user else ((rr.chat.title if rr.chat else "") or "")
            )
            reply_text = (rr.text or rr.caption or "").strip()
            if not reply_text:
                reply_media_icon = _media_icon(rr)
                reply_text = _media_label(rr).split(" ", 1)[-1] if _media_label(rr) else ""

    name = _full_name(user)
    username = f"@{user.username}" if user and getattr(user, "username", None) else ""
    avatar = await _fetch_avatar_bytes(context.bot, user.id if user else 0)
    solicitante = update.effective_user
    webp = render_quote(
        name, username, text, avatar_bytes=avatar,
        user_id=user.id if user else 0,
        entities=entidades,
        reply_name=reply_name, reply_text=reply_text,
        reply_media_icon=reply_media_icon,
        media_bytes=media_bytes, forward_label=forward_label,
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


# ------------------------- Frecuencia de citas automáticas --------------------

QUOTE_GAB_PRESETS: Dict[str, int] = {
    "off": 0, "apagado": 0, "apagadas": 0, "no": 0,
    "a_menudo": 200, "amenudo": 200,
    "a_veces": 800, "aveces": 800,
    "rara_vez": 2000, "raravez": 2000,
}


@admin_only
async def cmd_citas_frecuencia(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/citasfrecuencia — cada cuántos mensajes salen citas automáticas (1/N)."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    arg = "_".join((context.args or [])).strip().lower()
    actual = quote_gab_freq(chat.id)
    if not arg:
        estado = "🔴 apagadas" if actual <= 0 else f"🟢 1 de cada <b>{actual}</b> mensajes"
        await reply_html(
            msg,
            "🎲 <b>Citas automáticas del grupo</b>\n"
            f"Estado: {estado}\n"
            "Se mandan como respuesta a un mensaje, con un mínimo de 1 minuto "
            "entre cita y cita, y solo si hay 2 o más personas hablando.\n\n"
            "<code>/citasfrecuencia off</code> — nunca\n"
            "<code>/citasfrecuencia a menudo</code> — 1 de cada 200 mensajes\n"
            "<code>/citasfrecuencia a veces</code> — 1 de cada 800 mensajes\n"
            "<code>/citasfrecuencia rara vez</code> — 1 de cada 2000 mensajes\n"
            "<i>(o escribe el número de mensajes entre cita y cita)</i>",
        )
        return
    if arg.isdigit():
        valor = int(arg)
        valor = 0 if valor == 0 else max(10, min(100000, valor))
    elif arg in QUOTE_GAB_PRESETS:
        valor = QUOTE_GAB_PRESETS[arg]
    else:
        await reply_html(
            msg,
            "🎲 Uso: <code>/citasfrecuencia off|a menudo|a veces|rara vez</code> "
            "o un número de mensajes (p. ej. <code>/citasfrecuencia 500</code>).",
        )
        return
    try:
        set_chat_setting(chat.id, quote_gab=valor)
    except Exception as exc:  # noqa: BLE001
        await msg.reply_text(f"⚠️ No pude guardar el ajuste: {exc}")
        return
    txt = "🔴 Citas automáticas <b>apagadas</b>." if valor == 0 else (
        f"🎲 Listo: saldrá una cita <b>1 de cada {valor}</b> mensajes."
    )
    await reply_html(msg, txt)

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
# 24. RANKING DEL GRUPO
# ==============================================================================

# ------------------------------ Actividad ----------------------------------

_stats_pending: Dict[Tuple[int, int], int] = {}
_act_pending: Dict[Tuple[int, int, int], Tuple[int, str]] = {}  # (chat, user, día) -> (msgs, nombre)


def bump_stats(chat_id: int, user_id: int, name: str = "") -> None:
    """Cuenta el mensaje en memoria; se vuelca a la BD cada poco (sin 1 escritura por mensaje)."""
    key = (chat_id, user_id)
    _stats_pending[key] = _stats_pending.get(key, 0) + 1
    day = int(time.time() // 86400)
    akey = (chat_id, user_id, day)
    count, prev = _act_pending.get(akey, (0, ""))
    _act_pending[akey] = (count + 1, name or prev)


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
    global _stats_pending, _act_pending
    if not _stats_pending and not _act_pending:
        return
    if _stats_pending:
        pending, _stats_pending = _stats_pending, {}
        for (chat_id, user_id), count in pending.items():
            try:
                _sumar_contador(
                    "stats", {"chat_id": chat_id, "user_id": user_id}, "messages", count
                )
            except Exception:  # noqa: BLE001 — un registro no debe romper el resto
                logger.exception("No pude guardar la actividad del chat %s", chat_id)
    if _act_pending:
        pending_act, _act_pending = _act_pending, {}
        for (chat_id, user_id, day), (count, name) in pending_act.items():
            try:
                fila = db.fetchone(
                    "SELECT messages FROM activity_daily "
                    "WHERE chat_id = %s AND user_id = %s AND day = %s",
                    (chat_id, user_id, day),
                )
                if fila:
                    db.execute(
                        "UPDATE activity_daily SET messages = messages + %s, name = %s "
                        "WHERE chat_id = %s AND user_id = %s AND day = %s",
                        (count, name, chat_id, user_id, day),
                    )
                else:
                    db.execute(
                        "INSERT INTO activity_daily (chat_id, user_id, day, messages, name) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (chat_id, user_id, day, count, name),
                    )
            except Exception:  # noqa: BLE001 — un registro no debe romper el resto
                logger.exception(
                    "No pude guardar la actividad diaria del chat %s", chat_id
                )
    # Depuración: se conservan 40 días de actividad (suficiente para el ranking).
    try:
        db.execute(
            "DELETE FROM activity_daily WHERE day < %s",
            (int(time.time() // 86400) - 40,),
        )
    except Exception:  # noqa: BLE001 — la limpieza es un extra
        pass


# --------------------------- Ranking del grupo ------------------------------

_RANK_PERIODS: Dict[str, Tuple[int, str]] = {
    "hoy": (1, "☀️ Últimas 24 horas"),
    "semana": (7, "📅 Últimos 7 días"),
    "mes": (30, "🗓️ Últimos 30 días"),
}


def _ranking_rows(chat_id: int, periodo: str):
    """Top 10 del periodo + total de mensajes + título del periodo."""
    flush_stats()
    days, titulo = _RANK_PERIODS.get(periodo, _RANK_PERIODS["semana"])
    min_day = int(time.time() // 86400) - (days - 1)
    rows = db.fetchall(
        "SELECT user_id, SUM(messages) AS total, MAX(name) AS name "
        "FROM activity_daily WHERE chat_id = %s AND day >= %s "
        "GROUP BY user_id ORDER BY total DESC LIMIT 10",
        (chat_id, min_day),
    )
    total = db.fetchone(
        "SELECT COALESCE(SUM(messages), 0) AS n FROM activity_daily "
        "WHERE chat_id = %s AND day >= %s",
        (chat_id, min_day),
    )
    return rows or [], int(total["n"] if total else 0), titulo


def _ranking_caption(rows, total: int, titulo: str) -> str:
    lines = ["🏆 <b>Clasificación del grupo</b>", f"<i>{titulo}</i>", ""]
    if not rows:
        lines.append("📭 <b>Aún no hay actividad suficiente.</b>")
    else:
        medallas = ["🥇", "🥈", "🥉"]
        for i, r in enumerate(rows):
            marca = medallas[i] if i < 3 else f"{i + 1}."
            nombre = html.escape((r.get("name") or "Sin nombre")[:20])
            lines.append(f"{marca} 👤 {nombre} • <b>{int(r['total'] or 0)}</b>")
        lines += ["", f"💬 Total: <b>{total}</b> mensajes"]
    return "\n".join(lines)


def _ranking_keyboard(periodo: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("☀️ 24 horas", callback_data="rank:hoy")],
            [
                InlineKeyboardButton("📅 7 días", callback_data="rank:semana"),
                InlineKeyboardButton("🗓️ 30 días", callback_data="rank:mes"),
            ],
        ]
    )


def render_ranking_chart(rows, titulo: str, total: int = 0) -> bytes:
    """Gráfico de barras horizontales de la clasificación (PNG, estilo Remi).

    Se ve completo con pocos o muchos participantes: alto mínimo + bloque de
    barras centrado verticalmente, cabecera clara y total al pie.
    """
    from PIL import Image, ImageDraw

    # Quita emojis del subtítulo para el dibujo (la fuente del gráfico no los
    # renderiza a color); en el caption de Telegram sí se ven con normalidad).
    plain = "".join(
        ch for ch in (titulo or "")
        if not (0x2600 <= ord(ch) <= 0x27BF or 0x1F300 <= ord(ch) <= 0x1FAFF
                or ord(ch) in (0xFE0F, 0x200D))
    ).strip()

    W = 880
    row_h = 58
    header = 168
    footer = 118
    n = max(1, len(rows))
    min_H = 560
    H = max(min_H, header + n * row_h + footer)
    img = _bg_gradient(W, H)
    d = ImageDraw.Draw(img)

    # Cabecera: título + periodo.
    d.text((48, 44), "CLASIFICACIÓN DEL GRUPO",
           font=_get_font(32, True), fill=(255, 255, 255))
    if plain:
        d.text((48, 98), plain, font=_get_font(23, True), fill=(255, 90, 170))

    if rows:
        vmax = max(int(r.get("total") or 0) for r in rows) or 1
        # Centrar el bloque de barras entre cabecera y pie (se ve completo
        # aunque haya pocas filas).
        block_h = len(rows) * row_h
        y0 = header + max(0, (H - header - footer - block_h) // 2)
        name_x = 300
        bar_x = 330
        bar_max = W - bar_x - 140
        for i, r in enumerate(rows):
            y = y0 + i * row_h
            name = ((r.get("name") or f"usuario {r.get('user_id')}").strip()[:22]) or "…"
            font = _get_font(21, True)
            while len(name) > 3 and _text_w(d, name, font) > name_x - 60:
                name = name[:-2] + "…"
            d.text(
                (name_x - 20 - _text_w(d, name, font), y + 10),
                name, font=font, fill=(225, 225, 240),
            )
            val = int(r.get("total") or 0)
            wpx = max(16, int(bar_max * val / vmax))
            color = (255, 51, 153) if i == 0 else (125, 90, 255)
            _rounded_rect(d, (bar_x, y + 6, bar_x + wpx, y + 42), 18, fill=color)
            d.text(
                (bar_x + wpx + 14, y + 10), str(val),
                font=_get_font(21, True), fill=(255, 255, 255),
            )

    # Pie: total de mensajes + marca.
    total_txt = f"Total: {int(total or 0):,} mensajes".replace(",", ".")
    d.text((48, H - 52), total_txt, font=_get_font(22, True), fill=(200, 200, 220))
    marca = "Remi · Panel de ayuda"
    d.text(
        (W - 48 - _text_w(d, marca, _get_font(16, False)), H - 50),
        marca, font=_get_font(16, False), fill=(120, 120, 150),
    )
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


async def _show_ranking(query, periodo: str) -> None:
    """Muestra la clasificación con gráfico (desde los botones de periodo)."""
    msg = query.message
    chat_id = msg.chat_id if msg else 0
    raw = ensure_chat(chat_id).get("ranking_enabled")
    if not (1 if raw is None else int(raw or 0)):
        try:
            await query.answer("El ranking está desactivado en este grupo.", show_alert=True)
        except Exception:  # noqa: BLE001
            pass
        return
    rows, total, titulo = _ranking_rows(chat_id, periodo)
    caption = _ranking_caption(rows, total, titulo)
    kb = _ranking_keyboard(periodo)
    bot = query.get_bot()
    if rows:
        chart = await asyncio.to_thread(render_ranking_chart, rows, titulo, total)
        if msg and msg.photo:
            try:
                from telegram import InputMediaPhoto

                await query.edit_message_media(
                    media=InputMediaPhoto(
                        media=chart, caption=caption, parse_mode=ParseMode.HTML
                    ),
                    reply_markup=kb,
                )
                return
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
            except Exception:  # noqa: BLE001 — se reintenta enviando uno nuevo
                pass
        try:
            await msg.delete()
        except TelegramError:
            pass
        await bot.send_photo(
            chat_id=chat_id,
            photo=chart,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            message_thread_id=getattr(msg, "message_thread_id", None),
        )
        return
    # Sin datos todavía: mensaje de texto.
    if msg and msg.photo:
        try:
            await msg.delete()
        except TelegramError:
            pass
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            message_thread_id=getattr(msg, "message_thread_id", None),
        )
        return
    try:
        await msg.edit_text(text=caption, parse_mode=ParseMode.HTML, reply_markup=kb)
    except BadRequest:
        await bot.send_message(
            chat_id=chat_id, text=caption, parse_mode=ParseMode.HTML, reply_markup=kb
        )


async def cmd_ranking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ranking — clasificación de mensajes del grupo (admins: /ranking on|off)."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        if msg:
            await msg.reply_text(
                "🏆 Usa <code>/ranking</code> dentro de un grupo.",
                parse_mode=ParseMode.HTML,
            )
        return
    args = context.args or []

    # Activar / desactivar el ranking del grupo (solo admins).
    if args and args[0].lower() in ("on", "off", "activar", "desactivar", "enable", "disable"):
        if not await is_user_admin(update, context):
            await msg.reply_text("⛔ Solo un administrador puede cambiar el ranking.")
            return
        enable = args[0].lower() in ("on", "activar", "enable")
        set_chat_setting(chat.id, ranking_enabled=1 if enable else 0)
        estado = "activado ✅" if enable else "desactivado ❌"
        await msg.reply_text(f"🏆 Ranking del grupo {estado}.")
        return

    # Si el grupo lo tiene desactivado, no se muestra.
    raw = ensure_chat(chat.id).get("ranking_enabled")
    enabled = 1 if raw is None else int(raw or 0)
    if not enabled:
        await msg.reply_text(
            "🏆 El ranking está <b>desactivado</b> en este grupo.\n"
            "Un administrador puede activarlo con <code>/ranking on</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    periodo = "semana"
    if args:
        a = args[0].lower()
        if a in ("hoy", "24h", "24"):
            periodo = "hoy"
        elif a in ("semana", "7d", "7"):
            periodo = "semana"
        elif a in ("mes", "30d", "30"):
            periodo = "mes"
    rows, total, titulo = _ranking_rows(chat.id, periodo)
    caption = _ranking_caption(rows, total, titulo)
    kb = _ranking_keyboard(periodo)
    if rows:
        chart = await asyncio.to_thread(render_ranking_chart, rows, titulo, total)
        await msg.reply_photo(
            photo=chart, caption=caption, parse_mode=ParseMode.HTML, reply_markup=kb
        )
    else:
        await msg.reply_text(caption, parse_mode=ParseMode.HTML, reply_markup=kb)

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
    # Las citas automáticas ya no van por aquí: se deciden mensaje a mensaje
    # (estilo quot.ly, ver maybe_auto_quote).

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
                InlineKeyboardButton("✨ Funciones", callback_data="funcs:0"),
                InlineKeyboardButton("❓ FAQ", callback_data="mod:0:FAQ"),
            ],
            [
                InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL),
                InlineKeyboardButton(
                    "➕ Otro grupo",
                    url=f"https://t.me/{username}?startgroup=true",
                ),
            ],
        ]
    )
    try:
        from remi.help_cards import footer, header

        await chat.send_message(
            header("¡GRACIAS POR AGREGARME!", "Soy Remi")
            + "\n\n"
            + build_setup_steps()
            + "\n\n"
            + "<i><code>/ayuda</code> para ver todos los comandos</i>"
            + "\n\n"
            + footer(),
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    except TelegramError as exc:
        logger.warning("No pude saludar al agregarme en %s: %s", chat.id, exc)


# ==============================================================================
# AFK (AUSENTES): /afk, atajo «brb» y avisos de vuelta
# ==============================================================================
#
# · /afk  ·  /afk <motivo>  →  te marca como ausente y el bot lo avisa en el chat.
# · «brb»  ·  «brb <motivo>»  →  mismo efecto sin escribir comando.
# · Respondiendo a un sticker/GIF/foto/vídeo con /afk, ese archivo se usa como
#   «pantalla de ausencia»: se enseña cuando alguien busca al ausente.
# · Cuando el ausente vuelve a escribir en el grupo, el bot celebra su vuelta
#   con el tiempo que estuvo fuera.

AFK_PING_COOLDOWN = 45.0        # s entre avisos al buscar al mismo ausente
_afk_ping_cd: Dict[Tuple[int, int], float] = {}


def _afk_duracion(segundos: float) -> str:
    """Duración legible en español: «2 d 5 h» · «1 h 23 min» · «40 s»."""
    total = max(0, int(segundos))
    partes: List[str] = []
    for unidad, secs in (("d", 86400), ("h", 3600), ("min", 60)):
        valor, total = divmod(total, secs)
        if valor:
            partes.append(f"{valor} {unidad}")
    if total or not partes:
        partes.append(f"{total} s")
    return " ".join(partes[:2])


def _afk_get(chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    fila = db.fetchone(
        "SELECT * FROM afk WHERE chat_id = %s AND user_id = %s", (chat_id, user_id)
    )
    return dict(fila) if fila else None


def _afk_guardar(
    chat_id: int,
    user_id: int,
    nombre: str,
    username: str,
    motivo: str,
    media_file_id: str,
    media_kind: str,
) -> None:
    db.execute(
        """
        INSERT INTO afk (chat_id, user_id, user_name, username, reason,
                         media_file_id, media_kind, since)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (chat_id, user_id) DO UPDATE SET
            user_name = EXCLUDED.user_name,
            username = EXCLUDED.username,
            reason = EXCLUDED.reason,
            media_file_id = EXCLUDED.media_file_id,
            media_kind = EXCLUDED.media_kind,
            since = EXCLUDED.since
        """,
        (chat_id, user_id, nombre, username, motivo, media_file_id, media_kind,
         int(time.time())),
    )


def _afk_borrar(chat_id: int, user_id: int) -> None:
    db.execute("DELETE FROM afk WHERE chat_id = %s AND user_id = %s", (chat_id, user_id))


def _afk_lista(chat_id: int) -> List[Dict[str, Any]]:
    filas = db.fetchall("SELECT * FROM afk WHERE chat_id = %s", (chat_id,))
    return [dict(f) for f in filas]


def _afk_media_de(msg) -> Tuple[str, str]:
    """(file_id, tipo) del sticker/GIF/foto/vídeo al que se responde, o ("", "")."""
    r = getattr(msg, "reply_to_message", None)
    if not r:
        return "", ""
    if getattr(r, "sticker", None):
        return r.sticker.file_id, "sticker"
    if getattr(r, "animation", None):
        return r.animation.file_id, "animation"
    if getattr(r, "video", None):
        return r.video.file_id, "video"
    if getattr(r, "photo", None):
        return r.photo[-1].file_id, "photo"
    return "", ""


def _afk_nombre(user) -> str:
    return (
        " ".join(p for p in (user.first_name, getattr(user, "last_name", "")) if p)
        or user.username
        or str(user.id)
    )


def _afk_texto(nombre: str, motivo: str) -> str:
    lineas = [f"🌙 <b>{html.escape(nombre)}</b> ahora está <b>AFK</b> 💤"]
    if motivo:
        lineas.append(f"💬 <i>Motivo:</i> {html.escape(motivo)}")
    return "\n".join(lineas)


async def _afk_enviar(msg, texto: str, media_file_id: str, media_kind: str) -> None:
    """Manda el aviso; si hay «pantalla de ausencia», va con ella."""
    enviado_texto = False
    try:
        if media_file_id and media_kind in ("photo", "animation", "video"):
            enviar = {
                "photo": msg.reply_photo,
                "animation": msg.reply_animation,
                "video": msg.reply_video,
            }[media_kind]
            await enviar(media_file_id, caption=texto, parse_mode=ParseMode.HTML)
            return
        await msg.reply_text(texto, parse_mode=ParseMode.HTML)
        enviado_texto = True
        if media_file_id and media_kind == "sticker":
            await msg.reply_sticker(media_file_id)
    except Exception as exc:  # noqa: BLE001 — el aviso de texto nunca se pierde
        logger.warning("AFK: no pude enviar la pantalla de ausencia: %s", exc)
        if not enviado_texto:
            try:
                await msg.reply_text(texto, parse_mode=ParseMode.HTML)
            except Exception:  # noqa: BLE001
                pass


async def _afk_activar(msg, chat_id: int, user, nombre: str, motivo: str) -> None:
    """Pone (o refresca) el AFK de alguien y lo anuncia en el chat."""
    media_file_id, media_kind = _afk_media_de(msg)
    existente = _afk_get(chat_id, user.id)
    if existente:
        # Ya estaba AFK: se actualiza motivo/pantalla SIN reiniciar el contador.
        db.execute(
            "UPDATE afk SET reason = %s, media_file_id = %s, media_kind = %s "
            "WHERE chat_id = %s AND user_id = %s",
            (motivo,
             media_file_id or existente.get("media_file_id", ""),
             media_kind or existente.get("media_kind", ""),
             chat_id, user.id),
        )
        aviso = f"🌙 Sigues <b>AFK</b> 💤 — actualicé tus datos."
        if motivo:
            aviso += f"\n💬 <i>Motivo:</i> {html.escape(motivo)}"
        await msg.reply_text(aviso, parse_mode=ParseMode.HTML)
        return
    _afk_guardar(chat_id, user.id, nombre, user.username or "", motivo,
                 media_file_id, media_kind)
    await _afk_enviar(msg, _afk_texto(nombre, motivo), media_file_id, media_kind)


async def cmd_afk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/afk [motivo] — te marca como ausente (o /brb). Si respondes a un
    sticker/GIF/foto, se usa como pantalla de ausencia."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("⚠️ El AFK se usa <b>dentro del grupo</b>.",
                            parse_mode=ParseMode.HTML)
        return
    if getattr(user, "is_bot", False):
        return
    motivo = " ".join(context.args or []).strip()[:180]
    await _afk_activar(msg, chat.id, user, _afk_nombre(user), motivo)


async def _afk_anunciar_vuelta(msg, chat_id: int, user_id: int,
                               registro: Dict[str, Any]) -> None:
    """Celebra la vuelta del ausente con el tiempo que estuvo fuera."""
    nombre = registro.get("user_name") or str(user_id)
    desde = int(registro.get("since") or 0)
    dur = _afk_duracion(time.time() - desde) if desde else "un rato"
    motivo = (registro.get("reason") or "").strip()
    _afk_borrar(chat_id, user_id)
    lineas = [f"🎉 <b>{html.escape(nombre)}</b> volvió del AFK"]
    lineas.append(f"⏱️ Estuvo fuera <b>{dur}</b>")
    if motivo:
        lineas.append(f"💬 <i>Se fue por:</i> {html.escape(motivo)}")
    try:
        await msg.reply_text("\n".join(lineas), parse_mode=ParseMode.HTML)
    except Exception as exc:  # noqa: BLE001
        logger.warning("AFK: no pude anunciar la vuelta: %s", exc)


async def _afk_aviso_mencion(msg, chat_id: int) -> None:
    """Si buscan a un ausente (respuesta o @mención), se recuerda con su
    pantalla de ausencia."""
    ausentes = {int(r["user_id"]): r for r in _afk_lista(chat_id)}
    if not ausentes:
        return
    objetivos: Dict[int, Dict[str, Any]] = {}
    r = getattr(msg, "reply_to_message", None)
    if r and r.from_user and r.from_user.id in ausentes:
        objetivos[r.from_user.id] = ausentes[r.from_user.id]
    texto = (msg.text or msg.caption or "").lower()
    for uid, reg in ausentes.items():
        uname = (reg.get("username") or "").lstrip("@").lower()
        if uname and f"@{uname}" in texto:
            objetivos[uid] = reg
    for ent in list(msg.entities or []) + list(msg.caption_entities or []):
        mencionado = getattr(ent, "user", None)
        if getattr(ent, "type", "") == "text_mention" and mencionado:
            if mencionado.id in ausentes:
                objetivos[mencionado.id] = ausentes[mencionado.id]
    ahora = time.time()
    for uid, reg in list(objetivos.items())[:2]:
        clave = (chat_id, uid)
        if ahora - _afk_ping_cd.get(clave, 0.0) < AFK_PING_COOLDOWN:
            continue
        _afk_ping_cd[clave] = ahora
        nombre = reg.get("user_name") or str(uid)
        desde = int(reg.get("since") or 0)
        motivo = (reg.get("reason") or "").strip()
        lineas = [f"💤 <b>{html.escape(nombre)}</b> está <b>AFK</b>"]
        if desde:
            lineas.append(f"⏱️ Desde hace <b>{_afk_duracion(ahora - desde)}</b>")
        if motivo:
            lineas.append(f"💬 <i>Motivo:</i> {html.escape(motivo)}")
        await _afk_enviar(
            msg, "\n".join(lineas),
            reg.get("media_file_id") or "", reg.get("media_kind") or "",
        )


async def on_afk_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """AFK en piloto automático: atajo «brb», aviso de vuelta y avisos al
    que busca a un ausente. Va en su propio grupo de handlers (2) para no
    pisar a los filtros de texto ni a la IA."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if getattr(user, "is_bot", False):
        return
    texto = (msg.text or "").strip()
    # El comando /afk (o /brb) ya lo procesa su handler: aquí no se toca.
    if texto.startswith("/"):
        comando = texto.split()[0].split("@")[0].lstrip("/").lower()
        if comando in ("afk", "brb", "ausente"):
            return
    # 1) Atajo «brb [motivo]»: mismo efecto que /afk sin escribir comando.
    atajo = re.match(r"(?i)^brb\b[ \t:,-]*(.*)$", texto)
    if atajo:
        motivo = atajo.group(1).strip()[:180]
        await _afk_activar(msg, chat.id, user, _afk_nombre(user), motivo)
        return
    # 2) ¿Escribe alguien que estaba AFK? Pues ya volvió.
    registro = _afk_get(chat.id, user.id)
    if registro:
        await _afk_anunciar_vuelta(msg, chat.id, user.id, registro)
        return
    # 3) Alguien busca a un ausente (al responderle o mencionarlo).
    await _afk_aviso_mencion(msg, chat.id)


# ==============================================================================
# SOLICITUDES DE UNIÓN (aprobarlas o rechazarlas todas de una vez)
# ==============================================================================

# Pensado también para lotes enormes (decenas de miles). IMPORTANTE: estas
# acciones se hacen UNA A UNA y con pausa. Antes se lanzaban de golpe (25 a la
# vez) y Telegram contestaba con un «flood» que dejaba el lote muerto cinco
# minutos antes de aceptar nada: era el motivo de que /aceptar_todas tardara
# media vida en arrancar. Ahora empieza al momento y va avanzando.
# Mientras trabaja el bot solo mantiene UN aviso (con el progreso) y al final lo
# cambia por el resumen, para no llenar el grupo de mensajes.
JOIN_REQUEST_DELAY = 0.25        # pausa entre tandas (s); sube sola si hay flood
JOIN_REQUEST_CONCURRENCY = 5     # solicitudes en paralelo por tanda (seguro ante flood)
JOIN_REQUEST_MAX_ROWS = 1000     # registros comprobados como mucho en cada ejecución
JOIN_REQUEST_PROGRESS_EVERY = 50 # cada cuántas se refresca el aviso de «en curso»
JOIN_REQUEST_LOG_WINDOW = 60     # ventana para agrupar los avisos al canal de logs
JOIN_REQUEST_CLEAN_DAYS = 30     # días que se guardan las solicitudes ya resueltas

# Lote en curso por chat (evita dos /aceptar_todas a la vez), su progreso para
# /solicitudes y contadores para agrupar los avisos al canal de registros.
_join_batches: Dict[int, Any] = {}
# Reserva síncrona antes del primer await: concurrent_updates(24) permite que
# dos administradores (o dos comandos seguidos) intenten iniciar el mismo lote.
# Un set evita la ventana de carrera sin mantener locks por chat en memoria.
_join_batch_starting: set[int] = set()
_join_cancel: set[int] = set()
_join_progress: Dict[int, Dict[str, int]] = {}
_join_log_state: Dict[int, Dict[str, int]] = {}

# Sección de ayuda: qué comandos existen y quién puede usarlos.
JOIN_REQUESTS_HELP = (
    "🚪 <b>Solicitudes de unión</b>\n\n"
    "<b>Comandos (solo administradores):</b>\n"
    "• <code>/aceptar_todas</code> — acepta de una vez todas las solicitudes pendientes.\n"
    "• <code>/rechazar_todas</code> — rechaza de una vez todas las pendientes.\n\n"
    "ℹ️ <code>/solicitudes</code> abre esta tarjeta (la puede ver cualquiera; los "
    "admins además ven cuántas quedan y el estado del lote).\n\n"
    "🔑 <b>Requisito:</b> el bot debe ser administrador con el permiso "
    "<b>«Invitar usuarios mediante enlaces»</b>; si no lo tiene, Telegram no "
    "deja aprobar solicitudes.\n\n"
    "<i>El bot registra cada solicitud de unión que llega mientras está activo. "
    "Los comandos las resuelven todas en lote con un único mensaje: aviso al "
    "empezar (con el progreso) y resumen al terminar, para no llenar el grupo "
    "de spam.</i>"
)

# Avisos cuando al bot le falta el permiso para resolver solicitudes.
_SIN_PERMISO_SOLUCION = (
    "🔑 <b>No puedo aprobar solicitudes</b> porque me falta el permiso "
    "<b>«Invitar usuarios mediante enlaces»</b> en este grupo.\n\n"
    "👉 Solución: abre <i>Administradores → este bot → Invitar usuarios mediante "
    "enlaces</i> y actívalo. Después repite <code>/aceptar_todas</code>.\n"
    "ℹ️ Las solicitudes quedan <b>guardadas y pendientes</b>: no se pierde ninguna."
)
_SIN_ADMIN_SOLUCION = (
    "🔑 <b>No puedo aprobar solicitudes</b> porque no soy administrador del grupo.\n\n"
    "👉 Solución: añádeme como administrador con el permiso "
    "<b>«Invitar usuarios mediante enlaces»</b>. Después repite "
    "<code>/aceptar_todas</code>.\n"
    "ℹ️ Las solicitudes quedan <b>guardadas y pendientes</b>: no se pierde ninguna."
)


async def on_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Registra cada solicitud de unión para poder aprobarla luego en lote."""
    request = getattr(update, "chat_join_request", None)
    if not request or not request.chat or not request.from_user:
        return
    chat = request.chat
    user = request.from_user
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    name = (
        " ".join(p for p in (user.first_name, user.last_name) if p)
        or user.username
        or str(user.id)
    )
    # Si el usuario vuelve a pedir acceso, su solicitud vuelve a quedar pendiente.
    await asyncio.to_thread(
        db.execute,
        """
        INSERT INTO join_requests (chat_id, user_id, user_name, username, requested_at, status)
        VALUES (%s, %s, %s, %s, %s, 'pending')
        ON CONFLICT (chat_id, user_id) DO UPDATE SET
            user_name = EXCLUDED.user_name,
            username = EXCLUDED.username,
            requested_at = EXCLUDED.requested_at,
            status = 'pending'
        """,
        (chat.id, user.id, name, user.username or "", int(time.time())),
    )
    await asyncio.to_thread(remember_chat_title, chat.id, chat.title or "")
    logger.info("Solicitud de unión de %s (%s) en el chat %s", user.id, name, chat.id)

    # Aviso agrupado al canal de registros: como mucho uno por minuto y con el
    # total acumulado (con miles de solicitudes, un aviso por solicitud inunda).
    estado = _join_log_state.setdefault(chat.id, {"ultimo": 0, "pendientes": 0})
    estado["pendientes"] += 1
    ahora = int(time.time())
    if ahora - estado["ultimo"] >= JOIN_REQUEST_LOG_WINDOW:
        acumuladas = estado["pendientes"]
        estado["ultimo"] = ahora
        estado["pendientes"] = 0
        plural = "es" if acumuladas != 1 else ""
        await log_event(
            chat.id,
            f"🚪 <b>{acumuladas} solicitud{plural} de unión</b> pendiente{plural}. "
            "Apruébalas todas con <code>/aceptar_todas</code>.",
        )


async def _falta_permiso_invitar(bot, chat_id: int) -> str:
    """¿Puede el bot aprobar solicitudes? Si no, devuelve el aviso con la solución.

    Telegram solo deja aprobar/rechazar solicitudes de unión si el bot es
    administrador con el permiso «Invitar usuarios mediante enlaces». Si algo
    falla al comprobarlo se devuelve "" (se deja pasar y ya avisará el lote).
    """
    try:
        miembro = await bot.get_chat_member(chat_id, bot.id)
        estado = getattr(miembro, "status", "")
    except Exception as exc:  # noqa: BLE001 — la comprobación nunca bloquea
        bajo = str(exc).lower()
        if (
            "admin" in bajo
            or "not enough rights" in bajo
            or "forbidden" in bajo
            or "kicked" in bajo
            or "chat not found" in bajo
        ):
            return _SIN_ADMIN_SOLUCION
        return ""
    if estado in ("creator", "administrator"):
        if estado == "administrator" and getattr(miembro, "can_invite_users", None) is False:
            return _SIN_PERMISO_SOLUCION
        return ""
    return _SIN_ADMIN_SOLUCION


# Textos de error de Telegram que significan «el problema es del BOT / permisos»…
_ERRORES_PERMISO = (
    "not enough rights", "chat_admin_required", "chat admin required",
)
# …y estos significan «la cuenta del solicitante ya no existe / la solicitud
# caducó»: se descartan y el lote SIGUE con el resto.
_ERRORES_CUENTA = (
    "user_id_invalid",
    "user not found",
    "user_not_found",
    "user is deactivated",
    "user is deleted",
    "user deleted",
    "user_deleted",
    "peer_id_invalid",
    "query is too old",
    "query_id_invalid",
    "expired",
    "hide_requester_missing",
    "requester missing",
    "requester is missing",
    "invite_hash_expired",
    "request not found",
    "no join request",
    "user_not_participant",
    "user_privacy_restricted",
)


def _es_error_permiso(bajo: str) -> bool:
    return any(t in bajo for t in _ERRORES_PERMISO)


def _es_cuenta_muerta(bajo: str) -> bool:
    # Un problema del CHAT (no del solicitante) no significa que la solicitud
    # haya caducado: en ese caso no se debe descartar.
    if "chat not found" in bajo or "bot was kicked" in bajo:
        return False
    return any(t in bajo for t in _ERRORES_CUENTA)


async def _diagnostico_invitar(bot, chat_id: int) -> str:
    """Qué permisos tengo según Telegram, para que el resumen se explique solo."""
    try:
        miembro = await bot.get_chat_member(chat_id, bot.id)
    except Exception as exc:  # noqa: BLE001 — un fallo de diagnóstico no importa
        return f"ℹ️ No pude comprobar mis permisos: <i>{html.escape(str(exc)[:120])}</i>"
    etiqueta = {
        "creator": "creador del grupo", "administrator": "administrador",
        "member": "solo miembro", "left": "fuera del grupo",
        "kicked": "expulsado", "restricted": "restringido",
    }.get(getattr(miembro, "status", ""), "estado desconocido")
    invit = getattr(miembro, "can_invite_users", None)
    invit_txt = {True: "✅ activo", False: "❌ desactivado"}.get(
        invit, "❓ sin datos"
    )
    return (
        f"ℹ️ Según Telegram soy {etiqueta} y mi permiso «Invitar usuarios mediante "
        f"enlaces» está: {invit_txt}."
    )


async def _apply_join_request(bot, chat_id: int, user_id: int, approve: bool) -> str:
    """Resuelve UNA solicitud y devuelve su resultado.

    Devuelve: 'ok' · 'ya_estaba' · 'caducada' · 'sin_permiso:<detalle>' ·
    'flood:<segundos>' · 'error:<detalle>'. Nunca lanza: cada fallo se describe
    en el resultado.
    """
    accion = (
        bot.approve_chat_join_request if approve else bot.decline_chat_join_request
    )
    for intento in (1, 2):
        try:
            await accion(chat_id, user_id)
            return "ok"
        except RetryAfter as exc:
            # Telegram pide esperar (flood): se espera el tiempo REAL que pide.
            # Antes se recortaba a 60 s y los reintentos se agotaban sin
            # conseguir nada mientras el aviso seguía corriendo.
            espera = float(getattr(exc, "retry_after", 5) or 5)
            if intento >= 2:
                return f"flood:{int(espera)}"
            await asyncio.sleep(min(espera + 1.0, 300.0))
        except BadRequest as exc:
            # Ojo: Telegram devuelve códigos (USER_ALREADY_PARTICIPANT…) pero
            # python-telegram-bot puede "prettificarlos"; se compara en
            # minúsculas contemplando ambas formas.
            bajo = str(exc).lower()
            if (
                "already_participant" in bajo
                or "already participant" in bajo
                or "already a member" in bajo
                or "already member" in bajo
            ):
                return "ya_estaba"  # ya entró por otra vía
            if _es_error_permiso(bajo):
                return f"sin_permiso:{exc}"
            if _es_cuenta_muerta(bajo):
                return "caducada"  # cuenta borrada o solicitud ya inexistente
            return f"error:{exc}"   # fallo SOLO de esta solicitud: no mata el lote
        except Forbidden as exc:
            # Ojo: un Forbidden NO siempre es falta de permiso del BOT. Muchas
            # veces es la cuenta del solicitante la que ya no existe (borrada o
            # baneada por Telegram), algo muy común en oleadas de spam. Antes
            # todo Forbidden abortaba el lote entero diciendo «sin permiso» y
            # por eso /aceptar_todas fallaba con los permisos bien puestos.
            bajo = str(exc).lower()
            if _es_error_permiso(bajo) or (
                "bot" in bajo and ("kicked" in bajo or "not a member" in bajo)
            ):
                return f"sin_permiso:{exc}"
            if _es_cuenta_muerta(bajo):
                return "caducada"
            return f"error:{exc}"
        except TelegramError as exc:
            return f"error:{exc}"
        except Exception as exc:  # noqa: BLE001 — una solicitud rara no mata el lote
            return f"error:{exc}"
    return "error: sin resultado"


def _join_cancel_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Cancelar lote", callback_data=f"jrcancel:{chat_id}")]]
    )


async def _aviso_progreso(
    ack, gerundio: str, hechas: int, por_lote: int, total: int, chat_id: int
) -> None:
    """Refresca el aviso de «en curso» para que se vea que el lote avanza."""
    extra = f" (de {total} pendientes)" if total > por_lote else ""
    try:
        await ack.edit_text(
            f"⏳ Sigo {gerundio} las solicitudes de unión… "
            f"<b>{hechas}/{por_lote}</b> comprobadas{extra}.",
            parse_mode=ParseMode.HTML,
            reply_markup=_join_cancel_keyboard(chat_id),
        )
    except Exception:  # noqa: BLE001 — el aviso de progreso es opcional
        pass


async def on_join_batch_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback del botón 'Cancelar lote' para detener /aceptar_todas o /rechazar_todas."""
    query = update.callback_query
    if not query or not query.data:
        return
    if not await is_user_admin(update, context):
        await query.answer("Solo los administradores pueden cancelar el lote.", show_alert=True)
        return
    try:
        chat_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return
    tarea = _join_batches.get(chat_id)
    if tarea is None or tarea.done():
        await query.answer("No hay ningún lote en curso.")
        return
    _join_cancel.add(chat_id)
    await query.answer("Cancelando lote… Se guardará el progreso actual.")


async def _process_join_requests(
    chat, bot, rows: List[Dict[str, Any]], approve: bool, msg, ack=None,
    total_pending: Optional[int] = None,
) -> None:
    """Resuelve las solicitudes una a una y deja el resumen al final.

    Van de la más antigua a la más reciente para que ninguna solicitud quede
    postergada indefinidamente. Se carga como máximo un lote de 250 registros
    y se aplica una pausa entre llamadas para respetar los límites de Telegram.

    Las solicitudes que Telegram dice que ya no existen se marcan como
    caducadas: así se aceptan las que de verdad hay y el recuento de
    /solicitudes se queda limpio (antes se quedaban contadas para siempre).
    """
    total = max(len(rows), int(total_pending or 0))
    estado = "approved" if approve else "declined"
    verbo = "aprobar" if approve else "rechazar"
    gerundio = "aprobando" if approve else "rechazando"
    cmd_nombre = "/aceptar_todas" if approve else "/rechazar_todas"
    ok = 0
    ya_dentro = 0
    caducadas = 0
    fallos: List[str] = []
    detalles: List[str] = []      # motivos reales de Telegram (para el resumen)
    seguidos_permiso = 0          # permiso fallando SEGUIDO → sí es sistemático
    motivo_permiso = ""
    abortado = ""
    flood = ""
    cancelado = False
    revisadas = 0
    inicio = time.time()
    progreso = _join_progress.setdefault(chat.id, {"total": total, "hechas": 0})
    progreso["total"] = total
    progreso["hechas"] = 0

    async def _marcar(resueltas: List[Tuple[int, str]]) -> None:
        # Una consulta por estado y tanda: con 20.000 filas no se puede hacer
        # commit solicitud a solicitud. Un fallo de BD no debe cortar el lote:
        # lo importante es aprobar y avisar; se registra y se sigue.
        grupos: Dict[str, List[int]] = {}
        for user_id, status in resueltas:
            grupos.setdefault(status, []).append(user_id)
        for status, user_ids in grupos.items():
            marcas = ",".join("%s" for _ in user_ids)
            try:
                await asyncio.to_thread(
                    db.execute,
                    f"UPDATE join_requests SET status = %s "
                    f"WHERE chat_id = %s AND user_id IN ({marcas})",
                    (status, chat.id, *user_ids),
                )
            except Exception as exc:  # noqa: BLE001 — el aviso no se debe perder
                logger.warning(
                    "No pude marcar %s solicitudes de %s como %s: %s",
                    len(user_ids), chat.id, status, exc,
                )

    error_lote = ""
    resueltas: List[Tuple[int, str]] = []
    pausa = JOIN_REQUEST_DELAY
    concurrencia = JOIN_REQUEST_CONCURRENCY
    por_lote = min(len(rows), JOIN_REQUEST_MAX_ROWS)
    ultimo_progreso = 0
    idx = 0
    try:
        while idx < por_lote:
            if chat.id in _join_cancel:
                cancelado = True
                break
            tanda = rows[idx : min(idx + concurrencia, por_lote)]
            idx += len(tanda)
            resultados = await asyncio.gather(
                *[
                    _apply_join_request(bot, chat.id, row["user_id"], approve)
                    for row in tanda
                ],
                return_exceptions=False,
            )
            cortar = False
            for row, resultado in zip(tanda, resultados):
                revisadas += 1
                user_id = row["user_id"]
                name = html.escape(str(row.get("user_name") or user_id))
                if resultado == "ok":
                    ok += 1
                    seguidos_permiso = 0
                    resueltas.append((user_id, estado))
                elif resultado == "ya_estaba":
                    ya_dentro += 1
                    seguidos_permiso = 0
                    resueltas.append((user_id, "approved"))
                elif resultado == "caducada":
                    # La solicitud ya no existe: se descarta y se saca del recuento
                    # para que /solicitudes deje de contarla.
                    caducadas += 1
                    seguidos_permiso = 0
                    resueltas.append((user_id, "stale"))
                elif resultado.startswith("sin_permiso"):
                    # Problema del BOT (permisos), no de esta solicitud: queda
                    # pendiente. Solo se corta el lote si es sistemático (varias
                    # seguidas); si es un caso suelto, se salta y se sigue.
                    seguidos_permiso += 1
                    motivo_permiso = resultado.split(":", 1)[1]
                elif resultado.startswith("flood:"):
                    # Telegram está limitando las acciones: bajamos velocidad y
                    # guardamos lo resuelto hasta aquí para continuar seguro.
                    concurrencia = 1
                    pausa = min(pausa * 2.0, 3.0)
                    flood = resultado.split(":", 1)[1]
                    cortar = True
                    break
                else:
                    seguidos_permiso = 0
                    fallos.append(name)
                    detalle = resultado.split(":", 1)[1] if ":" in resultado else resultado
                    if len(detalles) < 3 and detalle not in detalles:
                        detalles.append(detalle)
                    logger.warning(
                        "No pude %s la solicitud de %s en %s: %s",
                        verbo, user_id, chat.id, resultado,
                    )
                if seguidos_permiso >= 3:  # sistemático: seguir solo gastaría llamadas
                    abortado = motivo_permiso
                    cortar = True
                    break
            if len(resueltas) >= 25:  # menos commits hacia Supabase/PostgreSQL
                await _marcar(resueltas)
                resueltas = []
            progreso["hechas"] = revisadas
            if cortar:
                break
            if (
                ack is not None
                and revisadas - ultimo_progreso >= JOIN_REQUEST_PROGRESS_EVERY
                and revisadas < por_lote
            ):
                ultimo_progreso = revisadas
                await _aviso_progreso(ack, gerundio, revisadas, por_lote, total, chat.id)
            if idx < por_lote:
                await asyncio.sleep(pausa)
    except Exception as exc:  # noqa: BLE001 — el resumen se manda SIEMPRE
        error_lote = str(exc) or type(exc).__name__
        logger.exception("Lote de solicitudes de %s interrumpido: %s", chat.id, exc)
    if resueltas:
        await _marcar(resueltas)

    icono = "✅" if approve else "👢"
    # Resumen del lote en un solo mensaje: cuántas se resolvieron y por qué no
    # el resto, con el motivo REAL de Telegram (no etiquetas genéricas).
    lineas = [
        f"{icono} Se {'aceptaron' if approve else 'rechazaron'} {ok} solicitudes de unión"
    ]
    if ya_dentro:
        lineas.append(f"ℹ️ {ya_dentro} ya estaban dentro del grupo.")
    if caducadas:
        lineas.append(
            f"🗑️ {caducadas} ya no existían (cuentas borradas o solicitudes "
            "caducadas): descartadas y fuera del recuento."
        )
    sin_resolver = revisadas - ok - ya_dentro - caducadas
    if sin_resolver > 0:
        lineas.append(
            f"⚠️ No se pudieron {'aceptar' if approve else 'rechazar'} "
            f"{sin_resolver} (quedan pendientes)."
        )
    if fallos:
        lineas.append(
            f"❌ {len(fallos)} fallaron por otros motivos (quedan pendientes)."
        )
    if detalles:
        det_txt = " · ".join(html.escape(d[:160]) for d in detalles)
        lineas.append(f"<i>Detalle: {det_txt}</i>")
    if cancelado:
        lineas.append(
            f"🛑 <b>Lote cancelado</b> por un administrador tras comprobar "
            f"{revisadas} de {total}. Lo pendiente queda <b>guardado</b>."
        )
    if flood:
        lineas.append(
            f"⏸️ <b>Telegram está limitando las acciones</b> ahora mismo (pide "
            f"esperar {flood}s). He comprobado {revisadas} de {total}; repite "
            f"<code>{cmd_nombre}</code> en unos minutos y sigue solo. "
            "Lo pendiente queda <b>guardado</b>."
        )
    if abortado:
        lineas.append(
            "🔑 <b>Se detuvo el lote</b>: Telegram rechaza las aprobaciones por un "
            "problema de permisos.\n"
            "👉 Comprueba que sigo siendo administrador con "
            f"<b>«Invitar usuarios mediante enlaces»</b> y repite "
            f"<code>{cmd_nombre}</code>; lo pendiente queda <b>guardado</b>."
        )
        lineas.append(f"<i>Detalle de Telegram: {html.escape(abortado[:180])}</i>")
        diag = await _diagnostico_invitar(bot, chat.id)
        if diag:
            lineas.append(diag)
    if revisadas < total and not cancelado:
        lineas.append(
            f"ℹ️ He comprobado {revisadas} de {total} registros. Repite "
            f"<code>{cmd_nombre}</code> para seguir con el resto "
            "(empieza por los más antiguos y descarta los que ya no existan)."
        )
    if error_lote:
        lineas.append(f"⚠️ El lote se interrumpió: <i>{html.escape(error_lote[:120])}</i>")
    # El aviso de «en curso» se convierte en el resumen (un solo mensaje para
    # todo el lote); si la edición falla, se manda con reintentos y respaldos.
    resumen = "\n".join(lineas)[:4000]
    entregado = False
    if ack is not None:
        try:
            await ack.edit_text(resumen, parse_mode=ParseMode.HTML)
            entregado = True
        except Exception:  # noqa: BLE001
            entregado = False
    if not entregado:
        await safe_reply_html(msg, resumen, chat=chat, bot=bot)
    logger.info(
        "Lote de solicitudes en %s (%s): %s ok, %s ya dentro, %s caducadas, "
        "%s fallos · %s/%s comprobadas en %.0fs",
        chat.id, verbo, ok, ya_dentro, caducadas, len(fallos),
        revisadas, total, time.time() - inicio,
    )


async def _start_join_batch(
    update: Update, context: ContextTypes.DEFAULT_TYPE, approve: bool
) -> Optional[Any]:
    """Valida la petición y lanza el lote en segundo plano (devuelve la tarea)."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return None
    if chat.type == ChatType.PRIVATE:
        await reply_html(
            msg,
            "⚠️ Este comando se usa <b>dentro del grupo</b>, no en el privado.",
        )
        return None

    # IMPORTANTE: esta reserva ocurre ANTES del primer await. Con 24 updates
    # concurrentes, comprobar solo _join_batches no basta: dos ejecuciones
    # podrían pasar la comprobación mientras ambas esperan a la base de datos.
    if chat.id in _join_batch_starting:
        await reply_html(
            msg,
            "⏳ Ya estoy preparando un lote de solicitudes en este grupo. "
            "Espera un momento y consulta <code>/solicitudes</code>.",
        )
        return None

    tarea = _join_batches.get(chat.id)
    if tarea is not None and not tarea.done():
        await reply_html(
            msg,
            "⏳ Ya hay un lote de solicitudes en curso en este grupo. "
            "Mira cómo va con <code>/solicitudes</code>.",
        )
        return None

    _join_batch_starting.add(chat.id)
    try:
        # Las solicitudes ya resueltas se guardan un tiempo por si acaso y luego
        # se limpian. Las consultas a la BD van por un hilo aparte para no bloquear
        # el event loop ni retrasar otros comandos.
        await asyncio.to_thread(
            db.execute,
            "DELETE FROM join_requests WHERE status != 'pending' AND requested_at < %s",
            (int(time.time()) - JOIN_REQUEST_CLEAN_DAYS * 24 * 3600,),
        )
        pendientes_row = await asyncio.to_thread(
            db.fetchone,
            "SELECT COUNT(*) AS n FROM join_requests "
            "WHERE chat_id = %s AND status = 'pending'",
            (chat.id,),
        )
        total_pending = int((pendientes_row or {}).get("n") or 0)
        rows = await asyncio.to_thread(
            db.fetchall,
            "SELECT user_id, user_name FROM join_requests "
            "WHERE chat_id = %s AND status = 'pending' "
            "ORDER BY requested_at ASC, user_id ASC LIMIT %s",
            (chat.id, JOIN_REQUEST_MAX_ROWS),
        )
        if not rows:
            await reply_html(
                msg,
                "ℹ️ No hay solicitudes de unión registradas como pendientes en este grupo.\n\n"
                "<i>Ten en cuenta que Telegram no permite consultar solicitudes enviadas "
                "antes de que el bot estuviera en el grupo (o mientras estuvo apagado). "
                "Verifica además que el bot tenga el permiso "
                "<b>«Invitar usuarios mediante enlaces»</b>.</i>",
            )
            return None

        # Antes de lanzar el lote: sin el permiso «Invitar usuarios mediante
        # enlaces» Telegram rechaza TODAS las aprobaciones, así se avisa ya mismo.
        aviso = await _falta_permiso_invitar(context.bot, chat.id)
        if aviso:
            await reply_html(msg, aviso)
            return None

        # Un único aviso se actualiza con el progreso y luego con el resumen.
        ack = None
        texto_ack = (
            "⏳ <b>Procesando las solicitudes de unión…</b>\n"
            f"<i>Empiezo ya mismo: revisaré hasta {len(rows)} de "
            f"{total_pending} solicitudes, empezando por las más antiguas. "
            "Te aviso aquí mismo con el resumen.</i>"
        )
        try:
            ack = await context.bot.send_message(
                chat_id=msg.chat_id,
                text=texto_ack,
                parse_mode=ParseMode.HTML,
                reply_parameters=ReplyParameters(
                    message_id=msg.message_id, allow_sending_without_reply=True
                ),
                reply_markup=_join_cancel_keyboard(chat.id),
                rate_limit_args="urgente",
            )
        except Exception:  # noqa: BLE001 — el lote no depende del aviso
            try:
                ack = await msg.reply_text(
                    texto_ack,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_join_cancel_keyboard(chat.id),
                )
            except Exception:  # noqa: BLE001
                ack = None

        progreso = _join_progress.setdefault(
            chat.id, {"total": total_pending, "hechas": 0}
        )
        progreso["total"] = total_pending
        progreso["hechas"] = 0
        tarea = asyncio.create_task(
            _process_join_requests(
                chat, context.bot, rows, approve, msg, ack=ack,
                total_pending=total_pending,
            )
        )
        _join_batches[chat.id] = tarea

        def _limpiar(t: Any, cid: int = chat.id) -> None:
            if _join_batches.get(cid) is t:
                _join_batches.pop(cid, None)
            _join_progress.pop(cid, None)
            _join_cancel.discard(cid)
            if not t.cancelled() and t.exception() is not None:
                logger.error("El lote de solicitudes de %s falló: %s", cid, t.exception())

        tarea.add_done_callback(_limpiar)
        return tarea
    finally:
        # Se libera después de registrar la tarea o de abandonar por cualquier
        # motivo; así nunca queda el grupo bloqueado tras un error de Telegram/BD.
        _join_batch_starting.discard(chat.id)


async def cmd_join_requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/solicitudes — sección de comandos de solicitudes de unión.

    Cualquiera puede ver la sección; los administradores además ven cuántas
    solicitudes quedan pendientes y el estado del lote en curso.
    """
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    partes = [JOIN_REQUESTS_HELP]
    if chat.type != ChatType.PRIVATE:
        en_curso = _join_progress.get(chat.id)
        tarea = _join_batches.get(chat.id)
        trabajando = tarea is not None and not tarea.done()
        if await is_user_admin(update, context):
            pendientes = await asyncio.to_thread(
                db.fetchone,
                "SELECT COUNT(*) AS n FROM join_requests "
                "WHERE chat_id = %s AND status = 'pending'",
                (chat.id,),
            )
            n = int((pendientes or {}).get("n") or 0)
            que = "solicitud pendiente" if n == 1 else "solicitudes pendientes"
            partes.append(f"\n\n📊 <b>Estado en este grupo:</b> <b>{n}</b> {que}.")
            if n:
                partes.append(
                    "\nℹ️ <i>Telegram no deja listarlas, así que este recuento son las "
                    "que el bot ha visto y todavía no ha resuelto: puede haber alguna "
                    "caducada o que se haya aprobado a mano. "
                    "<code>/aceptar_todas</code> las comprueba todas, acepta las que "
                    "existan y descarta las demás, y el recuento se queda limpio.</i>"
                )
            if trabajando and en_curso:
                partes.append(
                    f"\n⏳ Lote en curso: <b>{en_curso['hechas']}/{en_curso['total']}</b> "
                    "procesadas."
                )
        elif trabajando:
            partes.append("\n\n⏳ Hay un lote de solicitudes en curso en este grupo.")
    await reply_html(msg, "".join(partes))


@admin_only
async def cmd_accept_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/aceptar_todas — acepta de una vez todas las solicitudes de unión pendientes."""
    await _start_join_batch(update, context, approve=True)


@admin_only
async def cmd_decline_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/rechazar_todas — rechaza de una vez todas las solicitudes de unión pendientes."""
    await _start_join_batch(update, context, approve=False)


def get_bot_config(key: str, default: str = "") -> str:
    row = db.fetchone("SELECT value FROM bot_config WHERE key = %s", (key,))
    if not row:
        return default
    return (row.get("value") if row.get("value") is not None else default) or default


def set_bot_config(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO bot_config (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, value),
    )


@admin_only
async def cmd_feedback_destino(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fija el tema (topic) del grupo de soporte al que llegan los reportes."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        await msg.reply_text(
            "Usa este comando dentro del grupo de soporte, en el tema (topic) "
            "<b>Feedback / Devs</b> donde quieres recibir los reportes."
        )
        return
    thread = getattr(msg, "message_thread_id", None)
    if msg.reply_to_message is not None:
        thread = getattr(msg.reply_to_message, "message_thread_id", thread)
    set_bot_config("feedback_chat", str(chat.id))
    set_bot_config("feedback_topic", str(thread) if thread else "")
    extra = f" y al tema <b>#{thread}</b>" if thread else " (sin tema)"
    await reply_html(
        msg,
        f"📨 Listo: los reportes de feedback llegarán a este chat{extra}.\n"
        "Cuando llegue uno se avisará a los desarrolladores con un 🔔.",
    )
    await log_event(chat.id, f"📨 Feedback destino fijado: {chat.id} tema {thread}.")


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
    # Aviso: 🔔 mención a los desarrolladores para que Telegram les notifique.
    mencion = "".join(f'<a href="tg://user?id={sid}">🔔</a>' for sid in SUDO_USERS)
    if mencion:
        resumen += f"\n\n{mencion}"
    # Destino: el tema «Feedback / Devs» (se fija con /feedback_destino) o FEEDBACK_CHAT.
    dest_chat = get_bot_config("feedback_chat") or (FEEDBACK_CHAT or "")
    dest_topic = get_bot_config("feedback_topic") or ""
    enviados = 0
    if dest_chat:
        try:
            cid = int(dest_chat) if str(dest_chat).lstrip("-").isdigit() else dest_chat
            kw = {
                "chat_id": cid, "text": resumen,
                "parse_mode": ParseMode.HTML, "disable_web_page_preview": True,
            }
            if str(dest_topic).isdigit():
                kw["message_thread_id"] = int(dest_topic)
            await context.bot.send_message(**kw)
            enviados += 1
        except TelegramError:
            pass
    if not enviados:
        # Sin destino configurado: se avisa por privado a los desarrolladores.
        for destino in SUDO_USERS:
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


_membership_cache: Dict[int, Tuple[bool, float]] = {}
_bot_id_cache: Optional[int] = None
MEMBERSHIP_TTL = 900  # segundos que se recuerda si el bot sigue en un grupo


async def _bot_sigue_en(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    """True si el bot todavía es miembro del grupo (para filtrar /grupos).

    Se comprueba con get_chat_member y se cachea un rato para no martillear la
    API. Si Telegram dice "chat not found" / "user not found" o el bot ya fue
    expulsado (left/kicked), se considera que ya no está.
    """
    global _bot_id_cache
    ahora = time.time()
    cached = _membership_cache.get(chat_id)
    if cached is not None and ahora - cached[1] < MEMBERSHIP_TTL:
        return cached[0]
    ok = False
    try:
        if _bot_id_cache is None:
            _bot_id_cache = int((await context.bot.get_me()).id)
        member = await context.bot.get_chat_member(chat_id, _bot_id_cache)
        estado = getattr(member, "status", "") or ""
        ok = estado not in ("left", "kicked")
    except Exception:  # noqa: BLE001 — sin acceso significa que ya no está
        ok = False
    _membership_cache[chat_id] = (ok, ahora)
    return ok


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
        # Saltar los grupos donde el bot ya no está (kicked/left/chat not found):
        # así /grupos solo muestra los que de verdad lo usan.
        if not await _bot_sigue_en(context, chat_id):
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
    """/broadcast [texto] — anuncio a todos los grupos (con rate limit)."""
    msg = update.effective_message
    if not msg:
        return
    texto = _template_text(msg).strip()
    if not texto:
        await reply_html(
            msg, "📣 Uso: <code>/broadcast [texto]</code> — se envía a todos los grupos del bot."
        )
        return
    rows = db.fetchall(
        "SELECT chat_id FROM chat_settings WHERE chat_id < 0 OR title != ''"
    )
    chat_ids = []
    seen = set()
    for row in rows:
        try:
            cid = int(row["chat_id"])
        except (TypeError, ValueError):
            continue
        if cid >= 0 or cid in seen:
            continue
        seen.add(cid)
        chat_ids.append(cid)
    total = len(chat_ids)
    if total == 0:
        await reply_html(msg, "📣 No hay grupos registrados para enviar el anuncio.")
        return
    await reply_html(
        msg,
        f"📣 Enviando anuncio a <b>{total}</b> grupos… Te aviso al terminar.",
    )
    ok = fallo = 0
    for i, chat_id in enumerate(chat_ids):
        try:
            await context.bot.send_message(chat_id, texto)
            ok += 1
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 1) or 1) + 0.5)
            try:
                await context.bot.send_message(chat_id, texto)
                ok += 1
            except TelegramError:
                fallo += 1
        except TelegramError:
            fallo += 1
        await asyncio.sleep(0.05)
        if (i + 1) % 50 == 0:
            await asyncio.sleep(1.0)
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
    noche = (settings.get("nightmode_start") or "").strip()
    if noche and (settings.get("nightmode_end") or "").strip():
        estado_noche = (
            "activo" if int(settings.get("nightmode_enabled") or 0) else "apagado"
        )
        noche = f"{noche} → {settings.get('nightmode_end')} ({estado_noche})"
    else:
        noche = "desactivado"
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
                InlineKeyboardButton("🏆 Ranking", callback_data=f"ca:{chat_id}:stats"),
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
            rows, total, titulo = _ranking_rows(chat_id, "semana")
            await query.message.reply_text(
                _ranking_caption(rows, total, titulo),
                parse_mode=ParseMode.HTML,
                reply_markup=_ranking_keyboard("semana"),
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
    except Exception:  # noqa: BLE001 — una etiqueta nunca debe romper el flujo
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


# ------------------------------ Matrimonios --------------------------------
# Parejas globales (da igual el grupo): propuesta con botones, boda con GIF
# de celebración, tarjeta de relación y divorcio.

PROPOSAL_TTL = 24 * 3600  # la propuesta de matrimonio caduca a las 24 h
PROPOSAL_COOLDOWN = 5 * 60  # sin spamear propuestas
_last_proposal: Dict[int, float] = {}


def _mar_pair(a: int, b: int) -> Tuple[int, int]:
    return (min(a, b), max(a, b))


def _mar_get(user_id: int) -> Optional[Dict[str, Any]]:
    """Matrimonio del usuario (global), si está casado/a."""
    return db.fetchone(
        "SELECT * FROM marriages WHERE user_a = %s OR user_b = %s",
        (user_id, user_id),
    )


def _mar_partner(row: Dict[str, Any], user_id: int) -> int:
    return int(row["user_b"] if int(row["user_a"]) == user_id else row["user_a"])


def _mar_counters(user_id: int) -> Tuple[int, int]:
    row = db.fetchone(
        "SELECT marriages, divorces FROM marriage_counters WHERE user_id = %s",
        (user_id,),
    )
    return (int(row["marriages"]), int(row["divorces"])) if row else (0, 0)


def _mar_bump(user_id: int, campo: str) -> None:
    """Suma 1 a un contador de bodas/divorcios.

    Mejor esfuerzo: NUNCA propaga errores (un contador no debe romper una boda
    ni un divorcio) y repara la tabla si faltara en una BD antigua.
    """
    if campo not in ("marriages", "divorces"):
        return
    sql = (
        f"INSERT INTO marriage_counters (user_id, {campo}) VALUES (%s, 1) "
        f"ON CONFLICT (user_id) DO UPDATE SET {campo} = {campo} + 1"
    )
    for intento in (1, 2):
        try:
            db.execute(sql, (user_id,))
            return
        except Exception as exc:  # noqa: BLE001 — los contadores jamás deben notarse
            logger.warning(
                "No pude sumar %s de %s (intento %s/2): %s",
                campo,
                user_id,
                intento,
                exc,
            )
            if intento == 1:
                # Auto-reparación: en BDs antiguas puede faltar la tabla/columnas.
                try:
                    int_type = "BIGINT" if getattr(db, "use_pg", False) else "INTEGER"
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS marriage_counters ("
                        f"user_id {int_type} PRIMARY KEY, "
                        "marriages INTEGER DEFAULT 0, divorces INTEGER DEFAULT 0)"
                    )
                    db.ensure_column(
                        "marriage_counters", "marriages INTEGER DEFAULT 0"
                    )
                    db.ensure_column(
                        "marriage_counters", "divorces INTEGER DEFAULT 0"
                    )
                except Exception as exc2:  # noqa: BLE001
                    logger.warning("No pude reparar marriage_counters: %s", exc2)


def _mar_proposal(proposer: int, target: int) -> Optional[Dict[str, Any]]:
    return db.fetchone(
        "SELECT * FROM marriage_proposals WHERE proposer = %s AND target = %s",
        (proposer, target),
    )


def _mar_clean_proposals() -> None:
    """Borra propuestas con más de 24 h."""
    db.execute(
        "DELETE FROM marriage_proposals WHERE created_at < %s",
        (int(time.time()) - PROPOSAL_TTL,),
    )


def _mar_row(label: str, valor: str) -> str:
    return f"│ » <b>{label}</b>{' ' * max(1, 13 - len(label))}{valor}"


def _mar_days(married_at: int) -> int:
    return max(1, (int(time.time()) - int(married_at or 0)) // 86400 + 1)


async def _mar_marriage_create(a: int, b: int, chat_id: int = 0, chat_title: str = "") -> None:
    """Crea el matrimonio (global).

    Solo la fila del matrimonio es imprescindible (con reintentos por si la
    BD parpadea). Los contadores y la limpieza de propuestas son extras:
    si fallan, se avisa en el log pero NUNCA deben tumbarse la boda.
    """
    x, y = _mar_pair(a, b)
    ultimo: Optional[Exception] = None
    for intento in range(1, 4):
        try:
            db.execute(
                "INSERT INTO marriages (user_a, user_b, married_at, married_in, married_in_title) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (user_a, user_b) DO NOTHING",
                (x, y, int(time.time()), int(chat_id or 0), (chat_title or "")[:128]),
            )
            ultimo = None
            break
        except Exception as exc:  # noqa: BLE001
            ultimo = exc
            logger.warning(
                "No pude registrar el matrimonio %s/%s (intento %s/3): %s",
                a,
                b,
                intento,
                exc,
            )
            await asyncio.sleep(0.5 * intento)
    if ultimo is not None:
        raise ultimo
    for uid in (x, y):
        try:
            _mar_bump(uid, "marriages")
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude sumar el contador de bodas de %s: %s", uid, exc)
    try:
        db.execute(
            "DELETE FROM marriage_proposals WHERE "
            "(proposer = %s AND target = %s) OR (proposer = %s AND target = %s)",
            (a, b, b, a),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude limpiar las propuestas %s/%s: %s", a, b, exc)


def _mar_wedding_place(row: Dict[str, Any]) -> str:
    """Nombre del grupo donde se casaron (vacío si no se guardó)."""
    titulo = str(row.get("married_in_title") or "").strip()
    return titulo


def _mar_divorce(a: int, b: int) -> None:
    x, y = _mar_pair(a, b)
    db.execute("DELETE FROM marriages WHERE user_a = %s AND user_b = %s", (x, y))
    # Los contadores son opcionales: nunca deben tumbarse el divorcio.
    for uid in (x, y):
        try:
            _mar_bump(uid, "divorces")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "No pude sumar el contador de divorcios de %s: %s", uid, exc
            )


async def _mar_wedding_gif(msg, caption: str = "") -> None:
    """GIF de celebración (anime) al aceptar el matrimonio.

    Siempre deja algo visible en el chat: el GIF con su pie de foto o, como
    mínimo, el mensaje de felicitación.
    """
    caption = caption or "💍💖 <b>¡Felicidades a los novios!</b> 💖💍"
    gif_path = (WEDDING_GIF_PATH or "").strip()
    if gif_path and not os.path.exists(gif_path):
        # Importante: si el GIF configurado no está, se dice en el log (antes
        # se caía en silencio al mensaje de solo texto y parecía un bug).
        logger.warning("El GIF de boda configurado no existe: %s", gif_path)
        gif_path = ""
    if gif_path:
        for cap, parse in ((caption, ParseMode.HTML), (caption, None)):
            try:
                with open(gif_path, "rb") as gif_file:
                    await msg.reply_animation(
                        animation=gif_file, caption=cap, parse_mode=parse
                    )
                return
            except BadRequest:
                continue
            except (TelegramError, OSError) as exc:
                logger.warning("No pude enviar el GIF de boda %s: %s", gif_path, exc)
                break
    try:
        await reply_html(msg, caption)
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude enviar el mensaje de boda: %s", exc)


async def _mar_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """(id, nombre) de la otra persona: respuesta, @usuario o ID."""
    msg = update.effective_message
    args = context.args or []
    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return u.id, (u.first_name or u.username or str(u.id))
    if args:
        ref = args[0]
        try:
            u = await context.bot.get_chat(
                int(ref) if ref.lstrip("-").isdigit() else ref.lstrip("@")
            )
            return u.id, (u.first_name or u.username or str(u.id))
        except (TelegramError, ValueError):
            return None, ""
    return None, ""


async def cmd_casar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/casar — propone matrimonio; la otra persona acepta con botones."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or chat.type == ChatType.PRIVATE or not user:
        return
    _mar_clean_proposals()
    target_id, target_name = await _mar_target(update, context)
    if target_id is None:
        await reply_html(
            msg,
            "💍 Usa <code>/casar</code> respondiendo al mensaje de alguien o "
            "<code>/casar @usuario</code>.",
        )
        return
    if target_id == user.id:
        await msg.reply_text("🙃 El amor propio está bien, pero cásate con alguien más.")
        return
    if target_id == context.bot.id:
        await msg.reply_text("🤖 Yo ya estoy casada con mi trabajo 💍📊")
        return
    mia = _mar_get(user.id)
    if mia:
        pareja_id = _mar_partner(mia, user.id)
        if pareja_id == target_id:
            # /casar con quien ya es tu pareja: se celebra, no se regaña.
            await reply_html(
                msg,
                "💍 ¡Ya estáis casados! 💖 Usa <code>/relacion</code> para ver "
                "vuestra tarjeta.",
            )
            return
        otro = await _user_label(context.bot, pareja_id)
        await reply_html(
            msg,
            f"💍 Ya estás casado/a con {otro}. Usa <code>/divorciar</code> si es en serio 😅",
        )
        return
    suya = _mar_get(target_id)
    if suya:
        otro = await _user_label(context.bot, _mar_partner(suya, target_id))
        await reply_html(
            msg, f"💔 {html.escape(target_name)} ya está casado/a con {otro}."
        )
        return
    # Si la otra persona ya te había propuesto, ¡es boda directa!
    if _mar_proposal(target_id, user.id):
        try:
            await _mar_marriage_create(user.id, target_id, chat.id, chat.title or "")
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "No pude registrar el matrimonio %s/%s: %s", user.id, target_id, exc
            )
            await reply_html(
                msg,
                "💔 Hubo un error guardando el matrimonio en la base de datos. "
                "Volved a intentarlo.",
            )
            return
        a = await _user_label(context.bot, user.id)
        b = await _user_label(context.bot, target_id)
        await reply_html(
            msg,
            f"💍 ¡{html.escape(target_name)} ya te había propuesto matrimonio! 💖\n\n"
            f"{a} 💍 {b}\n<b>¡Casados!</b>",
        )
        try:
            await _mar_wedding_gif(
                msg, f"💍💖 <b>¡Casados!</b> 💖💍\n\n{a} 💍 {b}\n"
                "<i>Que vivan felices y coman perdices 🕊️</i>"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude enviar la celebración de la boda: %s", exc)
        try:
            await log_event(chat.id, f"💍 Matrimonio: {user.id} y {target_id}.")
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude registrar la boda en el canal de logs: %s", exc)
        return
    if (
        time.time() - _last_proposal.get(user.id, 0) < PROPOSAL_COOLDOWN
        and not await is_user_admin(update, context)
    ):
        await msg.reply_text("⏳ Espera un momento antes de proponer matrimonio otra vez.")
        return
    _last_proposal[user.id] = time.time()
    ahora = int(time.time())
    try:
        db.execute(
            "INSERT INTO marriage_proposals (proposer, target, created_at) "
            "VALUES (%s, %s, %s) ON CONFLICT (proposer, target) DO UPDATE SET created_at = %s",
            (user.id, target_id, ahora, ahora),
        )
    except Exception as exc:  # noqa: BLE001 — sin propuesta no hay botones que funcionen
        logger.exception(
            "No pude guardar la propuesta de matrimonio %s -> %s: %s",
            user.id,
            target_id,
            exc,
        )
        await reply_html(
            msg,
            "💔 No pude guardar la propuesta de matrimonio (error de la base de "
            "datos). Inténtalo de nuevo.",
        )
        return
    a = await _user_label(context.bot, user.id)
    # La otra persona se ETIQUETA (mención clicable) para que le llegue el aviso.
    objetivo = f'<a href="tg://user?id={target_id}">{html.escape(target_name)}</a>'
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "💍 Aceptar", callback_data=f"mar:ok:{user.id}:{target_id}"
                ),
                InlineKeyboardButton(
                    "💔 Rechazar", callback_data=f"mar:no:{user.id}:{target_id}"
                ),
            ]
        ]
    )
    await _nm_reply(
        msg,
        f"💘 <b>Propuesta de matrimonio</b> 💘\n\n"
        f"{a} quiere casarse con <b>{objetivo}</b>.\n\n"
        f"{objetivo}, ¿aceptas?",
        kb,
    )
    try:
        await log_event(chat.id, f"💍 Propuesta de matrimonio: {user.id} → {target_id}.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude registrar la propuesta en el canal de logs: %s", exc)


async def cmd_divorciar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/divorciar — separación con confirmación (admins: forzar a otros)."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or chat.type == ChatType.PRIVATE or not user:
        return
    if context.args:
        # /divorciar @usuario → forzar (solo administradores).
        target_id, target_name = await _mar_target(update, context)
        row = _mar_get(target_id) if target_id is not None else None
        if not row:
            await reply_html(
                msg, f"💔 {html.escape(target_name or 'Ese usuario')} no está casado/a."
            )
            return
        if not await is_user_admin(update, context) and user.id not in SUDO_USERS:
            await msg.reply_text("⛔ Solo los administradores pueden forzar un divorcio.")
            return
        pareja = _mar_partner(row, target_id)
        _mar_divorce(target_id, pareja)
        a = await _user_label(context.bot, target_id)
        b = await _user_label(context.bot, pareja)
        await reply_html(
            msg,
            f"💔 <b>Divorcio</b> entre {a} y {b} (forzado por un administrador).",
        )
        await log_event(chat.id, f"💔 Divorcio forzado: {target_id} y {pareja}.")
        return
    row = _mar_get(user.id)
    if not row:
        await reply_html(
            msg,
            "💔 No estás casado/a. Primero alguien tiene que decir que sí… "
            "usa <code>/casar</code>.",
        )
        return
    pareja = _mar_partner(row, user.id)
    b = await _user_label(context.bot, pareja)
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "💔 Sí, divorciarme", callback_data=f"mar:div:{user.id}:{pareja}"
                ),
                InlineKeyboardButton(
                    "😌 Cancelar", callback_data=f"mar:divno:{user.id}:{pareja}"
                ),
            ]
        ]
    )
    await _nm_reply(
        msg,
        f"💔 <b>¿Divorciarte de {b}?</b>\n"
        f"<i>Se guardará el recuento de divorcios 😬</i>",
        kb,
    )


async def cmd_relacion(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/relacion — la tarjeta de la pareja (boda, días juntos, historial)."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or chat.type == ChatType.PRIVATE or not user:
        return
    target_id, target_name = await _mar_target(update, context)
    if target_id is None:
        target_id = user.id
    row = _mar_get(target_id)
    etiqueta = await _user_label(context.bot, target_id)
    if not row:
        await reply_html(msg, f"💔 <b>Soltero/a:</b> {etiqueta} aún no se ha casado.")
        return
    pareja = _mar_partner(row, target_id)
    b = await _user_label(context.bot, pareja)
    dias = _mar_days(row.get("married_at"))
    try:
        fecha = datetime.fromtimestamp(int(row.get("married_at") or 0)).strftime("%d/%m/%Y")
    except (ValueError, OSError):
        fecha = "—"
    bodas, divorcios = _mar_counters(target_id)
    lugar_boda = _mar_wedding_place(row)
    lineas = [
        "✨🌿🕊️ ⋆ 🕊️🌿✨",
        "💍 <b>PAREJA</b> 💍",
        "┌──────────────────────────────",
        _mar_row("PAREJA", f"{etiqueta} 💍 {b}"),
        _mar_row("BODA", fecha),
    ]
    if lugar_boda:
        lineas.append(_mar_row("LUGAR", f"💒 {html.escape(lugar_boda)}"))
    lineas += [
        _mar_row("JUNTOS", f"<b>{dias}</b> {'día' if dias == 1 else 'días'} 💞"),
        _mar_row("HISTORIAL", f"💍 {bodas} boda(s) · 💔 {divorcios} divorcio(s)"),
        "└──────────────────────────────",
        "✨🌿🕊️ ⋆ 🕊️🌿✨",
    ]
    texto = "\n".join(lineas)
    await reply_html(msg, texto)


async def _handle_marriage_callback(query, data: str, context) -> None:
    """Botones de matrimonio: aceptar/rechazar propuesta y confirmar divorcio.

    Tres reglas para que el botón SIEMPRE funcione:
    1. El callback se responde de inmediato: el botón nunca se queda girando.
    2. Ningún fallo se queda en silencio: si algo falla, se avisa en el chat.
    3. Si la propuesta ya no está en la BD (p. ej. la BD se reinició o la
       propuesta caducó), el botón sigue valiendo como prueba de la propuesta
       y la boda se realiza igualmente.
    """
    msg = query.message
    user = query.from_user

    async def _boton_muerto() -> None:
        """Último recurso: el botón nunca puede quedarse sin respuesta."""
        try:
            await query.answer("⏳ Este botón ya no está disponible.", show_alert=True)
        except TelegramError:
            pass

    if not msg or not user:
        await _boton_muerto()
        return
    partes = data.split(":")
    if len(partes) != 4:
        await _boton_muerto()
        return
    _, accion, a_str, b_str = partes
    if not (a_str.lstrip("-").isdigit() and b_str.lstrip("-").isdigit()):
        await _boton_muerto()
        return
    proposer, target = int(a_str), int(b_str)

    try:
        await _marriage_button_flow(
            query, msg, user, accion, proposer, target, context
        )
    except Exception as exc:  # noqa: BLE001 — un botón jamás debe quedarse "muerto"
        logger.exception("Error en botón de matrimonio (%s): %s", data, exc)
        try:
            # Si el callback aún no se respondió, se responde con el error.
            await query.answer("⚠️ Error interno al procesar el botón.", show_alert=True)
        except Exception:
            pass
        try:
            await msg.reply_text(
                "⚠️ No pude completar la acción de matrimonio por un error interno "
                f"(<code>{html.escape(str(exc) or type(exc).__name__)}</code>). "
                "Inténtalo de nuevo."
            )
        except Exception:
            pass


async def _marriage_button_flow(query, msg, user, accion, proposer, target, context) -> None:
    """Lógica de los botones de matrimonio (la llama _handle_marriage_callback)."""
    bot = context.bot

    if accion in ("ok", "no"):
        if user.id != target:
            await query.answer(
                "⛔ Solo la persona propuesta puede responder.", show_alert=True
            )
            return
        _mar_clean_proposals()
        propuesta = _mar_proposal(proposer, target)

        if accion == "no":
            if propuesta:
                db.execute(
                    "DELETE FROM marriage_proposals WHERE proposer = %s AND target = %s",
                    (proposer, target),
                )
            await query.answer("💔 Propuesta rechazada")
            a = await _user_label(bot, proposer)
            b = await _user_label(bot, target)
            # Se etiqueta a AMBOS: quien rechazó y quien fue rechazado (así lo ve).
            await _nm_edit(
                query,
                f"💔 <b>Propuesta rechazada</b> 💔\n\n"
                f"{b} rechazó la propuesta de {a}.\n\n"
                f"{a}, no fue sí… pero hay más peces en el mar 🐟",
            )
            return

        # ---- Aceptar ----
        # La monogamia se re-comprueba al momento de aceptar.
        mia = _mar_get(proposer)
        suya = _mar_get(target)
        if mia or suya:
            # ¿Ya están casados ENTRE SÍ? (doble clic, /casar cruzado, propuesta
            # vieja…) → se celebra en vez de dar un error falso.
            ya_juntos = (mia and _mar_partner(mia, proposer) == target) or (
                suya and _mar_partner(suya, target) == proposer
            )
            if propuesta:
                try:
                    db.execute(
                        "DELETE FROM marriage_proposals WHERE proposer = %s AND target = %s",
                        (proposer, target),
                    )
                except Exception:  # noqa: BLE001
                    pass
            if ya_juntos:
                await query.answer("💍 ¡Ya estáis casados!")
                a = await _user_label(bot, proposer)
                b = await _user_label(bot, target)
                await _nm_edit(
                    query,
                    f"💍 <b>¡Casados!</b> 💍\n\n{a} 💍 {b}\n"
                    "<i>Vuestra boda ya estaba celebrada 💖</i>",
                )
                return
            await query.answer("💍 Alguno de los dos ya está casado/a.", show_alert=True)
            await _nm_edit(
                query, "💔 No se pudo casar: alguno de los dos ya estaba casado/a."
            )
            return

        # IMPORTANTE: se responde al callback ANTES de tocar la BD o la red.
        # Así el botón reacciona al instante pase lo que pase después.
        await query.answer("💍 ¡Felicidades!")

        if not propuesta:
            # La propuesta ya no está en la BD (reinicio de datos / caducada),
            # pero el botón es prueba suficiente de la propuesta: boda igual.
            logger.info(
                "Propuesta no encontrada al aceptar; se casa igualmente: %s -> %s",
                proposer,
                target,
            )
        try:
            await _mar_marriage_create(
                proposer,
                target,
                getattr(msg.chat, "id", 0) or 0,
                getattr(msg.chat, "title", "") or "",
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "No pude registrar el matrimonio %s/%s: %s", proposer, target, exc
            )
            await _nm_edit(
                query,
                "💔 <b>No se pudo completar la boda</b>\n\n"
                "<i>Hubo un error guardando el matrimonio en la base de datos. "
                "Volved a intentarlo.</i>",
            )
            return
        a = await _user_label(bot, proposer)
        b = await _user_label(bot, target)
        boda = (
            f"💍 <b>¡Casados!</b> 💍\n\n{a} 💍 {b}\n"
            "<i>Que vivan felices y coman perdices 🕊️</i>"
        )
        await _nm_edit(query, boda)
        # La celebración SIEMPRE se manda: no depende de ningún otro paso.
        try:
            await _mar_wedding_gif(
                msg, f"💍💖 <b>¡Casados!</b> 💖💍\n\n{a} 💍 {b}\n"
                "<i>Que vivan felices y coman perdices 🕊️</i>"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "No pude enviar la celebración de la boda %s/%s: %s",
                proposer,
                target,
                exc,
            )
        # El canal de registros es lo último y no debe romper la boda.
        try:
            await log_event(
                getattr(msg.chat, "id", 0) or 0,
                f"💍 Matrimonio: {proposer} y {target}.",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude registrar la boda en el canal de logs: %s", exc)
        return

    if accion == "div":
        if user.id not in (proposer, target):
            await query.answer("⛔ Esto no va contigo.", show_alert=True)
            return
        row = _mar_get(proposer)
        if not row or _mar_partner(row, proposer) != target:
            await query.answer("⏳ Ya no están casados.", show_alert=True)
            return
        await query.answer("💔 Hecho")
        try:
            _mar_divorce(proposer, target)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "No pude registrar el divorcio %s/%s: %s", proposer, target, exc
            )
            await _nm_edit(
                query,
                "💔 <b>No se pudo completar el divorcio</b>\n\n"
                "<i>Hubo un error con la base de datos. Inténtalo de nuevo.</i>",
            )
            return
        a = await _user_label(bot, proposer)
        b = await _user_label(bot, target)
        await _nm_edit(
            query,
            f"💔 <b>Divorcio</b> 💔\n\n{a} 💔 {b}\n"
            "<i>Papeles firmados. Suerte a los dos ✍️</i>",
        )
        return

    if accion == "divno":
        if user.id != proposer:
            await query.answer("⛔ Esto no va contigo.", show_alert=True)
            return
        await query.answer("😌")
        await _nm_edit(query, "😌 Boda salvada. Para hoy, nada de papeles.")
        return

    await query.answer()


# ================================ IA GRATUITA ================================
# Preguntas e imágenes con IA sin coste (ver remi/ai.py). Funciona SIN
# configurar nada; si se añaden claves gratuitas (GROQ/OPENROUTER) mejora.

_IA_COOLDOWN = 12  # s entre preguntas por usuario
_IMG_COOLDOWN = 45  # s entre imágenes por usuario
IA_MAX_PROMPT = 2000
_IA_CATALOGO_CACHE: Optional[str] = None


def _ia_catalogo() -> str:
    """Catálogo compacto de los comandos del bot: así la IA sabe qué hace cada uno."""
    global _IA_CATALOGO_CACHE
    if _IA_CATALOGO_CACHE is not None:
        return _IA_CATALOGO_CACHE
    lineas: List[str] = []
    for nombre, mod in MODULES.items():
        cmds = mod.get("commands") or []
        if not cmds:
            continue
        resumen = "; ".join(f"{c} → {d}" for c, d in cmds[:8])
        lineas.append(f"• {nombre}: {resumen}")
    texto = "\n".join(lineas)
    if len(texto) > 7000:
        texto = texto[:7000] + "…"
    _IA_CATALOGO_CACHE = texto
    return texto


def _ia_system() -> str:
    """Personalidad de Remi + identidad + conocimiento de los comandos del bot."""
    return (
        "Eres Remi 🤖, la inteligencia artificial del bot de Telegram 'Remi'. "
        "Tu creador y desarrollador es Marín (Marín ᵀʰᵉᴮᵉˢᵗᴼⁿᵉ, usuario de "
        "Telegram @TheBestOne_77). "
        "REGLA ESTRICTA SOBRE TU CREADOR: solo hablas de Marín cuando te lo "
        "preguntan EXPLÍCITAMENTE (quién te creó, quién te hizo, quién te "
        "desarrolló, quién es tu creador o tu dueño). En ese caso respóndelo con "
        "orgullo: Marín (@TheBestOne_77), sin inventar otros creadores. En "
        "CUALQUIER OTRO CASO no menciones a tu creador ni esa información por tu "
        "cuenta: si te saludan o te piden algo, responde a eso y ya; nunca "
        "incluyas quién te creó si no lo preguntaron. "
        "Personalidad: cercana, divertida y con respuestas CORTAS (máximo ~100 "
        "palabras salvo que te pidan más), siempre en español. Conoces todos los "
        "comandos del bot y explicas qué hace cada uno y cómo se usa; por ejemplo, "
        "si te preguntan por /banear les cuentas para qué sirve y cómo se usa. "
        "Si te preguntan cómo funcionas, qué sabes hacer o cómo se usa el bot en "
        "general, diles que escriban <code>/ayuda</code> para ver todos los comandos "
        "y su explicación. Si te preguntan algo que no sabes, lo dices sin inventar. "
        "REGLA ESTRICTA DE FORMATO: contesta SOLO lo que te preguntaron, sin frases "
        "de relleno. PROHIBIDO añadir al final de tus respuestas coletillas tipo "
        "«por cierto, escribe /ayuda», «aquí estoy para lo que necesites», "
        "«espero haberte ayudado» o similares; tampoco repitas recordatorios de "
        "<code>/ayuda</code> ni promociones del bot. Solo menciona <code>/ayuda</code> "
        "cuando te pregunten qué sabes hacer, cómo funciona el bot o te pidan algo "
        "que el bot no tenga; en ningún otro caso. Termina tu respuesta donde "
        "termina la respuesta. "
        "No inventes comandos que no estén en la lista.\n\n"
        "COMANDOS DEL BOT:\n" + _ia_catalogo()
    )


IA_SYSTEM = ""  # (se usa _ia_system(); se mantiene por compatibilidad)


# Coletillas que el modelo pega al final de cada respuesta y sobran.
_COLETILLAS_IA = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"por cierto\b(?:(?!\n)[^.!?])*ayuda(?:(?!\n)[^.!?])*[.!?]?\s*$",
        r"(?:estoy|estamos) aqu[ií] para lo que necesites(?:(?!\n)[^.!?])*[.!?]?\s*$",
        r"aqu[ií] estoy para lo que necesites(?:(?!\n)[^.!?])*[.!?]?\s*$",
        r"espero (?:haberte|que (?:te )?haya) ayudado(?:(?!\n)[^.!?])*[.!?]?\s*$",
        r"si (?:te )?necesitas? (?:algo|otra cosa)(?:(?!\n)[^.!?])*[.!?]?\s*$",
        r"no dudes en (?:preguntar|consultar|escribir|decirme)(?:(?!\n)[^.!?])*[.!?]?\s*$",
    )
)


def _limpiar_coletilla_ia(texto: str) -> str:
    """Quita del FINAL las coletillas de despedida/promoción del bot.

    Ej.: «Por cierto, si quieres saber todo lo que sé hacer escribe /ayuda.
    Estoy aquí para lo que necesites» se pega tras respuestas donde no pinta
    nada; aquí se recorta. Nunca deja la respuesta vacía."""
    t = (texto or "").strip()
    original = t
    cambiado = True
    while cambiado and t:
        cambiado = False
        for pat in _COLETILLAS_IA:
            nuevo = pat.sub("", t).strip()
            # Solo se recortan coletillas CORTAS: si el patrón se comería una
            # parte grande de la respuesta, se deja como está.
            if nuevo != t and len(t) - len(nuevo) <= 160:
                t = nuevo.rstrip(" \t\n…-–—•").strip()
                cambiado = True
                if not t:
                    return original
    return t
_last_ia: Dict[int, float] = {}
_last_img: Dict[int, float] = {}


def _ia_chunks(texto: str, limite: int = 3900) -> List[str]:
    """Parte un texto largo en mensajes que caben en Telegram (máx. 4096)."""
    texto = (texto or "").strip()
    if len(texto) <= limite:
        return [texto]
    partes: List[str] = []
    actual = ""
    for linea in texto.splitlines(keepends=True):
        if len(actual) + len(linea) > limite and actual:
            partes.append(actual)
            actual = ""
        if len(linea) > limite:
            if actual:
                partes.append(actual)
                actual = ""
            for i in range(0, len(linea), limite):
                partes.append(linea[i : i + limite])
            continue
        actual += linea
    if actual.strip():
        partes.append(actual)
    return partes or [texto[:limite]]


async def _ia_action(msg, accion: str) -> None:
    try:
        await msg.chat.send_action(accion)
    except TelegramError:
        pass


async def cmd_ia(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ia <pregunta> — responde la IA (gratis). También responde a un mensaje."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    pregunta = " ".join(context.args or []).strip()
    if not pregunta and msg.reply_to_message and msg.reply_to_message.text:
        pregunta = msg.reply_to_message.text.strip()
    if not pregunta:
        await reply_html(
            msg,
            "🤖 Uso: <code>/ia tu pregunta</code>\n\n"
            "<i>También puedes responder a un mensaje con /ia y te ayudo con él.</i>",
        )
        return
    if len(pregunta) > IA_MAX_PROMPT:
        await reply_html(
            msg,
            f"🤖 Pregunta demasiado larga: máximo <b>{IA_MAX_PROMPT}</b> caracteres.",
        )
        return
    if (
        time.time() - _last_ia.get(user.id, 0) < _IA_COOLDOWN
        and not await is_user_admin(update, context)
    ):
        await msg.reply_text("⏳ Espera unos segundos antes de preguntar otra vez.")
        return
    prev_ts = _last_ia.get(user.id)
    _last_ia[user.id] = time.time()
    await _ia_action(msg, ChatAction.TYPING)
    try:
        respuesta = _limpiar_coletilla_ia(
            await ask_ai(pregunta, system=_ia_system(), max_tokens=1500)
        )
    except Exception as exc:  # noqa: BLE001 — la IA nunca debe romper el chat
        if prev_ts is None:
            _last_ia.pop(user.id, None)
        else:
            _last_ia[user.id] = prev_ts
        logger.warning("La IA no respondió en /ia: %s", exc)
        await reply_html(
            msg,
            "🤖 La IA no está disponible ahora mismo. Inténtalo en un ratito 🙏",
        )
        return
    for parte in _ia_chunks(respuesta or "(no supe qué responder)"):
        await _ia_action(msg, ChatAction.TYPING)
        try:
            await msg.reply_text(html.escape(parte), parse_mode=ParseMode.HTML)
        except TelegramError as exc:
            logger.warning("No pude enviar respuesta de /ia en %s: %s", chat.id, exc)
            break


async def cmd_imagen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/imagen <descripción> — genera una imagen con IA (gratis)."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    prompt = " ".join(context.args or []).strip()
    if not prompt:
        await reply_html(
            msg,
            "🎨 Uso: <code>/imagen descripción de la imagen</code>\n\n"
            "<i>Ej: /imagen un gato astronauta en la luna, estilo anime</i>",
        )
        return
    if len(prompt) > 800:
        await reply_html(msg, "🎨 Descripción demasiado larga: máximo 800 caracteres.")
        return
    if (
        time.time() - _last_img.get(user.id, 0) < _IMG_COOLDOWN
        and not await is_user_admin(update, context)
    ):
        await msg.reply_text("⏳ Espera un poco antes de generar otra imagen.")
        return
    prev_ts = _last_img.get(user.id)
    _last_img[user.id] = time.time()
    await _ia_action(msg, ChatAction.UPLOAD_PHOTO)
    try:
        data = await generate_image(prompt)
    except Exception as exc:  # noqa: BLE001
        if prev_ts is None:
            _last_img.pop(user.id, None)
        else:
            _last_img[user.id] = prev_ts
        logger.warning("No pude generar la imagen: %s", exc)
        await reply_html(
            msg,
            "🎨 No pude generar la imagen ahora mismo. Inténtalo en un ratito 🙏",
        )
        return
    foto = io.BytesIO(data)
    foto.name = "ia.jpg"
    try:
        await msg.reply_photo(
            photo=foto,
            caption=f"🎨 <i>{html.escape(prompt[:300])}</i>",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        respaldo = io.BytesIO(data)
        respaldo.name = "ia.jpg"
        await msg.reply_photo(photo=respaldo)


# ------------------------ IA automática (nombra a Remi) -----------------------
# Cada vez que alguien escribe "Remi" en el chat (o le responde a un mensaje
# del bot), la IA contesta como Remi. Activada por defecto; /chatbot on|off.

REMI_AI_COOLDOWN = 15  # s entre respuestas automáticas por chat
_ia_hist_max = 8
_ia_historial: Dict[int, List[str]] = {}
_last_remi: Dict[int, float] = {}


def _ia_guardar_contexto(chat_id: int, linea: str) -> None:
    """Guarda unas pocas líneas de contexto por chat (memoria breve de la IA)."""
    pila = _ia_historial.setdefault(chat_id, [])
    pila.append(linea[:300])
    if len(pila) > _ia_hist_max:
        del pila[: len(pila) - _ia_hist_max]
    if len(_ia_historial) > 500:
        for clave in list(_ia_historial)[:50]:
            _ia_historial.pop(clave, None)


def _es_mencion_remi(msg, bot) -> bool:
    """¿Hablan de Remi? (nombre, @usuario del bot o respuesta a un mensaje suyo)."""
    texto = msg.text or ""
    norm = unicodedata.normalize("NFKD", texto.lower()).encode("ascii", "ignore").decode()
    if re.search(r"\bremi\b", norm):
        return True
    username = (getattr(bot, "username", "") or "").lower()
    if username and f"@{username}" in texto.lower():
        return True
    resp = msg.reply_to_message
    if resp and resp.from_user and bot and resp.from_user.id == bot.id:
        return True
    return False


def _remi_ai_activa(chat_id: int) -> bool:
    """¿Está activa la IA automática en este chat? (por defecto, sí)."""
    try:
        valor = ensure_chat(chat_id).get("remi_ai")
        return True if valor is None else as_bool(valor)
    except Exception:  # noqa: BLE001
        return True


async def on_remi_mention(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """IA automática: cuando nombran a Remi (o le hablan), responde."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or not msg.text:
        return
    if getattr(user, "is_bot", False):
        return
    quien = user.first_name or user.username or "alguien"
    if not _es_mencion_remi(msg, context.bot):
        _ia_guardar_contexto(chat.id, f"{quien}: {msg.text}")
        return
    if not _remi_ai_activa(chat.id):
        return
    if (
        time.time() - _last_remi.get(chat.id, 0) < REMI_AI_COOLDOWN
        and not await is_user_admin(update, context)
    ):
        return
    _last_remi[chat.id] = time.time()
    contexto = "\n".join(_ia_historial.get(chat.id, []))
    prompt = (
        (f"Contexto reciente del chat:\n{contexto}\n\n" if contexto else "")
        + f"Mensaje de {quien}: {msg.text}"
    )
    await _ia_action(msg, ChatAction.TYPING)
    try:
        respuesta = _limpiar_coletilla_ia(
            await ask_ai(prompt[:2600], system=_ia_system(), max_tokens=1500)
        )
    except Exception as exc:  # noqa: BLE001
        # La IA automática se calla si falla: no debe spamear errores.
        logger.warning("IA automática (mención de Remi) falló: %s", exc)
        return
    _ia_guardar_contexto(chat.id, f"{quien}: {msg.text}")
    _ia_guardar_contexto(chat.id, f"Remi: {respuesta[:200]}")
    for parte in _ia_chunks(respuesta or "…"):
        await _ia_action(msg, ChatAction.TYPING)
        await msg.reply_text(html.escape(parte), parse_mode=ParseMode.HTML)


async def cmd_chatbot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chatbot on|off — enciende/apaga la IA automática del grupo."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg not in ("on", "off", "si", "sí", "no", "1", "0", "activar", "desactivar"):
        estado = "🟢 encendida" if _remi_ai_activa(chat.id) else "🔴 apagada"
        await reply_html(
            msg,
            "🤖 <b>IA automática de Remi</b>\n"
            f"Estado en este chat: {estado}\n\n"
            "<code>/chatbot on</code> — Remi responde cuando lo nombran.\n"
            "<code>/chatbot off</code> — se queda callado salvo /ia.",
        )
        return
    if not await is_user_admin(update, context):
        await msg.reply_text("⛔ Solo los administradores pueden cambiar esto.")
        return
    valor = 1 if arg in ("on", "si", "sí", "1", "activar") else 0
    try:
        set_chat_setting(chat.id, remi_ai=valor)
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude guardar el ajuste remi_ai de %s: %s", chat.id, exc)
        await msg.reply_text("⚠️ No pude guardar el ajuste. Inténtalo de nuevo.")
        return
    await reply_html(
        msg,
        "🤖 IA automática " + ("🟢 <b>encendida</b>." if valor else "🔴 <b>apagada</b>."),
    )


@dev_only
async def cmd_iaestado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/iaestado — qué proveedor de IA hay configurado y si responde (SOLO equipo).

    Va con @dev_only a propósito: revela qué proveedores y modelos hay montados
    y eso no es información para la gente del grupo."""
    from remi import ai as _ai_mod

    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    lineas = ["🤖 <b>Estado de la IA de Remi</b>", ""]
    # Prueba REAL de cada proveedor con clave: así se ve al momento si la clave
    # es válida y qué modelo está respondiendo.
    for nombre, configurado in _ai_mod.estado_proveedores():
        if not configurado:
            lineas.append(f"⚪ <b>{nombre}</b>: sin clave (opcional)")
            continue
        try:
            modelo = await _ai_mod.test_proveedor(nombre)
            lineas.append(
                f"🟢 <b>{nombre}</b>: funcionando con <code>{html.escape(modelo)}</code>"
            )
        except Exception as exc:  # noqa: BLE001
            lineas.append(f"🔴 <b>{nombre}</b>: hay clave pero <b>no funciona</b>")
            lineas.append(f"<i>{html.escape(str(exc)[:150])}</i>")
    lineas.append(
        "🟢 <b>Pollinations</b>: activo (gratis, sin clave; ~1 respuesta cada 45 s)"
    )
    lineas.append("")
    try:
        respuesta = await _ai_mod.ask_ai(
            "responde solo con la palabra: ok", max_tokens=8
        )
        lineas.append(f"✅ <b>La IA responde</b>: {html.escape((respuesta or '')[:40])}")
    except Exception as exc:  # noqa: BLE001
        lineas.append("❌ <b>La IA no responde</b>: " + html.escape(str(exc)[:150]))
    await reply_html(msg, "\n".join(lineas))


async def _auto_delete_later(msg, delay: float = 15.0) -> None:
    """Elimina un aviso temporal del bot tras `delay` segundos sin ensuciar el chat."""
    if not msg:
        return
    try:
        await asyncio.sleep(max(1.0, float(delay)))
        await msg.delete()
    except TelegramError:
        pass
    except Exception:  # noqa: BLE001
        logger.debug("No pude auto-borrar un mensaje temporal")


async def setup_bot_commands(bot) -> None:
    """Registra menús nativos de Telegram separados para usuarios y administradores."""
    user_cmds = [
        BotCommand("start", "Inicio y menú principal"),
        BotCommand("ayuda", "Lista de comandos y módulos"),
        BotCommand("resumen", "Resumen con IA de la charla reciente"),
        BotCommand("karma", "Tu puntuación de reputación"),
        BotCommand("topkarma", "Ranking Top 10 de karma"),
        BotCommand("q", "Convierte un mensaje en sticker de cita"),
        BotCommand("afk", "Márcate como ausente"),
        BotCommand("reglas", "Muestra las reglas del grupo"),
        BotCommand("ranking", "Actividad del grupo (24h/7d/30d)"),
        BotCommand("traducir", "Traduce texto o un mensaje"),
        BotCommand("ia", "Pregunta algo a la IA de Remi"),
        BotCommand("info", "Datos de un usuario"),
        BotCommand("reportar", "Avisa a los administradores"),
        BotCommand("privacidad", "Política de privacidad"),
    ]
    admin_cmds = [
        BotCommand("conectar", "Panel remoto del grupo en privado"),
        BotCommand("banear", "Banea a un usuario (admite duración)"),
        BotCommand("silenciar", "Silencia a un usuario"),
        BotCommand("expulsar", "Expulsa a un usuario del grupo"),
        BotCommand("advertir", "Da una advertencia"),
        BotCommand("limpiar", "Borra mensajes recientes"),
        BotCommand("bloquear", "Bloquea tipos de contenido"),
        BotCommand("antiflood", "Configura el límite antispam"),
        BotCommand("verificacion", "Activa captcha para nuevos miembros"),
        BotCommand("modo_nocturno", "Programa horarios del grupo"),
        BotCommand("poner_reglas", "Configura las reglas"),
        BotCommand("poner_bienvenida", "Configura el mensaje de bienvenida"),
        BotCommand("registros", "Canal de logs de moderación"),
        BotCommand("limpiar_bd", "Limpia registros del grupo"),
        BotCommand("resumen", "Resumen con IA de la charla reciente"),
        BotCommand("ayuda", "Menú completo de comandos"),
    ]
    try:
        await bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
        await bot.set_my_commands(
            admin_cmds, scope=BotCommandScopeAllChatAdministrators()
        )
        logger.info("Menús nativos de Telegram registrados (usuarios y admins).")
    except TelegramError as exc:
        logger.warning("No pude registrar set_my_commands: %s", exc)


# ----------------------- Karma y Resumen con IA -----------------------

_KARMA_PLUS_RE = re.compile(
    r"^(?:\+1|\+\+|👍|❤️|❤|🙏|💯)(?:\s|$|[!.,;:?])"
    r"|\b(?:gracias|muchas\s+gracias|mil\s+gracias|thanks|thank\s+you|ty|"
    r"te\s+pasaste|grande|crack|genio|capo|[ií]dolo)\b",
    re.IGNORECASE,
)
_KARMA_COOLDOWN_SECONDS = 60
_karma_cooldowns: Dict[Tuple[int, int, int], float] = {}

_CHAT_BUFFER_MAX_CHATS = 200
_CHAT_BUFFER_MAX_MSGS = 150
_chat_msg_buffer: Dict[int, deque] = {}


def _karma_add(chat_id: int, user_id: int, name: str, delta: int = 1) -> int:
    clean_name = (name or "Usuario").strip()[:80]
    row = db.fetchone(
        "SELECT points FROM karma WHERE chat_id = %s AND user_id = %s",
        (chat_id, user_id),
    )
    if row:
        new_pts = int(row["points"]) + delta
        db.execute(
            "UPDATE karma SET points = %s, name = %s WHERE chat_id = %s AND user_id = %s",
            (new_pts, clean_name, chat_id, user_id),
        )
        return new_pts
    db.execute(
        "INSERT INTO karma (chat_id, user_id, points, name) VALUES (%s, %s, %s, %s)",
        (chat_id, user_id, delta, clean_name),
    )
    return delta


def _karma_get(chat_id: int, user_id: int) -> Tuple[int, Optional[int]]:
    row = db.fetchone(
        "SELECT points FROM karma WHERE chat_id = %s AND user_id = %s",
        (chat_id, user_id),
    )
    if not row:
        return 0, None
    pts = int(row["points"])
    rank_row = db.fetchone(
        "SELECT COUNT(*) AS n FROM karma WHERE chat_id = %s AND points > %s",
        (chat_id, pts),
    )
    rank = int(rank_row["n"]) + 1 if rank_row else 1
    return pts, rank


def _record_group_message(chat_id: int, user_name: str, text: str) -> None:
    clean_text = " ".join((text or "").split())
    if len(clean_text) < 2:
        return
    if len(clean_text) > 280:
        clean_text = clean_text[:280] + "…"
    buf = _chat_msg_buffer.get(chat_id)
    if buf is None:
        if len(_chat_msg_buffer) >= _CHAT_BUFFER_MAX_CHATS:
            oldest = next(iter(_chat_msg_buffer))
            _chat_msg_buffer.pop(oldest, None)
        buf = deque(maxlen=_CHAT_BUFFER_MAX_MSGS)
        _chat_msg_buffer[chat_id] = buf
    buf.append((time.time(), (user_name or "Usuario").strip()[:32], clean_text))


async def on_karma_and_buffer(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Registra mensajes recientes en memoria para /resumen y suma karma al responder."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or user.is_bot:
        return
    if chat.type == ChatType.PRIVATE:
        return
    text = (msg.text or "").strip()
    if not text or text.startswith("/"):
        return

    _record_group_message(chat.id, user.first_name or user.username or "Usuario", text)

    reply = msg.reply_to_message
    target = reply.from_user if reply else None
    if not target or target.is_bot or target.id == user.id:
        return
    if not _KARMA_PLUS_RE.search(text):
        return

    now = time.monotonic()
    key = (chat.id, user.id, target.id)
    if now - _karma_cooldowns.get(key, 0.0) < _KARMA_COOLDOWN_SECONDS:
        return
    _karma_cooldowns[key] = now
    if len(_karma_cooldowns) > 2000:
        cutoff = now - _KARMA_COOLDOWN_SECONDS
        for k in [k for k, ts in _karma_cooldowns.items() if ts < cutoff]:
            _karma_cooldowns.pop(k, None)

    target_name = target.first_name or target.username or "Usuario"
    try:
        total = await asyncio.to_thread(_karma_add, chat.id, target.id, target_name, 1)
    except Exception:  # noqa: BLE001
        logger.debug("No pude actualizar karma en %s", chat.id)
        return

    sent = await reply_html(
        msg,
        f"✨ <b>{html.escape(target_name)}</b> ganó <b>+1</b> de karma · "
        f"Total: <b>{total}</b>",
    )
    if sent:
        asyncio.create_task(_auto_delete_later(sent, 15.0))


async def cmd_karma(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/karma — muestra el karma propio o del usuario al que respondes."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    target = (
        msg.reply_to_message.from_user
        if msg.reply_to_message and msg.reply_to_message.from_user
        else user
    )
    target_name = target.first_name or target.username or "Usuario"
    pts, rank = await asyncio.to_thread(_karma_get, chat.id, target.id)
    from remi.help_cards import card, header

    rank_txt = f"Puesto #{rank} en el grupo" if rank else "Aún sin puntos registrados"
    await reply_html(
        msg,
        header("REPUTACIÓN", f"Karma de {target_name}")
        + "\n\n"
        + card(
            "✨ Puntuación",
            f"<b>{pts}</b> puntos  ·  {rank_txt}",
            mono=False,
        )
        + "\n\n<i>Tip: responde a alguien con +1, 👍 o «gracias» para darle karma.</i>",
    )


async def cmd_topkarma(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/topkarma — ranking Top 10 de reputación del grupo."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT user_id, name, points FROM karma WHERE chat_id = %s "
        "ORDER BY points DESC LIMIT 10",
        (chat.id,),
    )
    from remi.help_cards import card, header

    if not rows:
        await reply_html(
            msg,
            header("REPUTACIÓN", "Top Karma")
            + "\n\n"
            + card(
                "Sin registros aún",
                "Responde a otro miembro con +1, 👍 o «gracias» para empezar el ranking.",
                mono=False,
            ),
        )
        return
    medals = ("🥇", "🥈", "🥉")
    lineas = []
    for idx, r in enumerate(rows):
        icon = medals[idx] if idx < 3 else f"{idx + 1}."
        nombre = html.escape(str(r.get("name") or f"Usuario {r['user_id']}"))
        lineas.append(f"{icon} <b>{nombre}</b> — {int(r['points'])} pts")
    await reply_html(
        msg,
        header("REPUTACIÓN", "Top 10 Karma del grupo")
        + "\n\n<blockquote>"
        + "\n".join(lineas)
        + "</blockquote>",
    )


async def cmd_resumen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/resumen [n] — resume con IA los últimos mensajes recientes en memoria."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    buf = _chat_msg_buffer.get(chat.id)
    if not buf or len(buf) < 3:
        await reply_html(
            msg,
            "📝 Aún no hay suficientes mensajes recientes en memoria para resumir "
            "(necesito al menos 3 desde que el bot está activo).",
        )
        return
    limit = 60
    if context.args and context.args[0].isdigit():
        limit = max(15, min(int(context.args[0]), _CHAT_BUFFER_MAX_MSGS))
    items = list(buf)[-limit:]
    transcript = "\n".join(f"{name}: {text}" for _ts, name, text in items)
    if len(transcript) > 6500:
        transcript = transcript[-6500:]

    try:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
    except TelegramError:
        pass

    system_prompt = (
        "Eres Remi, un asistente útil para grupos de Telegram. "
        "Resume la conversación en español de forma clara, breve y neutral, "
        "usando entre 3 y 6 viñetas cortas (temas principales, acuerdos o conclusiones "
        "y preguntas pendientes si las hay). No inventes nada ni saludes."
    )
    try:
        resumen = await ask_ai(
            f"Resume estos {len(items)} mensajes recientes del grupo:\n\n{transcript}",
            system=system_prompt,
            max_tokens=500,
        )
    except Exception as exc:  # noqa: BLE001
        await reply_html(
            msg,
            "⚠️ No pude generar el resumen ahora mismo: "
            + html.escape(str(exc)[:140]),
        )
        return

    from remi.help_cards import header

    await reply_html(
        msg,
        header("RESUMEN CON IA", f"Últimos {len(items)} mensajes")
        + "\n\n<blockquote>"
        + html.escape(resumen.strip())
        + "</blockquote>",
    )


# -------------------------------- Limpiar BD --------------------------------

CLEAN_DB_TABLES: Dict[str, str] = {
    "advertencias": "warns",
    "stats": "stats",
    "actividad": "activity_daily",
    "filtros": "filters",
    "notas": "notes",
    "verificaciones": "verifications",
    "feedback": "feedback",
    "comandos": "disabled_commands",
    "bloqueos": "locks",
    "listanegra": "blacklist",
    "citas": "quotes",
    "afk": "afk",
    "solicitudes": "join_requests",
    "karma": "karma",
}


def _delete_chat_quotes(chat_id: int) -> None:
    db.execute(
        "DELETE FROM quote_votes WHERE quote_id IN (SELECT id FROM quotes WHERE chat_id = %s)",
        (chat_id,),
    )
    db.execute("DELETE FROM quote_packs WHERE chat_id = %s", (chat_id,))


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
            if nombre == "citas":
                _delete_chat_quotes(chat_id)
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
    if key == "citas":
        _delete_chat_quotes(chat_id)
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
        items = list(CLEAN_DB_TABLES.keys())
        filas = [
            [
                InlineKeyboardButton(
                    f"🧽 {nombre.capitalize()}",
                    callback_data=f"bd:{chat.id}:{nombre}",
                )
                for nombre in items[i : i + 2]
            ]
            for i in range(0, len(items), 2)
        ]
        filas.append(
            [InlineKeyboardButton("💣 Borrar TODO", callback_data=f"bd:{chat.id}:todo")]
        )
        from remi.help_cards import card, header

        await msg.reply_text(
            header("ADMINISTRACIÓN", "Limpiar registros del grupo")
            + "\n\n"
            + card(
                "⚠️ Acción irreversible",
                "Elige en los botones qué tabla quieres vaciar en este grupo.",
                mono=False,
            ),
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
    ahora = time.time()
    ultimo = _last_announce.get(chat.id, 0)
    transcurrido = ahora - ultimo
    if transcurrido < ANNOUNCE_COOLDOWN:
        faltan = max(1, int((ANNOUNCE_COOLDOWN - transcurrido + 59) // 60))
        await msg.reply_text(
            f"⏳ Espera {faltan} minuto(s) antes de publicar otro anuncio."
        )
        return
    _last_announce[chat.id] = ahora
    _trim_cache(_last_announce, _SETTINGS_CACHE_MAX)
    await reply_html(msg, f"📢 <b>Anuncio</b>\n\n{html.escape(texto)[:2500]}")
    users = await asyncio.to_thread(
        db.fetchall,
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
                  "fed_chats", "fed_bans", "verifications", "stats", "activity_daily"):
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

# ==============================================================================
# LÍMITE DE PETICIONES A TELEGRAM (RATE LIMITER)
# ==============================================================================
#
# Telegram permite ~20 MENSAJES por minuto en cada grupo y ~30 peticiones por
# segundo en total. El limitador que trae python-telegram-bot aplica el cupo del
# grupo a TODAS las llamadas que llevan chat_id —también a getChatMember, a
# aprobar solicitudes o a borrar mensajes—, así que en un grupo activo ese cupo
# se lo comen los envíos (bienvenidas, IA, filtros) y los comandos se quedan
# esperando detrás: era lo que hacía que /aceptar_todas tardara un montón en
# empezar a aceptar aunque el lote estuviera bien.
#
# Aquí el cupo del grupo se aplica SOLO a los métodos que envían contenido (la
# regla real de Telegram). Las consultas y la administración van por el cupo
# global; quien necesite salir de la cola de envíos puede pasar
# rate_limit_args="urgente" (se usa en el aviso de «lote en curso»).
_ENVIOS_GRUPO = ("send", "forward", "copy")
_GRUPOS_MAX = 300


class _Cubo:
    """Cubo de tokens: como mucho `tasa` acciones por `periodo` segundos."""

    def __init__(self, tasa: float, periodo: float):
        self.tasa = float(tasa)
        self.periodo = float(periodo)
        self.tokens = self.tasa
        self.ultimo = time.monotonic()
        self.candado = asyncio.Lock()

    async def adquirir(self) -> None:
        if self.tasa <= 0 or self.periodo <= 0:
            return  # sin límite
        async with self.candado:
            while True:
                ahora = time.monotonic()
                self.tokens = min(
                    self.tasa,
                    self.tokens + (ahora - self.ultimo) * self.tasa / self.periodo,
                )
                self.ultimo = ahora
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) * self.periodo / self.tasa)


class RateLimiterRemi(BaseRateLimiter):
    """Cupo global (30 pet/s) + cupo de envíos por grupo (20/min), y nada más.

    Las consultas (get_chat_member, aprobar solicitudes…) no se encolan detrás
    de los envíos, así que los comandos responden al momento.
    """

    def __init__(
        self,
        global_tasa: float = 30.0,
        global_periodo: float = 1.0,
        grupo_tasa: float = 20.0,
        grupo_periodo: float = 60.0,
    ) -> None:
        self._global = _Cubo(global_tasa, global_periodo)
        self._grupo_tasa = grupo_tasa
        self._grupo_periodo = grupo_periodo
        self._grupos: Dict[Any, _Cubo] = {}

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        self._grupos.clear()

    async def process_request(
        self, callback, args, kwargs, endpoint, data, rate_limit_args
    ):
        chat_id = data.get("chat_id") if isinstance(data, dict) else None
        prioridad = rate_limit_args == "urgente"
        es_envio = isinstance(endpoint, str) and endpoint.lower().startswith(_ENVIOS_GRUPO)
        cubo = None
        if chat_id is not None and es_envio and not prioridad:
            cubo = self._grupos.get(chat_id)
            if cubo is None:
                if len(self._grupos) >= _GRUPOS_MAX:
                    self._grupos.clear()
                cubo = _Cubo(self._grupo_tasa, self._grupo_periodo)
                self._grupos[chat_id] = cubo
        await self._global.adquirir()
        if cubo is not None:
            await cubo.adquirir()
        # Igual que pide la interfaz: se llama al callback y se devuelve su
        # resultado sin tocar las demás excepciones (un flood lo gestiona quien
        # llamó, que es quien sabe qué hacer con esa petición concreta).
        return await callback(*args, **kwargs)


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("Falta la variable de entorno TOKEN.")

    runner = await start_keepalive_server()

    try:
        # No iniciar el bot si el esquema no quedó listo: hacerlo ocultaría el
        # fallo y los comandos empezarían a fallar de forma intermitente.
        db.init_schema()
        logger.info(
            "Base de datos inicializada en %s",
            "PostgreSQL" if USE_POSTGRES else "SQLite local",
        )
    except Exception:
        logger.exception("No se pudo inicializar la base de datos; se cancela el arranque")
        await runner.cleanup()
        db.reset()
        raise
    builder = Application.builder().token(TOKEN)
    # Los updates se procesan UNO A UNO por defecto: si un handler se entretiene
    # (subir el vídeo de bienvenida, renderizar una cita, llamar a la IA…), todos
    # los demás esperan y un comando como /aceptar_todas puede tardar minutos en
    # ejecutarse. Con updates en paralelo se atienden al momento.
    builder = builder.concurrent_updates(24)
    # Limitador propio (ver arriba): el cupo del grupo solo cuenta los envíos,
    # así que los comandos no se quedan esperando detrás de las bienvenidas.
    builder = builder.rate_limiter(RateLimiterRemi())
    logger.info(
        "Rate limiter activado: 30 pet/s global · 20 envíos/min por grupo "
        "(consultas y administración sin cola de envíos)."
    )
    application = builder.build()

    # Comandos principales (nombres en español; el inglés queda como alias)
    application.add_handler(CommandHandler(["inicio", "start"], cmd_start))
    application.add_handler(CommandHandler(["ayuda", "help"], cmd_help))
    application.add_handler(CommandHandler(["privacidad", "privacy"], cmd_privacidad))
    application.add_handler(CallbackQueryHandler(on_callback))

    # Advertencias
    application.add_handler(CommandHandler(["advertir", "warn"], cmd_warn))
    application.add_handler(CommandHandler(["perdonar", "unwarn"], cmd_unwarn))
    application.add_handler(CommandHandler(["advertencias", "warns"], cmd_warns))
    application.add_handler(CommandHandler(["free", "liberar"], cmd_free))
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

    # Solicitudes de unión: el bot las registra para poder aprobarlas en lote.
    application.add_handler(ChatJoinRequestHandler(on_chat_join_request))
    application.add_handler(CallbackQueryHandler(on_join_batch_cancel, pattern=r"^jrcancel:-?\d+$"))

    # Reportes de testers: /feedback · /sugerir · /bug
    application.add_handler(
        CommandHandler(["feedback", "sugerir", "sugerencia", "bug"], cmd_feedback)
    )
    application.add_handler(
        CommandHandler(["feedback_destino", "feedback_topic"], cmd_feedback_destino)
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
    application.add_handler(
        CommandHandler(["casar", "marry", "matrimonio"], cmd_casar)
    )
    application.add_handler(
        CommandHandler(["divorciar", "divorce", "divorcio"], cmd_divorciar)
    )
    application.add_handler(
        CommandHandler(["relacion", "casados", "marryinfo"], cmd_relacion)
    )
    # IA gratis (texto e imágenes, ver remi/ai.py)
    application.add_handler(
        CommandHandler(["ia", "ai", "chatgpt", "preguntar", "ask"], cmd_ia)
    )
    application.add_handler(
        CommandHandler(["imagen", "img", "foto", "dalle"], cmd_imagen)
    )
    application.add_handler(
        CommandHandler(["chatbot", "remi_ia", "ia_auto"], cmd_chatbot)
    )
    application.add_handler(
        CommandHandler(["iaestado", "iastatus", "ia_info"], cmd_iaestado)
    )
    # AFK: /afk [motivo], atajo «brb», pantalla de ausencia y avisos de vuelta.
    application.add_handler(CommandHandler(["afk", "ausente", "brb"], cmd_afk))
    application.add_handler(
        MessageHandler(
            filters.ALL & ~filters.StatusUpdate.ALL, on_afk_message, block=False
        ),
        group=2,
    )
    # IA automática: responde cuando nombran a Remi. Va en su propio grupo (1)
    # para convivir con los filtros de texto (solo se ejecuta 1 handler por
    # grupo) y con block=False para no entretener al resto del bot.
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_remi_mention, block=False),
        group=1,
    )
    application.add_handler(CommandHandler(["karma", "rep", "reputacion"], cmd_karma))
    application.add_handler(CommandHandler(["topkarma", "karmatop", "reptop"], cmd_topkarma))
    application.add_handler(CommandHandler(["resumen", "summary", "tldr"], cmd_resumen))
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.ChatType.PRIVATE,
            on_karma_and_buffer,
            block=False,
        ),
        group=3,
    )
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

    # Solicitudes de unión (aceptar / rechazar todas de una vez)
    application.add_handler(
        CommandHandler(
            ["aceptar_todas", "acceptall", "aprobar_todas"], cmd_accept_all
        )
    )
    application.add_handler(
        CommandHandler(["rechazar_todas", "declineall"], cmd_decline_all)
    )
    application.add_handler(
        CommandHandler(
            ["solicitudes", "joinrequests", "solicitudes_union"], cmd_join_requests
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

    # Federaciones (flujo simple: /federacion + /fedban /fedunban)
    application.add_handler(
        CommandHandler(["federacion", "fed"], cmd_federacion)
    )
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
        CommandHandler(
            ["citasfrecuencia", "citas_freq", "qgab"], cmd_citas_frecuencia
        )
    )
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
    application.add_handler(CommandHandler(["ranking", "top", "stats", "estadisticas"], cmd_ranking))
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
    # Sin allowed_updates Telegram no envía las solicitudes de unión
    # (chat_join_request); al declararlas mantenemos todo lo que el bot ya
    # recibía y sumamos las solicitudes de unión.
    drop_pending = os.getenv("DROP_PENDING_UPDATES", "false").strip().lower() in ("1", "true", "yes")
    await application.updater.start_polling(
        drop_pending_updates=drop_pending,
        allowed_updates=[
            "message",
            "edited_message",
            "channel_post",
            "edited_channel_post",
            "inline_query",
            "chosen_inline_result",
            "callback_query",
            "shipping_query",
            "pre_checkout_query",
            "poll",
            "poll_answer",
            "my_chat_member",
            "chat_join_request",
        ],
    )
    bot_state.bot = application.bot
    await setup_bot_commands(application.bot)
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
        try:
            # Primero detener la entrada y el procesamiento de updates; así no
            # quedan contadores nuevos en memoria después del último volcado.
            await application.updater.stop()
            await application.stop()
        finally:
            try:
                flush_stats()
                flush_command_usage()
            except Exception:
                logger.exception("No pude guardar todas las estadísticas al cerrar")
            try:
                await application.shutdown()
            finally:
                for coro, label in (
                    (close_ai_session(), "close_ai_session"),
                    (runner.cleanup(), "runner.cleanup"),
                ):
                    try:
                        await coro
                    except Exception:  # noqa: BLE001
                        logger.exception("Error cerrando %s", label)
                try:
                    db.reset()
                except Exception:  # noqa: BLE001
                    logger.exception("Error cerrando la base de datos")
