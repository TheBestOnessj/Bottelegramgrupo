"""IA gratis para Remi — sin coste y sin configuración obligatoria.

Cadena de proveedores (se usa el primero que funcione):

1. Si hay claves gratuitas configuradas, se usan primero (más estables):
   - Groq (https://console.groq.com) con Llama 3.3 70B.
   - OpenRouter con modelos ``:free``.
   Las claves se leen de las variables de entorno GROQ_API_KEY /
   OPENROUTER_API_KEY, o de los archivos locales ``groq_key.txt`` /
   ``openrouter_key.txt`` (al lado de bot.py y añadidos a .gitignore).
   ⚠️  NUNCA escribas una clave dentro del código: el repositorio es público
   y cualquiera podría usar tu cuota.
2. Si no hay claves, se usa **Pollinations.ai**: gratis, sin clave y sin
   registro (texto tipo GPT e imágenes).

Con esto el bot tiene IA funcionando sin gastar nada: basta con no configurar
ninguna clave, o con añadir una (gratis) si se quiere más calidad.
"""
from __future__ import annotations

import logging
import os
from typing import List, Optional
from urllib.parse import quote

import aiohttp

logger = logging.getLogger("remi")

TIMEOUT = aiohttp.ClientTimeout(total=50)


def _load_key(env_name: str, file_name: str) -> str:
    """Clave desde variable de entorno o desde un archivo local al lado de bot.py.

    En el archivo se ignoran líneas vacías, comentarios (#) y el texto de
    ejemplo (PEGA_AQUI...), para que sirva de plantilla.
    """
    valor = (os.environ.get(env_name) or "").strip()
    if valor:
        return valor
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for ruta in (os.path.join(raiz, file_name), file_name):
        try:
            with open(ruta, "r", encoding="utf-8") as fh:
                lineas = fh.readlines()
        except OSError:
            continue
        for linea in lineas:
            linea = linea.strip()
            if not linea or linea.startswith("#"):
                continue
            if "pega_aqui" in linea.lower() or "tu_clave" in linea.lower():
                continue
            return linea
    return ""


# Claves gratuitas opcionales (si están vacías, manda Pollinations).
GROQ_API_KEY = _load_key("GROQ_API_KEY", "groq_key.txt")
OPENROUTER_API_KEY = _load_key("OPENROUTER_API_KEY", "openrouter_key.txt")

GROQ_MODELS = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"

if GROQ_API_KEY:
    logger.info("IA: clave de Groq cargada ✓")
if OPENROUTER_API_KEY:
    logger.info("IA: clave de OpenRouter cargada ✓")


class AIFailure(Exception):
    """Ningún proveedor de IA pudo responder."""


def _clean(text: str) -> str:
    return (text or "").strip()


async def _chat_completion(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
    extra_headers: Optional[dict] = None,
) -> str:
    """Llamada estilo OpenAI (la entienden Groq, OpenRouter y Pollinations)."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers:
        headers.update(extra_headers)
    messages: List[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.7,
    }
    async with session.post(url, json=payload, headers=headers, timeout=TIMEOUT) as resp:
        if resp.status != 200:
            body = (await resp.text())[:200]
            raise AIFailure(f"{url.split('/')[2]} respondió HTTP {resp.status}: {body}")
        data = await resp.json(content_type=None)
    choices = data.get("choices") or []
    if not choices:
        raise AIFailure(f"{url.split('/')[2]} devolvió una respuesta vacía")
    return _clean((choices[0].get("message") or {}).get("content", ""))


async def _ask_pollinations(
    session: aiohttp.ClientSession, prompt: str, system: str, max_tokens: int
) -> str:
    # 1) Endpoint OpenAI-compatible (sin clave).
    try:
        texto = await _chat_completion(
            session,
            "https://text.pollinations.ai/openai",
            "",
            "openai",
            prompt,
            system,
            max_tokens,
        )
        if texto:
            return texto
    except AIFailure:
        raise
    except Exception as exc:  # noqa: BLE001 — se intenta la vía simple
        logger.warning("Pollinations (openai) falló: %s", exc)
    # 2) Vía simple: GET directo que devuelve texto plano.
    url = f"https://text.pollinations.ai/{quote(prompt[:2000])}"
    params = {"model": "openai"}
    if system:
        params["system"] = system[:500]
    async with session.get(url, params=params, timeout=TIMEOUT) as resp:
        if resp.status != 200:
            raise AIFailure(f"pollinations.ai respondió HTTP {resp.status}")
        texto = _clean(await resp.text())
    if not texto:
        raise AIFailure("pollinations.ai devolvió una respuesta vacía")
    return texto


async def ask_ai(prompt: str, system: str = "", max_tokens: int = 800) -> str:
    """Pregunta a la IA. Lanza AIFailure si ningún proveedor responde."""
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("pregunta vacía")
    fallos: List[str] = []
    async with aiohttp.ClientSession() as session:
        # 1) Claves gratuitas configuradas (si las hay).
        if GROQ_API_KEY:
            for modelo in GROQ_MODELS:
                try:
                    texto = await _chat_completion(
                        session,
                        "https://api.groq.com/openai/v1/chat/completions",
                        GROQ_API_KEY,
                        modelo,
                        prompt,
                        system,
                        max_tokens,
                    )
                    if texto:
                        return texto
                except Exception as exc:  # noqa: BLE001
                    fallos.append(f"groq/{modelo}: {exc}")
                    logger.warning("Groq (%s) falló: %s", modelo, exc)
        if OPENROUTER_API_KEY:
            try:
                texto = await _chat_completion(
                    session,
                    "https://openrouter.ai/api/v1/chat/completions",
                    OPENROUTER_API_KEY,
                    OPENROUTER_MODEL,
                    prompt,
                    system,
                    max_tokens,
                )
                if texto:
                    return texto
            except Exception as exc:  # noqa: BLE001
                fallos.append(f"openrouter: {exc}")
                logger.warning("OpenRouter falló: %s", exc)
        # 2) Pollinations: gratis y sin clave (siempre disponible como respaldo).
        try:
            texto = await _ask_pollinations(session, prompt, system, max_tokens)
            if texto:
                return texto
        except Exception as exc:  # noqa: BLE001
            fallos.append(f"pollinations: {exc}")
            logger.warning("Pollinations falló: %s", exc)
    raise AIFailure("; ".join(fallos) or "sin proveedores de IA")


async def generate_image(prompt: str, width: int = 1024, height: int = 1024) -> bytes:
    """Genera una imagen con IA (Pollinations, gratis y sin clave). Lanza AIFailure."""
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("descripción vacía")
    url = (
        f"https://image.pollinations.ai/prompt/{quote(prompt[:800])}"
        f"?width={width}&height={height}&nologo=true"
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
            if resp.status != 200:
                raise AIFailure(f"pollinations.ai respondió HTTP {resp.status}")
            data = await resp.read()
    if not data or len(data) < 1000:
        raise AIFailure("la imagen generada llegó vacía")
    return data
