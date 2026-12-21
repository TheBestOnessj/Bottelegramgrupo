"""Menús de ayuda en texto con estilo limpio tipo tarjeta (sin imágenes).

Diseño compacto inspirado en menús claros de Telegram (como Akami):
- Cabecera: <blockquote> con » COMANDOS DISPONIBLES + título en negrita
- Bloque unificado de comandos: <blockquote> con filas `› /comando [args] — Descripción`
  (el /comando queda fuera de <code> para que sea clicable en azul en Telegram)
- Bloque separado para atajos de texto o acciones especiales
- Bloque de ejemplo opcional y pie de marca

Compatible con paginación automática y con el i18n del bot.
"""
from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Sequence, Tuple

BRAND_FOOTER = "Remi · Panel de ayuda"
EYEBROW = "» COMANDOS DISPONIBLES"
EYEBROW_SOON = "» MÓDULO EN DESARROLLO"
PAGE_BUDGET = 3400  # margen bajo el límite de 4096 de Telegram

_CMD_SPLIT_RE = re.compile(r"^(/[a-zA-Z0-9_]+)(.*)$")


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _sentence(text: str) -> str:
    """Baja a frase normal si la descripción llega completamente en MAYÚSCULAS."""
    t = (text or "").strip()
    return t.capitalize() if t.isupper() else t


def _format_cmd_head(cmd: str) -> str:
    """Deja /comando fuera de <code> para que sea clicable en azul en Telegram."""
    raw = (cmd or "").strip()
    if " · " in raw and raw.startswith("/"):
        parts = [p.strip() for p in raw.split(" · ") if p.strip()]
        return " · ".join(_esc(p) for p in parts)
    m = _CMD_SPLIT_RE.match(raw)
    if m:
        base, rest = m.group(1), m.group(2).strip()
        if rest:
            return f"{_esc(base)} <i>{_esc(rest)}</i>"
        return _esc(base)
    return f"<b>{_esc(raw)}</b>"


def header(eyebrow: str, title: str) -> str:
    """Cabecera de menú: eyebrow + título en negrita dentro de blockquote."""
    eb = (eyebrow or "").strip()
    if not eb.startswith("»"):
        eb = f"» {eb}"
    return (
        f"<blockquote><b>{_esc(eb)}</b>\n"
        f"<b>{_esc(title)}</b></blockquote>"
    )


def card(pill: str, desc: str, mono: bool = True) -> str:
    """Tarjeta individual compatible con llamadas externas (/start, /karma, etc.)."""
    tag = f"<code>{_esc(pill)}</code>" if mono else f"<b>{_esc(pill)}</b>"
    if desc:
        return f"<blockquote>{tag}\n<i>{_esc(desc)}</i></blockquote>"
    return f"<blockquote>{tag}</blockquote>"


def _command_row(cmd: str, desc: str) -> str:
    head = _format_cmd_head(cmd)
    body = _esc(_sentence(desc))
    if not body:
        return f"<b>›</b> {head}"
    if "\n" in body or len(cmd) > 28:
        return f"<b>›</b> {head}\n   {body}"
    return f"<b>›</b> {head} — {body}"


def _group_block(title: str, rows: Sequence[Tuple[str, str]]) -> str:
    lines = [f"<b>{_esc(title.upper())}</b>"]
    for cmd, desc in rows:
        lines.append(_command_row(cmd, desc))
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def footer() -> str:
    return f"<i>— {BRAND_FOOTER}</i>"


def _example_block(lines: Sequence[str]) -> str:
    parts = ["<blockquote><b>💡 EJEMPLOS</b>"]
    for ln in lines:
        parts.append(f"<code>{_esc(ln)}</code>")
    return "\n".join(parts) + "</blockquote>"


def _paginate(header_html: str, blocks: Sequence[str]) -> List[str]:
    """Divide los bloques en páginas que caben en un mensaje de Telegram."""
    head_cost = len(header_html) + len(footer()) + 24
    pages: List[List[str]] = []
    cur: List[str] = []
    used = head_cost
    for block in blocks:
        extra = len(block) + 2
        if cur and used + extra > PAGE_BUDGET:
            pages.append(cur)
            cur, used = [], head_cost
        cur.append(block)
        used += extra
    pages.append(cur)

    out: List[str] = []
    for page_blocks in pages:
        out.append(
            header_html
            + "\n\n"
            + "\n\n".join(page_blocks)
            + "\n\n"
            + footer()
        )
    return out or [header_html + "\n\n" + footer()]


def module_card_pages(name: str, mod: Dict[str, Any]) -> List[str]:
    """Páginas del menú de un módulo a partir de su entrada en MODULES."""
    if not mod:
        blocks = [
            card(
                "📦 Módulo no encontrado",
                "Este módulo ya no existe o fue renombrado.",
                mono=False,
            )
        ]
        return _paginate(header(EYEBROW, name), blocks)

    if mod.get("status") != "done":
        blocks = [
            card(
                "🔜 Próximamente",
                _sentence(
                    mod.get(
                        "desc",
                        "Este módulo todavía no está en el bot; llegará pronto.",
                    )
                ),
                mono=False,
            )
        ]
        return _paginate(header(EYEBROW_SOON, name), blocks)

    blocks: List[str] = []
    desc = (mod.get("desc") or "").strip()
    if desc:
        blocks.append(f"<i>{_esc(desc)}</i>")

    slash_cmds: List[Tuple[str, str]] = []
    other_cmds: List[Tuple[str, str]] = []
    for cmd, ayuda in mod.get("commands") or []:
        cmd_s = (cmd or "").strip()
        ayuda_s = (ayuda or "").strip()
        if cmd_s.startswith("/"):
            slash_cmds.append((cmd_s, ayuda_s))
        else:
            other_cmds.append((cmd_s, ayuda_s))

    if slash_cmds:
        blocks.append(_group_block("Comandos", slash_cmds))
    if other_cmds:
        blocks.append(_group_block("Atajos y uso", other_cmds))

    if mod.get("examples"):
        lines = [ln.strip() for ln in mod["examples"].splitlines() if ln.strip()]
        if lines:
            blocks.append(_example_block(lines))

    return _paginate(header(EYEBROW, name), blocks)


def quick_commands_card_pages(
    sections: Sequence[Tuple[str, Sequence[Tuple[str, str]]]],
    title: str = "Administración",
) -> List[str]:
    """Menú rápido agrupado en tarjetas compactas por sección."""
    header_html = header(EYEBROW, title)
    blocks: List[str] = []
    for titulo, comandos in sections:
        rows: List[Tuple[str, str]] = []
        for cmd, desc in comandos:
            full = cmd if (cmd or "").startswith("/") else "/" + (cmd or "")
            rows.append((full.strip(), _sentence(desc)))
        if rows:
            blocks.append(_group_block(titulo, rows))
    blocks.append(
        "<blockquote><b>💡 TRUCO</b>\n"
        "<i>Responde al mensaje del usuario o escribe su @usuario o ID.</i></blockquote>"
    )
    return _paginate(header_html, blocks)
