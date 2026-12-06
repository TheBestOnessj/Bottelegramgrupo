import asyncio
import html
import logging
import os
import random
import re
import sqlite3
import time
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

TOKEN = os.getenv("TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
try:
    PORT = int(os.getenv("PORT", "10000"))
except ValueError:
    PORT = 10000
WELCOME_VIDEO_PATH = os.getenv("WELCOME_VIDEO_PATH", "welcome.mp4")
WELCOME_GIF_PATH = os.getenv("WELCOME_GIF_PATH", "welcome.gif")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/TheBestOne_77")

USE_POSTGRES = bool(DATABASE_URL)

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

    def ensure_column(self, table: str, column_def: str) -> None:
        """Agrega una columna si no existe (compatible con Postgres y SQLite)."""
        col_name = column_def.split()[0]
        try:
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")
        except Exception as exc:  # la columna ya existe
            logger.debug("Migración %s.%s: %s", table, col_name, exc)

db = Database(DATABASE_URL)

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


def filter_matches(keyword: str, text: str) -> bool:
    """Coincidencia por palabra completa: 'hola' NO matchea dentro de 'cholado'."""
    try:
        pattern = r"(?<!\w)" + re.escape(keyword) + r"(?!\w)"
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        return keyword.lower() in text.lower()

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
            ("/quitar_filtro [palabra]", "Elimina un filtro existente."),
            ("/filtros", "Lista los filtros guardados en este grupo."),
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
        "status": "done",
        "desc": "Mira quién administra el grupo sin salir del chat.",
        "commands": [
            ("/administradores", "Muestra la lista de administradores con su rol y título."),
        ],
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
        "Comandos de Administración", "Nube", "Conectar", "Países", "Parejas",
        "Desactivar", "Limpiar BD", "Desarrolladores", "Extras", "Canal Obligatorio",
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
        "🚨 <b>Ayuda</b>\n"
        "<code>/reportar</code> <i>menciona a los administradores</i>\n\n"
        "💡 <b>Truco:</b> responde al mensaje del usuario para aplicar la acción, "
        "o escribe su <code>@usuario</code> o ID.\n"
        "Las duraciones aceptan <code>30m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>."
    )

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

SUDO_USERS: set = {
    int(x)
    for x in os.getenv("SUDO_USERS", "").replace(" ", "").split(",")
    if x.strip().lstrip("-").isdigit()
}

# Estado de miembro que cuenta como "administrador".
# (OWNER existe en PTB nuevo; en el viejo el valor era CREATOR.)
_ADMIN_STATUS = getattr(ChatMemberStatus, "OWNER", None) or ChatMemberStatus.CREATOR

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
    await reply_html(msg, f"📜 <b>Reglas de {html.escape(chat.title or 'este grupo')}</b>\n\n{rules}")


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


async def on_chat_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Al volverse supergrupo, Telegram cambia el chat_id: hay que mover los datos."""
    msg = update.effective_message
    if not msg or not msg.migrate_to_chat_id:
        return
    old_id, new_id = msg.chat.id, msg.migrate_to_chat_id
    for table in ("chat_settings", "warns", "notes", "filters", "disabled_commands"):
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
    logger.info("Chat migrado %s -> %s (configuración conservada)", old_id, new_id)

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
            # Expulsión real (ban + unban): si no, sería un baneo permanente.
            await chat.ban_member(target_id)
            await chat.unban_member(target_id, only_if_banned=True)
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

@admin_only
async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or len(context.args) < 2:
        await msg.reply_text("📝 Uso: <code>/guardar [nombre] [contenido]</code>", parse_mode=ParseMode.HTML)
        return
    name = context.args[0].lower()
    source = msg.text or msg.caption or ""
    content = source.split(None, 2)[2]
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
    source = msg.text or msg.caption or ""
    reply = source.split(None, 2)[2]
    db.execute(
        """
        INSERT INTO filters (chat_id, keyword, reply) VALUES (%s, %s, %s)
        ON CONFLICT (chat_id, keyword) DO UPDATE SET reply = EXCLUDED.reply
        """,
        (chat.id, keyword, reply),
    )
    invalidate_filters(chat.id)
    await msg.reply_text(f"✅ Filtro <code>{keyword}</code> guardado.", parse_mode=ParseMode.HTML)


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
    await msg.reply_text(f"🗑️ Filtro <code>{keyword}</code> eliminado.", parse_mode=ParseMode.HTML)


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
    caption_tpl = random.choice(cfg["texts"])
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
            await msg.reply_text(reply)
            break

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
    builder = Application.builder().token(TOKEN)
    if AIORateLimiter is not None:
        builder = builder.rate_limiter(AIORateLimiter())
        logger.info("Rate limiter activado.")
    else:
        logger.warning(
            "aiolimiter no instalado: el bot arranca sin rate limiter. "
            "Agrega aiolimiter a requirements.txt para activarlo."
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
    application.add_handler(CommandHandler(["nota", "get"], cmd_get))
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
