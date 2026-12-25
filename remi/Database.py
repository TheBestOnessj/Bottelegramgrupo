"""Capa de base de datos (Postgres / SQLite) con acceso serializado."""
from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import psycopg
from psycopg.rows import dict_row

from remi.config import DATABASE_URL, SQLITE_PATH

logger = logging.getLogger("remi")

_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_sqlite_transient(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class Database:
    """Conexiones persistentes + lock para uso seguro desde handlers async."""

    def __init__(self, db_url: str = "", sqlite_path: str = SQLITE_PATH):
        self.db_url = db_url
        self.sqlite_path = sqlite_path
        self.use_pg = bool(db_url)
        self._pg = None
        self._sqlite = None
        self._lock = threading.RLock()
        self._columns_cache: Dict[str, set] = {}

    def _pg_conn(self):
        if self._pg is None or self._pg.closed:
            logger.info("Conectando a PostgreSQL (timeout 10s)...")
            self._pg = psycopg.connect(
                self.db_url,
                row_factory=dict_row,
                connect_timeout=10,
                prepare_threshold=None,
            )
            logger.info("Conexión a PostgreSQL establecida.")
        return self._pg

    def _sqlite_conn(self):
        if self._sqlite is None:
            self._sqlite = sqlite3.connect(
                self.sqlite_path, check_same_thread=False
            )
            self._sqlite.row_factory = sqlite3.Row
            # WAL permite que lectores no bloqueen al escritor. NORMAL reduce
            # escrituras de sincronización sin desactivar la durabilidad básica.
            try:
                self._sqlite.execute("PRAGMA journal_mode=WAL")
                self._sqlite.execute("PRAGMA synchronous=NORMAL")
                self._sqlite.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                logger.exception("No pude aplicar los ajustes de SQLite")
        return self._sqlite

    def reset(self) -> None:
        with self._lock:
            for conn in (self._pg, self._sqlite):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            self._pg = None
            self._sqlite = None
            self._columns_cache.clear()

    def _adapt_sql(self, sql: str) -> str:
        if self.use_pg:
            return sql
        # Reemplaza %s por ? únicamente fuera de literales de cadena SQL.
        return re.sub(
            r"'(?:''|[^'])*'|(%s)",
            lambda m: "?" if m.group(1) else m.group(0),
            sql,
        )

    def _rollback_after_error(self) -> None:
        """Limpia una transacción fallida sin descartar una conexión sana."""
        with self._lock:
            if self._pg is not None and not self._pg.closed:
                try:
                    self._pg.rollback()
                except Exception:  # noqa: BLE001
                    self.reset()
            if self._sqlite is not None and self._sqlite.in_transaction:
                try:
                    self._sqlite.rollback()
                except sqlite3.Error:
                    self.reset()

    def _with_retry(self, work, *, retry_safe: bool = False):
        """Ejecuta una operación protegida por lock.

        - Reintenta lecturas ante errores de conexión de PostgreSQL.
        - Reintenta también bloqueos transitorios de SQLite ("locked"/"busy"),
          ya que SQLite aborta la sentencia antes de confirmar.
        """
        for attempt in (1, 2):
            try:
                with self._lock:
                    return work()
            except Exception as exc:
                pg_connection_error = isinstance(
                    exc,
                    (psycopg.OperationalError, psycopg.InterfaceError),
                )
                sqlite_busy = _is_sqlite_transient(exc)

                if pg_connection_error:
                    self.reset()
                else:
                    self._rollback_after_error()

                can_retry = attempt == 1 and (
                    sqlite_busy or (retry_safe and pg_connection_error)
                )
                if not can_retry:
                    raise
                if sqlite_busy:
                    logger.warning(
                        "SQLite ocupado temporalmente; reintentando una vez: %s",
                        exc,
                    )
                    time.sleep(0.15)
                else:
                    logger.warning(
                        "Error de conexión durante una lectura; reintentando una vez: %s",
                        exc,
                    )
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

        return self._with_retry(work, retry_safe=True)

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

        return self._with_retry(work, retry_safe=True)

    def increment_warn(self, chat_id: int, user_id: int) -> int:
        """Incremento atómico del contador de advertencias."""

        def work() -> int:
            if self.use_pg:
                conn = self._pg_conn()
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO warns (chat_id, user_id, count) VALUES (%s, %s, 1)
                        ON CONFLICT (chat_id, user_id)
                        DO UPDATE SET count = warns.count + 1
                        RETURNING count
                        """,
                        (chat_id, user_id),
                    )
                    row = cur.fetchone()
                conn.commit()
                return int(row["count"] if isinstance(row, dict) else row[0])
            conn = self._sqlite_conn()
            conn.execute(
                """
                INSERT INTO warns (chat_id, user_id, count) VALUES (?, ?, 1)
                ON CONFLICT (chat_id, user_id)
                DO UPDATE SET count = count + 1
                """,
                (chat_id, user_id),
            )
            cur = conn.execute(
                "SELECT count FROM warns WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            row = cur.fetchone()
            conn.commit()
            return int(row["count"] if row else 1)

        return int(self._with_retry(work) or 1)

    # --- Helpers asíncronos para no bloquear el event loop ---
    async def aexecute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        await asyncio.to_thread(self.execute, sql, params)

    async def afetchone(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.fetchone, sql, params)

    async def afetchall(
        self, sql: str, params: Tuple[Any, ...] = ()
    ) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self.fetchall, sql, params)

    async def aincrement_warn(self, chat_id: int, user_id: int) -> int:
        return await asyncio.to_thread(self.increment_warn, chat_id, user_id)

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
            "nightmode_tz TEXT DEFAULT ''",
            "nightmode_mode TEXT DEFAULT 'full'",
            "nightmode_block TEXT DEFAULT ''",
            "saved_permissions TEXT DEFAULT ''",
            # Ranking del grupo: cada grupo decide si lo usa (1 = activo).
            "ranking_enabled INTEGER DEFAULT 1",
            # IA automática por grupo (activa por defecto en instalaciones nuevas).
            "remi_ai INTEGER DEFAULT 1",
        ):
            self.ensure_column("chat_settings", column)

        # Modo nocturno guiado: 'enabled' separa tener horario de tenerlo
        # activado, y 'block_set' marca que ya se definió qué bloquear
        # (aunque sea «nada»).
        if self.ensure_column("chat_settings", "nightmode_enabled INTEGER DEFAULT 0"):
            # Migración: los grupos que ya tenían horario seguían funcionando.
            self.execute(
                "UPDATE chat_settings SET nightmode_enabled = 1 "
                "WHERE nightmode_start != '' AND nightmode_end != ''"
            )
        self.ensure_column("chat_settings", "nightmode_block_set INTEGER DEFAULT 0")
        # Citas automáticas estilo quot.ly: 1 de cada N mensajes (0 = apagadas).
        self.ensure_column("chat_settings", "quote_gab INTEGER DEFAULT 800")

        # Bases creadas por versiones antiguas del bot: columnas que puedan
        # faltar (el título de los grupos se guarda para buscar por nombre).
        self.ensure_column("chat_settings", "title TEXT DEFAULT ''")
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
        self.ensure_column("stats", f"chat_id {int_type} DEFAULT 0")
        self.ensure_column("stats", f"user_id {int_type} DEFAULT 0")
        self.ensure_column("stats", "messages INTEGER DEFAULT 0")
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_stats_chat_messages "
            "ON stats (chat_id, messages DESC)"
        )
        # Actividad diaria: para el ranking por periodos (24h / 7d / 30d).
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS activity_daily (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                day INTEGER NOT NULL,
                messages INTEGER DEFAULT 0,
                name TEXT DEFAULT '',
                PRIMARY KEY (chat_id, user_id, day)
            )
            """
        )
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_daily_chat_day "
            "ON activity_daily (chat_id, day, user_id)"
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
        self.ensure_column("command_stats", "command TEXT DEFAULT ''")
        self.ensure_column("command_stats", f"chat_id {int_type} DEFAULT 0")
        self.ensure_column("command_stats", "uses INTEGER DEFAULT 0")
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_command_stats_chat "
            "ON command_stats (chat_id)"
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
            CREATE TABLE IF NOT EXISTS bot_config (
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT ''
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
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_handles (
                chat_id {int_type} NOT NULL,
                username TEXT NOT NULL,
                user_id {int_type} NOT NULL,
                name TEXT DEFAULT '',
                updated_at {int_type} DEFAULT 0,
                PRIMARY KEY (chat_id, username)
            )
            """
        )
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
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS marriages (
                user_a {int_type} NOT NULL,
                user_b {int_type} NOT NULL,
                married_at {int_type} DEFAULT 0,
                PRIMARY KEY (user_a, user_b)
            )
            """
        )
        self.ensure_column("marriages", f"married_in {int_type} DEFAULT 0")
        self.ensure_column("marriages", "married_in_title TEXT DEFAULT ''")
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS marriage_proposals (
                proposer {int_type} NOT NULL,
                target {int_type} NOT NULL,
                created_at {int_type} DEFAULT 0,
                PRIMARY KEY (proposer, target)
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS marriage_counters (
                user_id {int_type} PRIMARY KEY,
                marriages INTEGER DEFAULT 0,
                divorces INTEGER DEFAULT 0
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS join_requests (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                user_name TEXT DEFAULT '',
                username TEXT DEFAULT '',
                requested_at {int_type} DEFAULT 0,
                status TEXT DEFAULT 'pending',
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_join_requests_chat "
            "ON join_requests (chat_id, status)"
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS afk (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                user_name TEXT DEFAULT '',
                username TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                media_file_id TEXT DEFAULT '',
                media_kind TEXT DEFAULT '',
                since {int_type} DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS karma (
                chat_id {int_type} NOT NULL,
                user_id {int_type} NOT NULL,
                points INTEGER DEFAULT 0,
                name TEXT DEFAULT '',
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        self.execute(
            "CREATE INDEX IF NOT EXISTS idx_karma_chat_points "
            "ON karma (chat_id, points DESC)"
        )
        self.ensure_column("quotes", "react_laugh INTEGER DEFAULT 0")
        self.ensure_column("quotes", "react_cry INTEGER DEFAULT 0")
        self.ensure_column("quotes", "react_angry INTEGER DEFAULT 0")

    def _existing_columns(self, table: str) -> set:
        """Obtiene el conjunto de columnas existentes de una tabla (en minúsculas)."""
        if not _SQL_IDENT_RE.match(table):
            raise ValueError(f"Nombre de tabla inválido: {table!r}")
        if self.use_pg:
            rows = self.fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s",
                (table,),
            )
            return {str(r["column_name"]).lower() for r in rows}
        rows = self.fetchall(f"PRAGMA table_info({table})")
        return {str(r["name"]).lower() for r in rows}

    def ensure_column(self, table: str, column_def: str) -> bool:
        """Agrega una columna si no existe (compatible con Postgres y SQLite).

        Devuelve True si la columna tuvo que crearse (migración nueva).
        """
        if not _SQL_IDENT_RE.match(table):
            raise ValueError(f"Nombre de tabla inválido: {table!r}")
        col_name = column_def.split()[0]
        if not _SQL_IDENT_RE.match(col_name):
            raise ValueError(f"Nombre de columna inválido: {col_name!r}")

        with self._lock:
            if table not in self._columns_cache:
                self._columns_cache[table] = self._existing_columns(table)
            if col_name.lower() in self._columns_cache[table]:
                logger.debug("Migración omitida: %s.%s ya existe", table, col_name)
                return False
            self.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")
            self._columns_cache[table].add(col_name.lower())
            return True


db = Database(DATABASE_URL)