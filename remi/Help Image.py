"""Imagen de ayuda (tarjetas con comando + descripción) para los módulos de Remi."""
from __future__ import annotations

import io
import os
import re
from typing import Any, Dict, List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")

# Paleta Remi: fondo azul noche, acento rosa → violeta
BG = (15, 15, 28)
CARD = (28, 28, 50)
CARD_LINE = (52, 52, 88)
PINK = (255, 51, 153)
VIOLET = (125, 90, 255)
PILL = (58, 28, 70)
PILL_TXT = (255, 150, 205)
DESC = (205, 205, 225)
MUTED = (120, 120, 150)

W = 780
MARGIN = 26
GAP = 18
PAD = 26
ACCENT_W = 8
RADIUS = 24
CMD_SIZE = 29
DESC_SIZE = 27
DESC_LH = 40
MAX_H = 1240  # Telegram baja la calidad de las fotos de más de 1280 px

_FONTS: Dict[Tuple[str, int], Any] = {}


def _font(kind: str, size: int):
    key = (kind, size)
    if key in _FONTS:
        return _FONTS[key]
    name = "Poppins-Bold.ttf" if kind == "bold" else "Poppins-Medium.ttf"
    paths = [
        os.path.join(_FONT_DIR, name),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if kind == "bold"
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    font = None
    for p in paths:
        try:
            font = ImageFont.truetype(p, size)
            break
        except Exception:
            continue
    _FONTS[key] = font or ImageFont.load_default()
    return _FONTS[key]


_EMOJI = re.compile(
    "[\U0001F000-\U0001FFFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]", re.UNICODE
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _EMOJI.sub("", text or "")).strip()


def _wrap(text: str, width: int, font) -> List[str]:
    lines: List[str] = []
    cur = ""
    for word in text.split(" "):
        while word and font.getlength(word) > width:  # palabra más ancha que la tarjeta
            cut = len(word)
            while cut > 1 and font.getlength(word[:cut]) > width:
                cut -= 1
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(word[:cut])
            word = word[cut:]
        if not word:
            continue
        test = f"{cur} {word}".strip()
        if font.getlength(test) <= width:
            cur = test
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def _gradient(w: int, h: int) -> Image.Image:
    strip = Image.new("RGB", (max(1, w), 1))
    px = strip.load()
    for x in range(max(1, w)):
        t = x / max(1, w - 1)
        px[x, 0] = tuple(int(PINK[i] + (VIOLET[i] - PINK[i]) * t) for i in range(3))
    return strip.resize((max(1, w), max(1, h)), Image.Resampling.NEAREST)


def _cards(commands: Sequence[Tuple[str, str]]):
    inner = W - 2 * MARGIN - ACCENT_W - 2 * PAD
    f_cmd, f_desc = _font("med", CMD_SIZE), _font("med", DESC_SIZE)
    out = []
    for cmd, desc in commands:
        c_lines = _wrap(_clean(cmd), inner - 36, f_cmd)
        d_lines = _wrap(_clean(desc), inner, f_desc)
        pill_h = len(c_lines) * 40 + 20
        h = PAD + pill_h + 16 + len(d_lines) * DESC_LH + PAD - 6
        out.append((c_lines, d_lines, pill_h, h))
    return out


def render_module_images(
    name: str, commands: Sequence[Tuple[str, str]]
) -> List[bytes]:
    """Devuelve una o más imágenes PNG (si hay muchos comandos se parten en páginas)."""
    title_lines = _wrap(_clean(name), W - 2 * MARGIN - 80, _font("bold", 44))
    head_h = 70 + len(title_lines) * 58 + 24
    foot_h = 56

    cards = _cards(commands)
    pages: List[List[Any]] = []
    cur: List[Any] = []
    used = head_h + foot_h + GAP
    for card in cards:
        if cur and used + card[3] + GAP > MAX_H - 2 * MARGIN:
            pages.append(cur)
            cur, used = [], head_h + foot_h + GAP
        cur.append(card)
        used += card[3] + GAP
    pages.append(cur)

    images: List[bytes] = []
    for page_cards in pages:
        body = sum(c[3] + GAP for c in page_cards)
        total_h = MARGIN + head_h + GAP + body + foot_h
        img = Image.new("RGB", (W, total_h), BG)
        d = ImageDraw.Draw(img)

        # cabecera con degradado
        hw = W - 2 * MARGIN
        mask = Image.new("L", (hw, head_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, hw - 1, head_h - 1], RADIUS, fill=255)
        img.paste(_gradient(hw, head_h), (MARGIN, MARGIN), mask)
        d.text((MARGIN + 36, MARGIN + 52), "COMANDOS DISPONIBLES",
               font=_font("med", 21), fill=(255, 230, 245), anchor="ls")
        y = MARGIN + 52 + 52
        for ln in title_lines:
            d.text((MARGIN + 36, y), ln, font=_font("bold", 44), fill=(255, 255, 255), anchor="ls")
            y += 58

        # tarjetas
        y = MARGIN + head_h + GAP
        f_cmd, f_desc = _font("med", CMD_SIZE), _font("med", DESC_SIZE)
        for c_lines, d_lines, pill_h, h in page_cards:
            x0, x1 = MARGIN, W - MARGIN
            d.rounded_rectangle([x0, y, x1, y + h], RADIUS, fill=CARD, outline=CARD_LINE, width=2)
            d.rounded_rectangle([x0 + 14, y + 22, x0 + 14 + ACCENT_W, y + h - 22], 4, fill=PINK)
            tx = x0 + ACCENT_W + PAD + 14
            pill_w = int(max(f_cmd.getlength(l) for l in c_lines)) + 36
            d.rounded_rectangle([tx, y + PAD, tx + pill_w, y + PAD + pill_h], 18, fill=PILL)
            cy = y + PAD + 10 + 30
            for ln in c_lines:
                d.text((tx + 18, cy), ln, font=f_cmd, fill=PILL_TXT, anchor="ls")
                cy += 40
            dy = y + PAD + pill_h + 16 + 28
            for ln in d_lines:
                d.text((tx, dy), ln, font=f_desc, fill=DESC, anchor="ls")
                dy += DESC_LH
            y += h + GAP

        d.text((W // 2, total_h - 22), "Remi  ·  Panel de ayuda",
               font=_font("med", 20), fill=MUTED, anchor="ms")
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        images.append(buf.getvalue())
    return images