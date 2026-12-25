"""Renderizador de citas estilo quot.ly (LyoSU/quote-bot) con Pillow.

El repo de referencia (https://github.com/LyoSU/quote-bot) manda las citas a un
servicio de render cerrado (quote-api); aquí se reimplementa ese estilo de forma
local y sin dependencias externas:

  · bocadillo redondeado «glass» sobre fondo transparente (sticker),
  · avatar circular con anillo del color de acento del usuario,
  · nombre en color de acento + @usuario en gris,
  · línea de respuesta (a qué mensaje contesta la cita),
  · etiqueta «Reenviado de …» para mensajes reenviados,
  · texto enriquecido: negrita, cursiva, subrayado, tachado, código, pre,
    bloque de cita, enlaces y spoilers,
  · emojis a color (NotoColorEmoji) dentro del texto,
  · media embebida (foto / sticker) con esquinas redondeadas.

Solo necesita Pillow. La salida es un WebP RGBA de lado mayor 512 px.
"""
from __future__ import annotations

import io
import os
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ------------------------------------------------------------------------------
# Fuentes
# ------------------------------------------------------------------------------

_FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

_SANS_BOLD_CANDIDATES = [
    os.path.join(_FONTS_DIR, "Poppins-Bold.ttf"),
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]
_SANS_MED_CANDIDATES = [
    os.path.join(_FONTS_DIR, "Poppins-Medium.ttf"),
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]
_SANS_ITAL_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansOblique.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
]
_MONO_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
]
_EMOJI_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttc",
    "/usr/share/fonts/truetype/ancient-scripts/Symbola_hint.ttf",
]

_FONT_CACHE: Dict[Tuple[str, int], Any] = {}
_EMOJI_FONT_CACHE: Dict[None, Any] = {}
_EMOJI_IMG_CACHE: "OrderedDict[Tuple[str, int], Any]" = OrderedDict()
_EMOJI_IMG_CACHE_MAX = 256
_EMOJI_BASE_SIZE = 109  # único tamaño válido de NotoColorEmoji (bitmap)


def _load_first(paths: Sequence[str]):
    from PIL import ImageFont

    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, 32)
        except Exception:  # noqa: BLE001
            continue
    return None


def _font(kind: str, size: int):
    """kind: 'bold' | 'med' | 'ital' | 'monob' | 'mono'."""
    key = (kind, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    from PIL import ImageFont

    paths = {
        "bold": _SANS_BOLD_CANDIDATES,
        "med": _SANS_MED_CANDIDATES,
        "ital": _SANS_ITAL_CANDIDATES,
        "mono": _MONO_CANDIDATES,
        "monob": [p.replace("Mono-Regular", "Mono-Bold") for p in _MONO_CANDIDATES],
    }.get(kind, _SANS_MED_CANDIDATES)
    font = None
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            font = ImageFont.truetype(path, size)
            break
        except Exception:  # noqa: BLE001
            continue
    if font is None:
        font = _load_first(_SANS_MED_CANDIDATES) or ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _emoji_font():
    if "font" not in _EMOJI_FONT_CACHE:
        from PIL import ImageFont

        font = None
        for path in _EMOJI_CANDIDATES:
            if not os.path.exists(path):
                continue
            try:
                font = ImageFont.truetype(path, _EMOJI_BASE_SIZE)
                break
            except Exception:  # noqa: BLE001
                continue
        _EMOJI_FONT_CACHE["font"] = font
    return _EMOJI_FONT_CACHE["font"]


# ------------------------------------------------------------------------------
# Paleta de colores de acento de Telegram (ids clásicos 0–6 + tonos extra)
# ------------------------------------------------------------------------------

ACCENT_PALETTE: Tuple[Tuple[int, int, int], ...] = (
    (225, 112, 118),  # rojo
    (123, 200, 98),   # verde
    (229, 202, 119),  # amarillo
    (101, 170, 221),  # azul
    (166, 149, 231),  # morado
    (238, 122, 174),  # rosa
    (110, 201, 203),  # turquesa
    (231, 143, 83),   # naranja
    (126, 188, 255),  # celeste
    (183, 133, 226),  # violeta
)

BUBBLE = (38, 34, 52, 255)          # fondo del bocadillo (≈ #292232 de quot.ly)
BUBBLE_LINE = (255, 255, 255, 30)
TEXT_COLOR = (255, 255, 255, 255)
DIM_COLOR = (196, 194, 216, 255)
PILL_BG = (255, 255, 255, 22)
LINK_COLOR = (133, 168, 255, 255)
CODE_BG = (255, 255, 255, 22)


def accent_for(seed: Any) -> Tuple[int, int, int]:
    """Color de acento estable para un usuario (por su id, como Telegram)."""
    try:
        idx = abs(int(seed)) % len(ACCENT_PALETTE)
    except Exception:  # noqa: BLE001
        idx = 0
    return ACCENT_PALETTE[idx]


def _mix(a, b, t: float) -> Tuple[int, int, int]:
    return tuple(int(x + (y - x) * t) for x, y in zip(a, b))  # type: ignore[return-value]


def _rgba(color, alpha: Optional[int] = None) -> Tuple[int, int, int, int]:
    if len(color) == 4:
        r, g, b, a = color
    else:
        r, g, b = color[:3]
        a = 255
    return (r, g, b, a if alpha is None else alpha)


# ------------------------------------------------------------------------------
# Emojis a color
# ------------------------------------------------------------------------------

_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
    (0x2190, 0x21FF),
    (0x2300, 0x23FF),
    (0x1F1E6, 0x1F1FF),  # banderas
    (0x1F3FB, 0x1F3FF),  # tonos de piel
    (0xFE00, 0xFE0F),    # selectores
    (0x200D, 0x200D),    # ZWJ
    (0x20E3, 0x20E3),    # keycap
)


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES)


def _is_emoji_run(s: str) -> bool:
    return bool(s) and all(_is_emoji_char(c) for c in s)


def _split_runs(s: str) -> List[Tuple[str, bool]]:
    """Trocea en (texto, es_emoji) agrupando secuencias emoji (ZWJ, banderas…)."""
    runs: List[Tuple[str, bool]] = []
    cur = ""
    cur_kind: Optional[bool] = None
    for ch in s:
        kind = _is_emoji_char(ch)
        if cur and kind != cur_kind:
            runs.append((cur, bool(cur_kind)))
            cur = ""
        cur += ch
        cur_kind = kind
    if cur:
        runs.append((cur, bool(cur_kind)))
    # Une secuencias emoji separadas por ZWJ/VS16 ya cubiertas por rangos.
    return runs


def _emoji_image(text: str, size: int):
    """Renderiza un emoji a color reescalado desde NotoColorEmoji (109 px)."""
    font = _emoji_font()
    if font is None:
        return None
    key = (text, size)
    if key in _EMOJI_IMG_CACHE:
        _EMOJI_IMG_CACHE.move_to_end(key)
        return _EMOJI_IMG_CACHE[key]
    from PIL import Image, ImageDraw

    w = int(font.getlength(text)) + 24
    img = Image.new("RGBA", (max(1, w), _EMOJI_BASE_SIZE + 40), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((6, 6), text, font=font, embedded_color=True)
    bbox = img.getbbox()
    if not bbox:
        _EMOJI_IMG_CACHE[key] = None
        if len(_EMOJI_IMG_CACHE) > _EMOJI_IMG_CACHE_MAX:
            _EMOJI_IMG_CACHE.popitem(last=False)
        return None
    img = img.crop(bbox)
    ratio = size / max(1, img.size[1])
    img = img.resize(
        (max(1, round(img.size[0] * ratio)), max(1, round(img.size[1] * ratio))),
        getattr(Image, "Resampling", Image).LANCZOS,
    )
    _EMOJI_IMG_CACHE[key] = img
    if len(_EMOJI_IMG_CACHE) > _EMOJI_IMG_CACHE_MAX:
        _EMOJI_IMG_CACHE.popitem(last=False)
    return img


# ------------------------------------------------------------------------------
# Entidades de Telegram (offsets en unidades UTF-16) → estilos
# ------------------------------------------------------------------------------

# type -> (negrita, cursiva, subrayado, tachado, código, enlace, spoiler)
_STYLE_BITS: Dict[str, Tuple[bool, bool, bool, bool, bool, bool, bool]] = {
    "bold": (True, False, False, False, False, False, False),
    "italic": (False, True, False, False, False, False, False),
    "underline": (False, False, True, False, False, False, False),
    "strikethrough": (False, False, False, True, False, False, False),
    "code": (False, False, False, False, True, False, False),
    "pre": (False, False, False, False, True, False, False),
    "text_link": (False, False, True, False, False, True, False),
    "text_mention": (False, False, True, False, False, True, False),
    "url": (False, False, True, False, False, True, False),
    "mention": (False, False, True, False, False, True, False),
    "bot_command": (False, False, True, False, False, True, False),
    "hashtag": (False, False, True, False, False, True, False),
    "cashtag": (False, False, True, False, False, True, False),
    "email": (False, False, True, False, False, True, False),
    "phone_number": (False, False, True, False, False, True, False),
    "spoiler": (False, False, False, False, False, False, True),
    "blockquote": (False, False, False, False, False, False, False),
}


def _utf16_index_map(text: str) -> List[int]:
    """Índices Python de cada posición UTF-16 del texto (para recortes)."""
    out: List[int] = []
    u16 = 0
    for i, ch in enumerate(text):
        out.append(i)
        u16 += 2 if ord(ch) > 0xFFFF else 1
    out.append(len(text))
    return out


def _u16_to_idx(text: str, u16_offset: int) -> int:
    """Convierte un offset UTF-16 a índice Python."""
    u16 = 0
    for i, ch in enumerate(text):
        if u16 >= u16_offset:
            return i
        u16 += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def _segments(text: str, entities: Optional[Sequence[Any]] = None):
    """Trocea el texto en segmentos (texto, estilo) respetando entidades.

    `entities` acepta objetos con .type/.offset/.length (PTB) o tuplas
    (type, offset, length) en unidades UTF-16, como las manda Telegram.
    """
    base = dict(bold=False, italic=False, under=False, strike=False,
                mono=False, link=False, spoiler=False, quote=False)
    if not entities:
        return [(text, base)]
    spans: List[Tuple[int, int, Dict[str, bool]]] = []
    for ent in entities:
        if isinstance(ent, (tuple, list)) and len(ent) >= 3:
            etype, off, ln = ent[0], int(ent[1]), int(ent[2])
        else:
            etype = getattr(ent, "type", "")
            off = int(getattr(ent, "offset", 0))
            ln = int(getattr(ent, "length", 0))
        bits = _STYLE_BITS.get(str(etype))
        if bits is None:
            continue
        i0 = _u16_to_idx(text, off)
        i1 = _u16_to_idx(text, off + ln)
        if i1 <= i0:
            continue
        style = dict(bold=bits[0], italic=bits[1], under=bits[2], strike=bits[3],
                     mono=bits[4], link=bits[5], spoiler=bits[6],
                     quote=str(etype) == "blockquote")
        spans.append((i0, i1, style))
    if not spans:
        return [(text, base)]
    cuts = sorted({0, len(text)} | {s[0] for s in spans} | {s[1] for s in spans})
    out: List[Tuple[str, Dict[str, bool]]] = []
    for a, b in zip(cuts, cuts[1:]):
        st = dict(base)
        for i0, i1, style in spans:
            if i0 <= a and b <= i1:
                for k, v in style.items():
                    if v:
                        st[k] = True
        out.append((text[a:b], st))
    return [(t, s) for t, s in out if t]


# ------------------------------------------------------------------------------
# Medición y dibujo de texto enriquecido
# ------------------------------------------------------------------------------

def _style_font(style: Dict[str, bool], size: int):
    if style.get("mono"):
        return _font("monob" if style.get("bold") else "mono", size)
    if style.get("italic") and not style.get("bold"):
        return _font("ital", size)
    return _font("bold" if style.get("bold") else "med", size)


def _measure(draw, s: str, style: Dict[str, bool], size: int) -> float:
    font = _style_font(style, size)
    total = 0.0
    for chunk, is_emoji in _split_runs(s):
        if is_emoji:
            total += size * 1.15 * len(_emoji_units(chunk))
        else:
            total += draw.textlength(chunk, font=font)
    return total


def _emoji_units(s: str) -> List[str]:
    """Agrupa caracteres emoji en unidades dibujables (banderas, parejas ZWJ…)."""
    units: List[str] = []
    cur = ""
    join_next = False
    for ch in s:
        cp = ord(ch)
        if ch == "\u200d":
            cur += ch
            join_next = True
            continue
        if (
            join_next
            or cp == 0xFE0F
            or cp == 0x20E3
            or (0x1F3FB <= cp <= 0x1F3FF)
            or (cur and 0x1F1E6 <= cp <= 0x1F1FF and 0x1F1E6 <= ord(cur[-1]) <= 0x1F1FF and len(cur) == 1)
        ):
            cur += ch
            join_next = False
            continue
        if cur:
            units.append(cur)
        cur = ch
    if cur:
        units.append(cur)
    return units or [""]


def _draw_rich_line(
    draw,
    tokens: Sequence[Dict[str, Any]],
    x0: float,
    y: float,
    size: int,
    line_h: int,
    color=(255, 255, 255, 255),
    img=None,
) -> None:
    """Dibuja una línea de tokens ya medidos; maneja emojis, decoraciones y spoilers."""
    x = x0
    for tok in tokens:
        text = tok["text"]
        style = tok["style"]
        font = _style_font(style, size)
        if style.get("mono"):
            fill = _rgba((198, 246, 213, 255))
        elif style.get("link"):
            fill = LINK_COLOR
        else:
            fill = _rgba(color)
        for chunk, is_emoji in _split_runs(text):
            if is_emoji and img is not None:
                for unit in _emoji_units(chunk):
                    glyph = _emoji_image(unit, int(size * 1.15))
                    w = size * 1.15
                    if glyph is not None:
                        w = glyph.size[0]
                        img.alpha_composite(
                            glyph, (int(x), int(y + (line_h - glyph.size[1]) / 2 - size * 0.12))
                        )
                    x += w
                continue
            w = draw.textlength(chunk, font=font)
            if style.get("spoiler"):
                draw.rounded_rectangle(
                    (x - 1, y + 2, x + w + 1, y + size * 1.15),
                    6,
                    fill=_rgba((120, 118, 140, 220)),
                )
                x += w
                continue
            draw.text((x, y), chunk, font=font, fill=fill)
            if style.get("under") or style.get("link"):
                draw.rectangle(
                    (x, y + size * 1.12, x + w, y + size * 1.12 + 2), fill=fill
                )
            if style.get("strike"):
                draw.rectangle(
                    (x, y + size * 0.58, x + w, y + size * 0.58 + 2), fill=fill
                )
            x += w
    return None


# ------------------------------------------------------------------------------
# Layout del texto (partir por palabras)
# ------------------------------------------------------------------------------

def _wrap_tokens(
    draw, segments, max_w: float, size: int
) -> List[List[Dict[str, Any]]]:
    lines: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cur_w = 0.0

    def flush():
        nonlocal cur, cur_w
        if cur:
            lines.append(cur)
            cur = []
            cur_w = 0.0

    for seg_text, style in segments:
        for piece_i, piece in enumerate(seg_text.split("\n")):
            if piece_i > 0:
                flush()
            if piece == "":
                continue
            words = piece.split(" ")
            for wi, word in enumerate(words):
                if wi > 0:
                    word = " " + word
                if not word:
                    continue
                w = _measure(draw, word, style, size)
                if cur and cur_w + w > max_w:
                    flush()
                    word = word.lstrip(" ")
                    w = _measure(draw, word, style, size)
                # Palabra más ancha que la línea: se parte por caracteres.
                if w > max_w and not cur:
                    chunk = ""
                    for ch in word:
                        if chunk and _measure(draw, chunk + ch, style, size) > max_w:
                            cur.append({"text": chunk, "style": style})
                            flush()
                            chunk = ch
                        else:
                            chunk += ch
                    if chunk:
                        cur.append({"text": chunk, "style": style})
                        cur_w = _measure(draw, chunk, style, size)
                    continue
                cur.append({"text": word, "style": style})
                cur_w += w
    flush()
    return lines


# ------------------------------------------------------------------------------
# Render principal
# ------------------------------------------------------------------------------

def render_quote_image(
    text: str,
    name: str,
    username: str = "",
    avatar_bytes: Optional[bytes] = None,
    accent: Optional[Tuple[int, int, int]] = None,
    user_id: Any = None,
    reply_name: str = "",
    reply_text: str = "",
    reply_media_icon: str = "",
    media_bytes: Optional[bytes] = None,
    forward_label: str = "",
    entities: Optional[Sequence[Any]] = None,
    width_max: int = 512,
) -> bytes:
    """Dibuja la cita y devuelve un WebP RGBA con lado mayor `width_max`."""
    from PIL import Image, ImageDraw, ImageFilter, ImageOps

    accent = accent or accent_for(user_id or name or 0)
    name = (name or "Alguien").strip()
    text = text or ""

    M = 30                 # margen para sombra/cola
    PAD = 26               # relleno del bocadillo
    AV = 118               # diámetro del avatar (abajo a la izquierda)
    AV_GAP = 18            # hueco entre el texto y el avatar
    SIZE_NAME = 34
    SIZE_TEXT = 32
    LINE_H = 44
    SIZE_SMALL = 26

    probe = Image.new("RGB", (8, 8))
    pdraw = ImageDraw.Draw(probe)

    # --- ancho del bocadillo según el contenido ---
    segments = _segments(text, entities)
    inner_w_min = 200
    # Ancho OBJETIVO del texto; si el contenido es más ancho (nombre largo,
    # palabra suelta…), la imagen se agranda y al final se reescala entera a
    # `width_max` — así nunca se recorta nada por la derecha.
    max_text_w = 360
    hard_max_w = 500
    lines = _wrap_tokens(pdraw, segments, max_text_w, SIZE_TEXT)

    def _w(s: str, size: int, bold: bool = True) -> float:
        return pdraw.textlength(s, font=_font("bold" if bold else "med", size))

    def _line_w(ln) -> float:
        return sum(_measure(pdraw, t["text"], t["style"], SIZE_TEXT) for t in ln)

    content_w = inner_w_min
    for ln in lines:
        content_w = max(content_w, _line_w(ln))

    # Encabezado: nombre (negrita) + @usuario (gris). Se ajusta para caber.
    label = name
    size_name = SIZE_NAME
    fuente_tail = _font("med", SIZE_SMALL)
    tail_txt = f"  @{username.lstrip('@')}" if username else ""

    def _header_w() -> float:
        fn = _font("bold", size_name)
        return pdraw.textlength(label, font=fn) + (
            pdraw.textlength(tail_txt, font=fuente_tail) if tail_txt else 0
        )

    reply_w = 0.0
    if reply_name or reply_text:
        snippet = (reply_text or "").strip().replace("\n", " ")
        snippet = f"{reply_media_icon} {snippet}".strip()
        snippet = snippet[:80] + ("…" if len(snippet) > 80 else "")
        reply_w = max(
            _w(reply_name or "", 26),
            pdraw.textlength(snippet, font=fuente_tail) if snippet else 0,
        ) + 36
        content_w = max(content_w, reply_w)
    if forward_label:
        content_w = max(content_w, _w(forward_label, SIZE_SMALL, False) + 30)

    content_w = max(content_w, _header_w(), inner_w_min)
    inner_w = min(content_w, hard_max_w)
    # Reajusta el partido de líneas con el ancho ya decidido.
    if inner_w < content_w:
        lines = _wrap_tokens(pdraw, segments, inner_w, SIZE_TEXT)

    # El encabezado debe caber en el bocadillo: se achica el nombre, luego se
    # recorta el @usuario y, si aún no cabe, el nombre con «…».
    while _header_w() > inner_w and size_name > 22:
        size_name -= 2
    name_font = _font("bold", size_name)
    name_w = pdraw.textlength(label, font=name_font)
    if tail_txt and name_w + pdraw.textlength(tail_txt, font=fuente_tail) > inner_w:
        while tail_txt and name_w + pdraw.textlength(tail_txt, font=fuente_tail) > inner_w:
            tail_txt = tail_txt[:-2] + "…"
            if len(tail_txt) <= 2:
                tail_txt = ""
                break
    tail_w = pdraw.textlength(tail_txt, font=fuente_tail) if tail_txt else 0
    if name_w + tail_w > inner_w:
        while label and name_w > inner_w:
            label = label[:-2] + "…"
            name_w = pdraw.textlength(label, font=name_font)
            if len(label) <= 2:
                break

    b_x0 = M                        # el texto ocupa todo el ancho del bocadillo
    tx = M + PAD
    b_x1 = tx + inner_w + PAD
    # El lienzo cubre SIEMPRE todo lo dibujado (nada se recorta por la derecha).
    W = int(
        max(
            b_x1,
            tx + name_w + tail_w,
            tx + max((_line_w(ln) for ln in lines), default=0),
        )
        + M
    )

    # --- alturas ---
    y_cursor = PAD
    if forward_label:
        y_cursor += SIZE_SMALL + 12
    header_h = 50
    y_cursor += header_h
    if reply_name or reply_text:
        y_cursor += 74 + 12  # alto de la caja de respuesta + separación
    body_h = max(1, len(lines)) * LINE_H
    y_cursor += body_h
    media_h = 0
    media_w = 0
    media_img = None
    if media_bytes:
        try:
            media_img = Image.open(io.BytesIO(media_bytes)).convert("RGBA")
            max_mw = inner_w
            scale = min(1.0, max_mw / max(1, media_img.size[0]), 360 / max(1, media_img.size[1]))
            media_w = max(1, int(media_img.size[0] * scale))
            media_h = max(1, int(media_img.size[1] * scale))
            y_cursor += media_h + 16
        except Exception:  # noqa: BLE001
            media_img = None
    # El avatar va SIEMPRE abajo a la izquierda, debajo del texto citado.
    y_cursor += AV_GAP + AV
    bubble_h = y_cursor + PAD
    H = int(bubble_h + 2 * M)
    bubble_y0 = M
    bubble_y1 = M + bubble_h

    # --- lienzo: bocadillo + sombra ---
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ldrw = ImageDraw.Draw(layer)
    fill = _rgba(_mix((24, 21, 34), accent, 0.10))
    ldrw.rounded_rectangle(
        (b_x0, bubble_y0, b_x1, bubble_y1), 30, fill=fill,
        outline=_rgba(_mix((255, 255, 255), accent, 0.35), 46), width=2,
    )
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (b_x0 + 2, bubble_y0 + 8, b_x1 + 2, bubble_y1 + 8), 30, fill=(0, 0, 0, 110)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    img = Image.alpha_composite(img, shadow)
    img = Image.alpha_composite(img, layer)
    draw = ImageDraw.Draw(img)

    # --- avatar: esquina inferior izquierda, debajo del texto ---
    av_x, av_y = tx, bubble_y1 - PAD - AV
    ring = Image.new("RGBA", (AV + 8, AV + 8), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(ring)
    rdraw.ellipse((0, 0, AV + 7, AV + 7), fill=_rgba(accent))
    if avatar_bytes:
        try:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            ava = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
            ava = ImageOps.fit(ava, (AV, AV), resample)
            mask = Image.new("L", (AV, AV), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, AV, AV), fill=255)
            ring.paste(ava, (4, 4), mask)
        except Exception:  # noqa: BLE001
            avatar_bytes = None
    if not avatar_bytes:
        base = Image.new("RGBA", (AV, AV), _rgba(accent))
        img_letter = ImageDraw.Draw(base)
        inicial = ((name or "A").strip() or "A")[:1].upper()
        f_ini = _font("bold", 56)
        iw = img_letter.textlength(inicial, font=f_ini)
        img_letter.text(((AV - iw) / 2, (AV - 68) / 2), inicial, font=f_ini, fill=(255, 255, 255, 255))
        mask = Image.new("L", (AV, AV), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, AV, AV), fill=255)
        ring.paste(base, (4, 4), mask)
    img.alpha_composite(ring, (av_x - 4, av_y - 4))

    # --- contenido del bocadillo ---
    y = bubble_y0 + PAD

    if forward_label:
        draw.text(
            (tx, y), forward_label, font=_font("med", SIZE_SMALL), fill=_rgba(DIM_COLOR)
        )
        y += SIZE_SMALL + 12

    draw.text((tx, y + 2), label, font=name_font, fill=_rgba(accent))
    if tail_txt:
        draw.text(
            (tx + name_w, y + 9), tail_txt,
            font=_font("med", SIZE_SMALL), fill=_rgba(DIM_COLOR),
        )
    y += header_h

    if reply_name or reply_text:
        pill_y0, pill_y1 = y, y + 74
        draw.rounded_rectangle(
            (tx, pill_y0, b_x1 - PAD, pill_y1), 12, fill=_rgba(PILL_BG)
        )
        draw.rectangle((tx, pill_y0 + 8, tx + 6, pill_y1 - 8), fill=_rgba(accent))
        draw.text(
            (tx + 18, pill_y0 + 8), (reply_name or "")[:40],
            font=_font("bold", 26), fill=_rgba(accent),
        )
        snippet = f"{reply_media_icon} {(reply_text or '').strip()}".strip().replace("\n", " ")
        if snippet:
            snip_font = _font("med", 25)
            while snippet and draw.textlength(snippet, font=snip_font) > (b_x1 - PAD - tx - 24):
                snippet = snippet[:-2] + "…"
                if len(snippet) <= 2:
                    break
            draw.text(
                (tx + 18, pill_y0 + 38), snippet,
                font=snip_font, fill=_rgba(DIM_COLOR),
            )
        y = pill_y1 + 12

    for ln in lines:
        _draw_rich_line(draw, ln, tx, y, SIZE_TEXT, LINE_H, img=img)
        y += LINE_H

    if media_img is not None:
        try:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            mimg = media_img.resize((media_w, media_h), resample)
            mask = Image.new("L", (media_w, media_h), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, media_w, media_h), 18, fill=255
            )
            mimg_masked = Image.new("RGBA", (media_w, media_h), (0, 0, 0, 0))
            mimg_masked.paste(mimg, (0, 0), mask)
            img.alpha_composite(mimg_masked, (int(tx), int(y + 16)))
        except Exception:  # noqa: BLE001
            pass

    # --- recorte al contenido + hueco para el sello de hora de Telegram ---
    bbox = img.getchannel("A").getbbox()
    if bbox:
        img = img.crop(bbox)
    w, h = img.size
    # Telegram pinta la hora del mensaje («3:47 AM») en una píldora gris pegada
    # a la esquina inferior derecha DEL PROPIO sticker. Se deja esa esquina en
    # transparente para que la píldora no tape el texto (como hace quot.ly).
    pad_r = int(w * 0.22)
    pad_b = int(h * 0.15)
    pad_l = int(w * 0.05)
    pad_t = int(h * 0.05)
    con_hueco = Image.new(
        "RGBA", (w + pad_l + pad_r, h + pad_t + pad_b), (0, 0, 0, 0)
    )
    con_hueco.paste(img, (pad_l, pad_t))
    img = con_hueco
    w, h = img.size
    scale = width_max / max(1, w, h)
    if scale != 1:
        resample = getattr(Image, "Resampling", Image).LANCZOS
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), resample)

    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=92)
    return buf.getvalue()