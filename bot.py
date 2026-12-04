import asyncio
import logging
import os
import random
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web
import psycopg
from psycopg.rows import dict_row
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TOKEN = os.getenv("TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))
WELCOME_VIDEO_PATH = os.getenv("WELCOME_VIDEO_PATH", "welcome.mp4")
WELCOME_GIF_PATH = os.getenv("WELCOME_GIF_PATH", "welcome.gif")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/TheBestOne_77")

USE_POSTGRES = bool(DATABASE_URL)

# ==============================================================================
# 1. CAPA DE BASE DE DATOS (NEON POSTGRES + FALLBACK SQLITE LOCAL)
# ==============================================================================

class Database:
    def __init__(self, db_url: str = "", sqlite_path: str = "bot_local.db"):
        self.db_url = db_url
        self.sqlite_path = sqlite_path
        self.use_pg = bool(db_url)

    def _pg_conn(self):
        return psycopg.connect(self.db_url, row_factory=dict_row)

    def _sqlite_conn(self):
        conn = sqlite3.connect(self.sqlite_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _adapt_sql(self, sql: str) -> str:
        if self.use_pg:
            return sql
        return sql.replace("%s", "?")

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        query = self._adapt_sql(sql)
        if self.use_pg:
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                conn.commit()
        else:
            with self._sqlite_conn() as conn:
                conn.execute(query, params)
                conn.commit()

    def fetchone(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> Optional[Dict[str, Any]]:
        query = self._adapt_sql(sql)
        if self.use_pg:
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    row = cur.fetchone()
                    return dict(row) if row else None
        else:
            with self._sqlite_conn() as conn:
                cur = conn.execute(query, params)
                row = cur.fetchone()
                return dict(row) if row else None

    def fetchall(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> List[Dict[str, Any]]:
        query = self._adapt_sql(sql)
        if self.use_pg:
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                    rows = cur.fetchall()
                    return [dict(r) for r in rows]
        else:
            with self._sqlite_conn() as conn:
                cur = conn.execute(query, params)
                rows = cur.fetchall()
                return [dict(r) for r in rows]

    def init_schema(self) -> None:
        if self.use_pg:
            statements = [
                """
                CREATE TABLE IF NOT EXISTS chat_settings (
                    chat_id BIGINT PRIMARY KEY,
                    lang TEXT DEFAULT 'es',
                    rules TEXT DEFAULT '',
                    welcome TEXT DEFAULT '',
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

db = Database(DATABASE_URL)

# ==============================================================================
# 2. CATÁLOGO DE MÓDULOS DE REMI EN ESPAÑOL
# ==============================================================================

FUNCTION_PAGES: List[List[str]] = [
    [
        "Nube",
        "Conectar",
        "Países",
        "Parejas",
        "Desactivar",
        "Limpiar BD",
        "Desarrolladores",
        "Extras",
        "Canal Obligatorio",
        "Filtros",
        "Federaciones",
        "Fuentes",
        "Diversión",
        "Grupo",
        "Información",
    ],
    [
        "Idioma",
        "Registros",
        "Logos",
        "Bloqueos",
        "Memes",
        "Silenciar",
        "NSFW",
        "Modo Nocturno",
        "Notas",
        "Creador",
        "Purgar",
        "Citas",
        "Reportes",
        "Reglas",
        "Música",
    ],
    [
        "Stickers",
        "Administradores",
        "Sudos",
        "Comprimir",
        "Hora",
        "Traductor",
        "Verdad o Reto",
        "Mencionar Todos",
        "Herramientas",
        "Wikipedia",
        "Texto a Página",
        "Advertencias",
        "Bienvenida",
        "Clima",
        "ZIP",
    ],
]

FAQ_TEXT = (
    "❓ <b>Preguntas frecuentes (FAQ)</b>\n\n"
    "<b>&gt; /start</b> — Ya estamos listos por aquí, todo en orden ✓.\n"
    "<b>&gt; /help</b> — Revisa los módulos y comandos disponibles.\n"
    "<b>&gt; En privado</b> — Te muestro la ayuda completa directa en el chat.\n"
    "<b>&gt; En grupo</b> — Te mando un acceso directo al privado para ver los módulos."
)

MODULE_DESCRIPTIONS: Dict[str, str] = {
    "FAQ": FAQ_TEXT,
    "Nube": "Procesamiento o carga de imágenes en la nube.",
    "Conectar": "Conectar y administrar grupos de forma remota desde el chat privado.",
    "Países": "Información de países: bandera, código, moneda y zona horaria.",
    "Parejas": "Emparejamiento aleatorio diario ('shippeo') entre miembros del grupo.",
    "Desactivar": "Activar o desactivar comandos específicos dentro de un grupo.",
    "Limpiar BD": "Limpieza y mantenimiento de registros del chat.",
    "Desarrolladores": "Información y comandos de desarrolladores del bot.",
    "Extras": "Utilidades y comandos extra del bot.",
    "Canal Obligatorio": "Exigir suscripción a un canal antes de interactuar.",
    "Filtros": "Respuestas automáticas ante palabras o frases clave (`/filter`, `/stop`).",
    "Federaciones": "Moderación compartida/federada entre grupos.",
    "Fuentes": "Transformar texto plano en fuentes estilizadas Unicode.",
    "Diversión": "Comandos de diversión, bromas y reacciones sociales.",
    "Grupo": "Ajustes generales y permisos del grupo.",
    "Información": "Información de usuario, chat o archivo.",
    "Idioma": "Cambiar el idioma de las respuestas del bot.",
    "Registros": "Registrar acciones de moderación en un canal de registros.",
    "Logos": "Generar imágenes/logos con texto estilizado.",
    "Bloqueos": "Bloquear tipos de contenido (enlaces, stickers, media, etc.).",
    "Memes": "Generar memes con texto sobre imágenes o GIFs.",
    "Silenciar": "Silenciar o quitar el silencio a usuarios (`/mute`, `/unmute`).",
    "NSFW": "Comandos y reacciones marcados para adultos/NSFW (incluye GIF + texto).",
    "Modo Nocturno": "Modo nocturno para restringir el chat por horarios.",
    "Notas": "Guardar y consultar notas rápidas (`/save`, `/get`, `/notes`).",
    "Creador": "Funciones exclusivas del creador del grupo.",
    "Purgar": "Borrado masivo de mensajes a partir de un mensaje respondido.",
    "Citas": "Convertir mensajes en stickers tipo cita con avatar y nombre.",
    "Reportes": "Reportar mensajes o usuarios a los administradores.",
    "Reglas": "Ver o configurar las reglas del grupo (`/rules`, `/setrules`).",
    "Música": "Buscar y enviar música/canciones.",
    "Stickers": "Clonar (`kang`) y gestionar paquetes de stickers.",
    "Administradores": "Listar administradores y creador del grupo.",
    "Sudos": "Permisos y comandos de usuarios sudo del bot.",
    "Comprimir": "Comprimir o reducir el tamaño de stickers/imágenes.",
    "Hora": "Consultar hora y zona horaria.",
    "Traductor": "Traducir textos entre idiomas.",
    "Verdad o Reto": "Juego de Verdad o Reto para grupos.",
    "Mencionar Todos": "Mencionar a los miembros del grupo en anuncios.",
    "Herramientas": "Herramientas rápidas del día a día.",
    "Wikipedia": "Buscar resúmenes en Wikipedia.",
    "Texto a Página": "Generar texto escrito a mano/página.",
    "Advertencias": "Advertencias por usuario con sanción automática (`/warn`).",
    "Bienvenida": "Mensajes de bienvenida y despedida (`/setwelcome`).",
    "Clima": "Consultar el clima actual por ciudad.",
    "ZIP": "Comprimir o descomprimir archivos ZIP.",
}

# ==============================================================================
# 3. MOTOR DE ACCIONES / REACCIONES CON GIF + TEXTO (INCLUYE NSFW / /cum)
# ==============================================================================

ACTION_COMMANDS: Dict[str, Dict[str, Any]] = {
    "cum": {
        "nsfw": True,
        "gifs": [
            "https://media.giphy.com/media/v1.Y2lkPTc5MGI3NjEx/giphy.gif",
        ],
        "texts": [
            "💦 <b>{actor}</b> se vino sobre <b>{target}</b>.",
            "🔥 <b>{actor}</b> le dio todo a <b>{target}</b> sin aviso.",
        ],
    },
    "hug": {
        "nsfw": False,
        "gifs": [
            "https://media.giphy.com/media/od5H3PmEG5EVq/giphy.gif",
        ],
        "texts": [
            "🤗 <b>{actor}</b> le dio un abrazo bien fuerte a <b>{target}</b>.",
        ],
    },
    "slap": {
        "nsfw": False,
        "gifs": [
            "https://media.giphy.com/media/Gf3AUz3eBNbTW/giphy.gif",
        ],
        "texts": [
            "👋 <b>{actor}</b> le soltó una cachetada a <b>{target}</b>.",
        ],
    },
}

def build_welcome_text(first_name: Optional[str] = None) -> str:
    nombre = first_name or "usuario"
    return (
        f"¡Hola, {nombre}! Soy <b>Remi</b> ✨\n\n"
        "Soy un bot diseñado para ayudarte a administrar y moderar tus grupos de forma simple y rápida.\n\n"
        "Presiona el botón <b>Funciones</b> para explorar los módulos y opciones disponibles."
    )

def build_functions_text(first_name: Optional[str] = None, page: int = 0) -> str:
    saludo = (
        f"¡Hola, {first_name}! Soy <b>Remi</b> ✨"
        if first_name
        else "✨ <b>Remi — Funciones del bot</b>"
    )
    pagina_tag = f"\n<i>Página {page + 1} de {len(FUNCTION_PAGES)}</i>"
    return (
        f"{saludo}{pagina_tag}\n\n"
        "Selecciona un módulo para ver su descripción o usa las flechas para navegar."
    )

def build_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Soporte", url=SUPPORT_URL),
                InlineKeyboardButton("FAQ", callback_data="mod:0:FAQ"),
            ],
            [
                InlineKeyboardButton("Funciones", callback_data="funcs:0"),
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
                InlineKeyboardButton(mod, callback_data=f"mod:{page}:{mod}")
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

def ensure_chat(chat_id: int) -> Dict[str, Any]:
    row = db.fetchone("SELECT * FROM chat_settings WHERE chat_id = %s", (chat_id,))
    if not row:
        db.execute(
            "INSERT INTO chat_settings (chat_id) VALUES (%s)", (chat_id,)
        )
        row = db.fetchone("SELECT * FROM chat_settings WHERE chat_id = %s", (chat_id,))
    return row or {"chat_id": chat_id, "warn_limit": 3, "nsfw_enabled": False}

def is_command_disabled(chat_id: int, cmd: str) -> bool:
    row = db.fetchone(
        "SELECT 1 FROM disabled_commands WHERE chat_id = %s AND command = %s",
        (chat_id, cmd.lower()),
    )
    return bool(row)

def resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    msg = update.effective_message
    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return u.first_name or u.username or str(u.id)
    if context.args:
        return " ".join(context.args)
    return "alguien del chat"

# ==============================================================================
# 4. HANDLERS DE COMANDOS Y CALLBACKS
# ==============================================================================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    user = update.effective_user
    caption = build_welcome_text(user.first_name if user else None)
    markup = build_start_keyboard()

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
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data
    user = query.from_user
    try:
        if data == "start":
            await query.answer()
            await _update_menu_message(
                query,
                build_welcome_text(user.first_name if user else None),
                reply_markup=build_start_keyboard(),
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
                desc = MODULE_DESCRIPTIONS.get(mod_name, "Módulo disponible en el bot.")
                text = f"📦 <b>{mod_name}</b>\n\n{desc}"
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

async def cmd_warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    if is_command_disabled(chat.id, "warn"):
        return
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("Responde al mensaje de un usuario para advertirlo.")
        return

    settings = ensure_chat(chat.id)
    limit = int(settings.get("warn_limit") or 3)
    target = msg.reply_to_message.from_user

    row = db.fetchone(
        "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
        (chat.id, target.id),
    )
    new_count = (int(row["count"]) if row else 0) + 1
    db.execute(
        """
        INSERT INTO warns (chat_id, user_id, count) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, user_id) DO UPDATE SET count = EXCLUDED.count
        """,
        (chat.id, target.id, new_count),
    )

    if new_count >= limit:
        db.execute(
            "DELETE FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, target.id),
        )
        try:
            await chat.ban_member(target.id)
            await msg.reply_text(
                f"🚫 <b>{target.first_name}</b> alcanzó {new_count}/{limit} advertencias y fue expulsado.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            await msg.reply_text(f"No pude expulsar al usuario: {exc}")
    else:
        await msg.reply_text(
            f"⚠️ <b>{target.first_name}</b> tiene <b>{new_count}/{limit}</b> advertencias.",
            parse_mode=ParseMode.HTML,
        )

async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or len(context.args) < 2:
        await msg.reply_text("Uso: /save <nombre_nota> <contenido>")
        return
    name = context.args[0].lower()
    content = msg.text.split(None, 2)[2]
    db.execute(
        """
        INSERT INTO notes (chat_id, name, content) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, name) DO UPDATE SET content = EXCLUDED.content
        """,
        (chat.id, name, content),
    )
    await msg.reply_text(f"📝 Nota <code>{name}</code> guardada.", parse_mode=ParseMode.HTML)

async def cmd_get(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not context.args:
        await msg.reply_text("Uso: /get <nombre_nota>")
        return
    name = context.args[0].lower()
    row = db.fetchone(
        "SELECT content FROM notes WHERE chat_id = %s AND name = %s",
        (chat.id, name),
    )
    if not row:
        await msg.reply_text("Esa nota no existe en este chat.")
        return
    await msg.reply_text(row["content"])

async def cmd_filter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or len(context.args) < 2:
        await msg.reply_text("Uso: /filter <palabra_clave> <respuesta>")
        return
    keyword = context.args[0].lower()
    reply = msg.text.split(None, 2)[2]
    db.execute(
        """
        INSERT INTO filters (chat_id, keyword, reply) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, keyword) DO UPDATE SET reply = EXCLUDED.reply
        """,
        (chat.id, keyword, reply),
    )
    await msg.reply_text(f"✅ Filtro <code>{keyword}</code> guardado.", parse_mode=ParseMode.HTML)

async def cmd_nsfw_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    ensure_chat(chat.id)
    arg = (context.args[0].lower() if context.args else "").strip()
    enabled = arg in ("on", "true", "1", "activar")
    val = enabled if USE_POSTGRES else int(enabled)
    db.execute(
        "UPDATE chat_settings SET nsfw_enabled = %s WHERE chat_id = %s",
        (val, chat.id),
    )
    estado = "activado" if enabled else "desactivado"
    await msg.reply_text(f"🔞 Módulo NSFW {estado} en este chat.")

async def cmd_action_gif(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or not msg.text:
        return

    raw_cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
    if is_command_disabled(chat.id, raw_cmd):
        return

    cfg = ACTION_COMMANDS.get(raw_cmd)
    if not cfg:
        return

    if cfg.get("nsfw"):
        settings = ensure_chat(chat.id)
        if not bool(settings.get("nsfw_enabled")):
            await msg.reply_text(
                "🔞 Los comandos NSFW están desactivados en este chat. Usa <code>/nsfw on</code> para activarlos.",
                parse_mode=ParseMode.HTML,
            )
            return

    actor = user.first_name or user.username or str(user.id)
    target = resolve_target(update, context)
    caption_tpl = random.choice(cfg["texts"])
    caption = caption_tpl.format(actor=actor, target=target)
    gif = random.choice(cfg["gifs"])

    await msg.reply_animation(
        animation=gif,
        caption=caption,
        parse_mode=ParseMode.HTML,
    )

async def on_text_filters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not msg.text or msg.text.startswith("/"):
        return

    text_lower = msg.text.lower()
    rows = db.fetchall(
        "SELECT keyword, reply FROM filters WHERE chat_id = %s", (chat.id,)
    )
    for row in rows:
        if row["keyword"] in text_lower:
            await msg.reply_text(row["reply"])
            break

# ==============================================================================
# 5. SERVIDOR HTTP PARA RENDER + UPTIMEROBOT Y ARRANQUE DEL BOT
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

async def main() -> None:
    if not TOKEN:
        raise RuntimeError("Falta la variable de entorno TOKEN.")

    db.init_schema()
    logger.info(
        "Base de datos inicializada en %s",
        "Neon PostgreSQL" if USE_POSTGRES else "SQLite local",
    )

    runner = await start_keepalive_server()
    application = Application.builder().token(TOKEN).build()

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CallbackQueryHandler(on_callback))

    application.add_handler(CommandHandler("warn", cmd_warn))
    application.add_handler(CommandHandler("save", cmd_save))
    application.add_handler(CommandHandler("get", cmd_get))
    application.add_handler(CommandHandler("filter", cmd_filter))
    application.add_handler(CommandHandler("nsfw", cmd_nsfw_toggle))

    for action_name in ACTION_COMMANDS:
        application.add_handler(CommandHandler(action_name, cmd_action_gif))

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_filters)
    )

    await application.initialize()
    await application.start()
    await application.updater.start_polling(drop_pending_updates=True)
    logger.info("Bot iniciado correctamente.")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
