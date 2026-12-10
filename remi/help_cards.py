"""Menús de ayuda en texto con estilo de tarjetas (sin imágenes).

Replica el diseño de help_image.py (cabecera + tarjetas con barra lateral +
píldora de comando + pie "Remi · Panel de ayuda") usando SOLO HTML de Telegram:

- Cabecera  -> <blockquote> con eyebrow en cursiva + título en negrita
- Tarjeta   -> <blockquote>: barra de color acento + fondo diferenciado
                (el "stripe" rosa del diseño), <code> = píldora del comando,
                <i> = descripción
- Pie       -> línea en cursiva con la marca

Todo cabe en mensajes de texto (con paginación), se edita al instante y se
traduce con el i18n automático del bot.
"""
from __future__ import annotations

import html
from typing import Any, Dict, List, Sequence, Tuple

BRAND_FOOTER = "Remi · Panel de ayuda"
EYEBROW = "COMANDOS DISPONIBLES"
EYEBROW_SOON = "MÓDULO EN DESARROLLO"
PAGE_BUDGET = 3400  # dejamos margen bajo el límite de 4096 de Telegram

# ---------------------------------------------------------------- primitivas


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


GRADIENTE = "🩷💜"  # acento de color: Telegram no permite colorear texto,
                  # así que el degradado rosa→violeta va en corazones.


def _sentence(text: str) -> str:
    """Las descripciones de la lista rápida vienen EN MAYÚSCULAS; las baja
    al estilo de las tarjetas del diseño ('Banea; es permanente.')."""
    t = (text or "").strip()
    return t.capitalize() if t.isupper() else t


def header(eyebrow: str, title: str) -> str:
    """Cabecera de menú: eyebrow pequeño + título con el acento 🩷💜."""
    return (
        f"<blockquote><i>{_esc(eyebrow)}</i>\n"
        f"<b>{GRADIENTE} {_esc(title)}</b></blockquote>"
    )


def card(pill: str, desc: str, mono: bool = True) -> str:
    """Una tarjeta: píldora (comando en mono, o etiqueta en negrita) + desc."""
    tag = f"<code>{_esc(pill)}</code>" if mono else f"<b>{_esc(pill)}</b>"
    if desc:
        return f"<blockquote>{tag}\n<i>{_esc(desc)}</i></blockquote>"
    return f"<blockquote>{tag}</blockquote>"


def footer() -> str:
    return f"<i>— {BRAND_FOOTER}</i>"


def _example_block(lines: Sequence[str]) -> str:
    parts = ["<blockquote>💡 <b>Ejemplo</b>"]
    for ln in lines:
        parts.append(f"<code>{_esc(ln)}</code>")
    return "\n".join(parts) + "</blockquote>"


def _paginate(header_html: str, blocks: Sequence[str]) -> List[str]:
    """Parte los bloques en páginas que caben en un mensaje de Telegram.
    Nunca parte una tarjeta por la mitad; la cabecera y el pie van en cada
    página (igual que hacía la versión en imágenes)."""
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


# ------------------------------------------------------------ menús públicos


def module_card_pages(name: str, mod: Dict[str, Any]) -> List[str]:
    """Páginas del menú de un módulo a partir de su entrada en MODULES."""
    if not mod:
        blocks = [card("📦 Módulo no encontrado",
                       "Este módulo ya no existe o fue renombrado.", mono=False)]
        return _paginate(header(EYEBROW, name), blocks)

    if mod.get("status") != "done":
        blocks = [card("🔜 Próximamente",
                       _sentence(mod.get("desc", "Este módulo todavía no está en el bot; llegará pronto.")),
                       mono=False)]
        return _paginate(header(EYEBROW_SOON, name), blocks)

    blocks: List[str] = []
    desc = (mod.get("desc") or "").strip()
    if desc:
        blocks.append(f"<i>{_esc(desc)}</i>")

    for cmd, ayuda in mod.get("commands") or []:
        cmd = (cmd or "").strip()
        ayuda = (ayuda or "").strip()
        blocks.append(card(cmd, ayuda, mono=cmd.startswith("/")))

    if mod.get("examples"):
        lines = [ln.strip() for ln in mod["examples"].splitlines() if ln.strip()]
        if lines:
            blocks.append(_example_block(lines))

    return _paginate(header(EYEBROW, name), blocks)


def quick_commands_card_pages(
    sections: Sequence[Tuple[str, Sequence[Tuple[str, str]]]],
    title: str = "Administración",
) -> List[str]:
    """Menú rápido con todos los comandos agrupados por secciones."""
    header_html = header(EYEBROW, title)
    blocks: List[str] = []
    for titulo, comandos in sections:
        first = True
        for cmd, desc in comandos:
            full = cmd if (cmd or "").startswith("/") else "/" + (cmd or "")
            c = card(full.strip(), _sentence(desc), mono=True)
            if first:
                c = f"<b>{_esc(titulo)}</b>\n\n{c}"
                first = False
            blocks.append(c)
    blocks.append(
        "<blockquote>💡 <b>Truco</b>\n"
        "<i>Responde al mensaje del usuario o escribe su @usuario o ID.</i></blockquote>"
    )
    return _paginate(header_html, blocks)
