import asyncio
import html
import logging
import os
import random
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web
import psycopg
from psycopg.rows import dict_row
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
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

    def ensure_column(self, table: str, column_def: str) -> None:
        """Agrega una columna si no existe (compatible con Postgres y SQLite)."""
        col_name = column_def.split()[0]
        try:
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")
        except Exception as exc:  # la columna ya existe
            logger.debug("Migración %s.%s: %s", table, col_name, exc)

db = Database(DATABASE_URL)

# ==============================================================================
# 2. CATÁLOGO DE MÓDULOS DE REMI EN ESPAÑOL
# ==============================================================================

# Cada módulo declara su estado real en el bot:
#   "done" -> disponible, documenta sus comandos reales
#   "soon" -> próximamente
# Así el panel de ayuda nunca promete algo que no existe.

MODULES: Dict[str, Dict[str, Any]] = {
    # ------------------------- Página 1 -------------------------
    "Nube": {
        "emoji": "☁️",
        "status": "soon",
        "desc": "Procesamiento y carga de imágenes en la nube.",
    },
    "Conectar": {
        "emoji": "🔗",
        "status": "soon",
        "desc": "Conectar y administrar grupos de forma remota desde tu chat privado.",
    },
    "Países": {
        "emoji": "🌍",
        "status": "soon",
        "desc": "Información de países: bandera, código, moneda y zona horaria.",
    },
    "Parejas": {
        "emoji": "💘",
        "status": "soon",
        "desc": "Emparejamiento aleatorio diario (shippeo) entre miembros del grupo.",
    },
    "Desactivar": {
        "emoji": "🚫",
        "status": "soon",
        "desc": "Activar o desactivar comandos específicos dentro de un grupo.",
    },
    "Limpiar BD": {
        "emoji": "🧽",
        "status": "soon",
        "desc": "Limpieza y mantenimiento de los registros del chat.",
    },
    "Desarrolladores": {
        "emoji": "👨‍💻",
        "status": "soon",
        "desc": "Información y comandos exclusivos para los desarrolladores del bot.",
    },
    "Extras": {
        "emoji": "🎁",
        "status": "soon",
        "desc": "Utilidades y comandos extra del bot.",
    },
    "Canal Obligatorio": {
        "emoji": "📢",
        "status": "soon",
        "desc": "Exigir la suscripción a un canal antes de poder interactuar en el grupo.",
    },
    "Filtros": {
        "emoji": "🔍",
        "status": "done",
        "desc": "Respuestas automáticas: cuando alguien escriba la palabra clave, el bot contesta solo.",
        "commands": [
            (
                "/filtro [palabra] [respuesta]",
                "Crea o actualiza un filtro. Si respondes a un mensaje, ese mensaje será la respuesta.",
            ),
        ],
        "examples": "/filtro hola ¡Hola! ¿Cómo estás?\n/filtro reglas Recuerda leer /reglas",
    },
    "Federaciones": {
        "emoji": "🏛️",
        "status": "soon",
        "desc": "Moderación compartida entre varios grupos: un baneo vale para todos.",
    },
    "Fuentes": {
        "emoji": "✒️",
        "status": "soon",
        "desc": "Transformar texto plano en fuentes estilizadas Unicode.",
    },
    "Diversión": {
        "emoji": "🎉",
        "status": "done",
        "desc": "Comandos de reacciones con GIF para animar el chat.",
        "commands": [
            ("/abrazar [@usuario]", "Manda un GIF de abrazo. Funciona respondiendo a un mensaje."),
            ("/cachetear [@usuario]", "Manda un GIF de cachetada. También con respuesta."),
        ],
        "examples": "/abrazar @amigo",
    },
    "Grupo": {
        "emoji": "👥",
        "status": "soon",
        "desc": "Ajustes generales y permisos del grupo.",
    },
    "Información": {
        "emoji": "ℹ️",
        "status": "soon",
        "desc": "Información de usuario, chat o archivo.",
    },
    # ------------------------- Página 2 -------------------------
    "Idioma": {
        "emoji": "🌐",
        "status": "soon",
        "desc": "Cambiar el idioma de las respuestas del bot.",
    },
    "Registros": {
        "emoji": "📋",
        "status": "soon",
        "desc": "Registrar todas las acciones de moderación en un canal de registros.",
    },
    "Logos": {
        "emoji": "🎨",
        "status": "soon",
        "desc": "Generar imágenes y logos con texto estilizado.",
    },
    "Bloqueos": {
        "emoji": "🔒",
        "status": "soon",
        "desc": "Bloquear tipos de contenido en el grupo: enlaces, stickers, mensajes reenviados, etc.",
    },
    "Memes": {
        "emoji": "😂",
        "status": "soon",
        "desc": "Generar memes con texto sobre imágenes o GIFs.",
    },
    "Sanciones": {
        "emoji": "🔨",
        "status": "done",
        "desc": "Mantén el orden: expulsa, banea o silencia a cualquier usuario, con duración y motivo.",
        "commands": [
            ("/banear [duración] [motivo]", "Banea al usuario y borra sus mensajes recientes. Con duración: /banear 1d"),
            ("/desbanear", "Permite que el usuario vuelva a entrar al grupo."),
            ("/expulsar [motivo]", "Lo saca del grupo sin bloquearlo."),
            ("/silenciar [duración] [motivo]", "Le quita el permiso de escribir."),
            ("/quitar_silencio", "Le devuelve el permiso de escribir."),
        ],
        "examples": "/silenciar 1d spam\n/banear @usuario publicidad constante",
    },
    "NSFW": {
        "emoji": "🔞",
        "status": "done",
        "desc": "Comandos de reacciones para adultos. Cada grupo decide si los activa.",
        "commands": [
            ("/modo_adulto on|off", "Activa o desactiva los comandos para adultos en este grupo."),
        ],
        "examples": "/modo_adulto on",
    },
    "Modo Nocturno": {
        "emoji": "🌙",
        "status": "soon",
        "desc": "Silenciar el grupo automáticamente por horarios (por ejemplo, de noche).",
    },
    "Notas": {
        "emoji": "📝",
        "status": "done",
        "desc": "Guarda información importante del grupo y recuperala cuando la necesites.",
        "commands": [
            ("/guardar [nombre] [texto]", "Guarda una nota. Si respondes a un mensaje, guarda ese mensaje."),
            ("/nota [nombre]", "Muestra la nota guardada."),
        ],
        "examples": "/guardar horarios Lunes a viernes de 9 a 18\n/nota horarios",
    },
    "Creador": {
        "emoji": "👑",
        "status": "soon",
        "desc": "Funciones exclusivas del creador del grupo.",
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
        "status": "soon",
        "desc": "Convertir mensajes en stickers tipo cita con avatar y nombre.",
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
    "Música": {
        "emoji": "🎵",
        "status": "soon",
        "desc": "Buscar y enviar música o canciones.",
    },
    # ------------------------- Página 3 -------------------------
    "Stickers": {
        "emoji": "🖼️",
        "status": "soon",
        "desc": "Clonar stickers (kang) y gestionar paquetes propios.",
    },
    "Administradores": {
        "emoji": "🛡️",
        "status": "soon",
        "desc": "Listar los administradores y el creador del grupo.",
    },
    "Sudos": {
        "emoji": "🔑",
        "status": "soon",
        "desc": "Permisos y comandos de los usuarios sudo del bot.",
    },
    "Comprimir": {
        "emoji": "🗜️",
        "status": "soon",
        "desc": "Comprimir o reducir el tamaño de stickers e imágenes.",
    },
    "Hora": {
        "emoji": "⏰",
        "status": "soon",
        "desc": "Consultar la hora y la zona horaria.",
    },
    "Traductor": {
        "emoji": "🈶",
        "status": "soon",
        "desc": "Traducir textos entre idiomas.",
    },
    "Verdad o Reto": {
        "emoji": "🎲",
        "status": "soon",
        "desc": "Juego de Verdad o Reto para animar el grupo.",
    },
    "Mencionar Todos": {
        "emoji": "📣",
        "status": "soon",
        "desc": "Mencionar a todos los miembros del grupo en los anuncios.",
    },
    "Herramientas": {
        "emoji": "🧰",
        "status": "soon",
        "desc": "Herramientas rápidas del día a día.",
    },
    "Wikipedia": {
        "emoji": "📚",
        "status": "soon",
        "desc": "Buscar resúmenes de Wikipedia sin salir del chat.",
    },
    "Texto a Página": {
        "emoji": "📄",
        "status": "soon",
        "desc": "Generar texto escrito a mano sobre una página.",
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
    "Clima": {
        "emoji": "⛅",
        "status": "soon",
        "desc": "Consultar el clima actual por ciudad.",
    },
    "ZIP": {
        "emoji": "📦",
        "status": "soon",
        "desc": "Comprimir o descomprimir archivos ZIP.",
    },
}

# Páginas del menú de funciones (nombre exacto de los módulos de arriba).
FUNCTION_PAGES: List[List[str]] = [
    [
        "Nube", "Conectar", "Países", "Parejas", "Desactivar",
        "Limpiar BD", "Desarrolladores", "Extras", "Canal Obligatorio",
        "Filtros", "Federaciones", "Fuentes", "Diversión", "Grupo", "Información",
    ],
    [
        "Idioma", "Registros", "Logos", "Bloqueos", "Memes",
        "Sanciones", "NSFW", "Modo Nocturno", "Notas", "Creador",
        "Purgar", "Citas", "Reportes", "Reglas", "Música",
    ],
    [
        "Stickers", "Administradores", "Sudos", "Comprimir", "Hora",
        "Traductor", "Verdad o Reto", "Mencionar Todos", "Herramientas", "Wikipedia",
        "Texto a Página", "Advertencias", "Bienvenida", "Clima", "ZIP",
    ],
]

FAQ_TEXT = (
    "❓ <b>Preguntas frecuentes</b>\n\n"
    "<b>¿Cómo veo todos los comandos?</b>\n"
    "Toca el botón <b>📋 Comandos</b> del inicio o escribe /ayuda.\n\n"
    "<b>¿Funciona en privado?</b>\n"
    "En privado te muestro la ayuda completa. En grupo te dejo un acceso directo.\n\n"
    "<b>¿Necesito dar permisos al bot?</b>\n"
    "Sí: sin ser administrador no puede banear, silenciar ni borrar mensajes.\n\n"
    "<b>¿Puedo restringir comandos de este bot?</b>\n"
    "Pronto con el módulo <b>Desactivar</b>. 🔜"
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
                lines.append(f"• <code>{cmd}</code>")
                lines.append(f"   <i>{ayuda}</i>")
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
        "📋 <b>Comandos disponibles</b>\n\n"
        "🔨 <b>Moderación</b>\n"
        "<code>/banear</code> · <code>/desbanear</code> · <code>/expulsar</code>\n"
        "<code>/silenciar</code> · <code>/quitar_silencio</code>\n\n"
        "⚠️ <b>Advertencias</b>\n"
        "<code>/advertir</code> · <code>/perdonar</code>\n"
        "<code>/advertencias</code> · <code>/limite_advertencias</code>\n\n"
        "🗑️ <b>Limpieza</b>\n"
        "<code>/limpiar</code>\n\n"
        "📜 <b>Reglas y bienvenida</b>\n"
        "<code>/reglas</code> · <code>/poner_reglas</code> · <code>/borrar_reglas</code>\n"
        "<code>/poner_bienvenida</code> · <code>/borrar_bienvenida</code>\n"
        "<code>/poner_despedida</code> · <code>/borrar_despedida</code>\n\n"
        "📝 <b>Notas y filtros</b>\n"
        "<code>/guardar</code> · <code>/nota</code> · <code>/filtro</code>\n\n"
        "🚨 <b>Ayuda</b>\n"
        "<code>/reportar</code> — menciona a los administradores\n\n"
        "💡 <b>Truco:</b> responde al mensaje del usuario para aplicar la acción, "
        "o escribe su <code>@usuario</code> o ID.\n"
        "Las duraciones aceptan <code>30m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>."
    )

# ==============================================================================
# 3. MOTOR DE ACCIONES / REACCIONES CON GIF + TEXTO (INCLUYE NSFW / /cum)
# ==============================================================================

ACTION_COMMANDS: Dict[str, Dict[str, Any]] = {
    "correrse": {
        "aliases": ["cum"],
        "nsfw": True,
        "gifs": [
            "https://media.giphy.com/media/v1.Y2lkPTc5MGI3NjEx/giphy.gif",
        ],
        "texts": [
            "💦 <b>{actor}</b> se vino sobre <b>{target}</b>.",
            "🔥 <b>{actor}</b> le dio todo a <b>{target}</b> sin aviso.",
        ],
    },
    "abrazar": {
        "aliases": ["hug"],
        "nsfw": False,
        "gifs": [
            "https://media.giphy.com/media/od5H3PmEG5EVq/giphy.gif",
        ],
        "texts": [
            "🤗 <b>{actor}</b> le dio un abrazo bien fuerte a <b>{target}</b>.",
        ],
    },
    "cachetear": {
        "aliases": ["slap"],
        "nsfw": False,
        "gifs": [
            "https://media.giphy.com/media/Gf3AUz3eBNbTW/giphy.gif",
        ],
        "texts": [
            "👋 <b>{actor}</b> le soltó una cachetada a <b>{target}</b>.",
        ],
    },
}

# Alias en inglés para no romper hábitos o enlaces antiguos.
ACTION_ALIASES: Dict[str, str] = {
    alias: name
    for name, cfg in ACTION_COMMANDS.items()
    for alias in cfg.get("aliases", [])
}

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
        "Toca <b>Funciones</b> para explorar los módulos o "
        "<b>Comandos</b> para ver la lista rápida."
    )

def build_functions_text(first_name: Optional[str] = None, page: int = 0) -> str:
    saludo = (
        f"✨ <b>¡Hola, {html.escape(first_name)}!</b>"
        if first_name
        else "📚 <b>Remi — Centro de funciones</b>"
    )
    return (
        f"{saludo}\n"
        f"<i>Página {page + 1} de {len(FUNCTION_PAGES)}</i>\n\n"
        "Toca un módulo para ver <b>qué hace</b> y <b>cómo se usa</b>.\n\n"
        "✅ <i>Disponible</i>   ·   🔜 <i>Próximamente</i>"
    )

def build_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🛠 Soporte", url=SUPPORT_URL),
                InlineKeyboardButton("❓ FAQ", callback_data="mod:0:FAQ"),
            ],
            [
                InlineKeyboardButton("📋 Comandos", callback_data="comandos"),
                InlineKeyboardButton("✨ Funciones", callback_data="funcs:0"),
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
# 4. PERMISOS Y MODERACIÓN (ban / kick / mute / warn / reglas / bienvenida)
# ==============================================================================

SUDO_USERS: set = {
    int(x)
    for x in os.getenv("SUDO_USERS", "").replace(" ", "").split(",")
    if x.strip().lstrip("-").isdigit()
}

DURATION_RE = re.compile(r"^(?:\d+\s*[smhdw]\s*)+$", re.IGNORECASE)
DURATION_PART_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
MAX_RESTRICTION = timedelta(days=366)

USAGE_TARGET = (
    "👤 <b>Uso:</b> responde al mensaje del usuario o indica "
    "<code>@usuario</code> / <b>ID</b>.\n"
    "Ejemplos: <code>/banear</code>, <code>/silenciar 1d spam</code>, "
    "<code>/expulsar @usuario motivo</code>"
)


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
    user = update.effective_user
    if not chat or not user:
        return False
    if user.id in SUDO_USERS:
        return True
    try:
        member = await chat.get_member(user.id)
    except TelegramError:
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


async def is_admin_member(chat, user_id: int) -> bool:
    if user_id in SUDO_USERS:
        return True
    try:
        member = await chat.get_member(user_id)
    except TelegramError:
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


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
    dur_txt = f" durante <b>{format_duration(duration)}</b>" if duration else ""
    motivo_txt = f"\nMotivo: <i>{html.escape(reason)}</i>" if reason else ""
    name = html.escape(target_name)

    try:
        if action == "ban":
            await chat.ban_member(target_id, revoke_messages=True, until_date=until)
            text = f"🚫 <b>{name}</b> fue baneado{dur_txt}.{motivo_txt}"
        elif action == "unban":
            await chat.unban_member(target_id, only_if_banned=True)
            text = f"✅ <b>{name}</b> fue desbaneado."
        elif action == "kick":
            await chat.ban_member(target_id)
            await chat.unban_member(target_id, only_if_banned=True)
            text = f"👢 <b>{name}</b> fue expulsado del grupo.{motivo_txt}"
        elif action == "mute":
            await chat.restrict_member(
                target_id, permissions=MUTE_PERMISSIONS, until_date=until
            )
            text = f"🔇 <b>{name}</b> fue silenciado{dur_txt}.{motivo_txt}"
        else:  # unmute
            await chat.restrict_member(target_id, permissions=UNMUTE_PERMISSIONS)
            text = f"🔊 <b>{name}</b> ya puede escribir de nuevo."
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
    ensure_chat(chat.id)
    db.execute(
        "UPDATE chat_settings SET warn_limit = %s WHERE chat_id = %s",
        (new_limit, chat.id),
    )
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
            logger.warning("No pude borrar %s mensajes: %s", len(chunk), exc)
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
    ensure_chat(chat.id)
    db.execute("UPDATE chat_settings SET rules = %s WHERE chat_id = %s", (content, chat.id))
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
    await reply_html(msg, f"📜 <b>Reglas de {html.escape(chat.title or 'este grupo')}</b>\n\n{rules}")


@admin_only
async def cmd_clearrules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    db.execute("UPDATE chat_settings SET rules = '' WHERE chat_id = %s", (chat.id,))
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
    ensure_chat(chat.id)
    db.execute("UPDATE chat_settings SET welcome = %s WHERE chat_id = %s", (content, chat.id))
    await msg.reply_text("✅ Mensaje de bienvenida guardado.")


@admin_only
async def cmd_resetwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    db.execute("UPDATE chat_settings SET welcome = '' WHERE chat_id = %s", (chat.id,))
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
    ensure_chat(chat.id)
    db.execute("UPDATE chat_settings SET goodbye = %s WHERE chat_id = %s", (content, chat.id))
    await msg.reply_text("✅ Mensaje de despedida guardado.")


@admin_only
async def cmd_resetgoodbye(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    db.execute("UPDATE chat_settings SET goodbye = '' WHERE chat_id = %s", (chat.id,))
    await msg.reply_text("👋 Despedida desactivada.")


async def on_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    template = (ensure_chat(chat.id).get("welcome") or "").strip()
    if not template:
        return
    try:
        count = await chat.get_member_count()
    except TelegramError:
        count = None
    for member in msg.new_chat_members:
        if member.is_bot:
            continue
        await reply_html(msg, render_template(template, member, chat, count))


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
    await reply_html(msg, render_template(template, msg.left_chat_member, chat, count))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Error no controlado: %s", context.error)

# ==============================================================================
# 5. HANDLERS DE COMANDOS Y CALLBACKS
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
    settings = ensure_chat(chat.id)
    limit = int(settings.get("warn_limit") or 3)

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

@admin_only
async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or len(context.args) < 2:
        await msg.reply_text("📝 Uso: <code>/guardar [nombre] [contenido]</code>", parse_mode=ParseMode.HTML)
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
        await msg.reply_text("📝 Uso: <code>/nota [nombre]</code>", parse_mode=ParseMode.HTML)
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

@admin_only
async def cmd_filter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or len(context.args) < 2:
        await msg.reply_text("🔍 Uso: <code>/filtro [palabra] [respuesta]</code>", parse_mode=ParseMode.HTML)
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

@admin_only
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
    raw_cmd = ACTION_ALIASES.get(raw_cmd, raw_cmd)
    if is_command_disabled(chat.id, raw_cmd):
        return

    cfg = ACTION_COMMANDS.get(raw_cmd)
    if not cfg:
        return

    if cfg.get("nsfw"):
        settings = ensure_chat(chat.id)
        if not bool(settings.get("nsfw_enabled")):
            await msg.reply_text(
                "🔞 Los comandos para adultos están desactivados en este chat. "
                "Usa <code>/modo_adulto on</code> para activarlos.",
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

    row = db.fetchone(
        "SELECT count FROM warns WHERE chat_id = %s AND user_id = %s",
        (chat.id, target_id),
    )
    new_count = (int(row["count"]) if row else 0) + 1
    db.execute(
        """
        INSERT INTO warns (chat_id, user_id, count) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, user_id) DO UPDATE SET count = EXCLUDED.count
        """,
        (chat.id, target_id, new_count),
    )

    motivo = f"\nMotivo: <i>{html.escape(reason)}</i>" if reason else ""
    if new_count >= limit:
        db.execute(
            "DELETE FROM warns WHERE chat_id = %s AND user_id = %s",
            (chat.id, target_id),
        )
        try:
            await chat.ban_member(target_id)
            await reply_html(
                msg,
                f"🚫 <b>{html.escape(target_name)}</b> alcanzó {new_count}/{limit} "
                f"advertencias y fue expulsado.{motivo}",
            )
        except (BadRequest, Forbidden) as exc:
            await msg.reply_text(f"No pude expulsar al usuario: {exc}")
    else:
        await reply_html(
            msg,
            f"⚠️ <b>{html.escape(target_name)}</b> tiene "
            f"<b>{new_count}/{limit}</b> advertencias.{motivo}",
        )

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
    application.add_handler(CommandHandler(["nota", "get"], cmd_get))
    application.add_handler(CommandHandler(["filtro", "filter"], cmd_filter))
    application.add_handler(CommandHandler(["modo_adulto", "nsfw"], cmd_nsfw_toggle))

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

    left_member_filter = getattr(filters.StatusUpdate, "LEFT_CHAT_MEMBER", None) or getattr(
        filters.StatusUpdate, "LEFT_CHAT_MEMBERS"
    )
    application.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_member)
    )
    application.add_handler(MessageHandler(left_member_filter, on_left_member))

    for action_name, action_cfg in ACTION_COMMANDS.items():
        names = [action_name] + list(action_cfg.get("aliases", []))
        application.add_handler(CommandHandler(names, cmd_action_gif))

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_filters)
    )
    application.add_error_handler(on_error)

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
