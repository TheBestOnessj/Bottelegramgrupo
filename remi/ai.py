"""IA para Remi — cadena de proveedores con autodetección.

1. **Groq** (si hay clave): los modelos cambian con el tiempo, así que el bot
   DESCUBRE en caliente los modelos disponibles de la cuenta (endpoint
   /openai/v1/models) y prueba del más barato al más caro hasta que uno
   responda. Nada de nombres fijos que caduquen.
2. **OpenRouter** (si hay clave): modelos ``:free``.
3. **Pollinations.ai**: gratis y sin clave, con modelos válidos actuales y
   aviso cuando alcanza el límite gratuito (~1 respuesta cada 45 s).

Las claves se leen de las variables de entorno GROQ_API_KEY /
OPENROUTER_API_KEY o de los archivos locales ``groq_key.txt`` /
``openrouter_key.txt`` (al lado de bot.py, en .gitignore).
⚠️  NUNCA escribas una clave dentro del código: el repositorio es público.
"""
from __future__ import annotations

import logging
import os
from typing import List, Optional, Tuple
from urllib.parse import quote

import aiohttp

logger = logging.getLogger("remi")

TIMEOUT = aiohttp.ClientTimeout(total=50)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_LIST_URL = "https://api.groq.com/openai/v1/models"
# Preferencia: lo barato primero (los Llama pasaron a plan Enterprise y ya no
# están en el plan de desarrollador; la lista se descubre igualmente).
GROQ_PREFERIDOS = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
]
# Modelos de Pollinations que siguen activos (el alias por defecto está roto).
POLLINATIONS_MODELOS = ["mistral", "deepseek", "openai-large", "searchgpt"]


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

if GROQ_API_KEY:
    logger.info("IA: clave de Groq cargada ✓")
if OPENROUTER_API_KEY:
    logger.info("IA: clave de OpenRouter cargada ✓")

# Modelo de Groq que funcionó la última vez (se recuerda para no probar de más).
_groq_modelo_ok: Optional[str] = None
_groq_modelos_cache: Optional[List[str]] = None


class AIFailure(Exception):
    """Ningún proveedor de IA pudo responder."""


def _clean(text: str) -> str:
    return (text or "").strip()


def con_clave() -> bool:
    """¿Hay algún proveedor con clave configurada?"""
    return bool(GROQ_API_KEY or OPENROUTER_API_KEY)


async def _chat_completion(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
) -> str:
    """Llamada estilo OpenAI (la entienden Groq, OpenRouter y Pollinations)."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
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
        body = await resp.text()
        if resp.status != 200:
            raise AIFailure(f"{url.split('/')[2]} HTTP {resp.status}: {body[:180]}")
        data = await resp.json(content_type=None)
    choices = data.get("choices") or []
    if not choices:
        raise AIFailure(f"{url.split('/')[2]} devolvió una respuesta vacía")
    return _clean((choices[0].get("message") or {}).get("content", ""))


async def _modelos_groq(session: aiohttp.ClientSession) -> List[str]:
    """Modelos de chat de la cuenta de Groq (descubiertos en caliente)."""
    global _groq_modelos_cache
    if _groq_modelos_cache:
        return _groq_modelos_cache
    ids: List[str] = []
    try:
        async with session.get(
            GROQ_LIST_URL,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=TIMEOUT,
        ) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                ids = [m.get("id", "") for m in (data.get("data") or []) if m.get("id")]
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude listar los modelos de Groq: %s", exc)
    excluir = ("whisper", "prompt-guard", "guard", "safeguard", "orpheus", "tts", "stt")
    ids = [i for i in ids if not any(x in i.lower() for x in excluir)]
    orden = [m for m in GROQ_PREFERIDOS if m in ids]
    orden += [i for i in ids if i not in orden]
    if not orden:
        orden = list(GROQ_PREFERIDOS)
    _groq_modelos_cache = orden
    return orden


async def _ask_groq(
    session: aiohttp.ClientSession, prompt: str, system: str, max_tokens: int
) -> Tuple[str, str]:
    """Prueba los modelos de Groq hasta que uno responda. Devuelve (modelo, texto)."""
    global _groq_modelo_ok
    modelos = await _modelos_groq(session)
    if _groq_modelo_ok:
        modelos = [_groq_modelo_ok] + [m for m in modelos if m != _groq_modelo_ok]
    fallos: List[str] = []
    for modelo in modelos[:6]:
        try:
            texto = await _chat_completion(
                session, GROQ_CHAT_URL, GROQ_API_KEY, modelo, prompt, system, max_tokens
            )
            if texto:
                _groq_modelo_ok = modelo
                return modelo, texto
        except Exception as exc:  # noqa: BLE001
            fallos.append(f"{modelo}: {exc}")
            logger.warning("Groq (%s) falló: %s", modelo, exc)
    raise AIFailure("; ".join(fallos) or "Groq no tiene modelos de chat disponibles")


async def test_groq() -> str:
    """Prueba Groq en real. Devuelve el nombre del modelo que responde."""
    if not GROQ_API_KEY:
        raise AIFailure("sin clave de Groq (variable GROQ_API_KEY)")
    async with aiohttp.ClientSession() as session:
        modelo, _texto = await _ask_groq(session, "responde solo: ok", "", 16)
    return modelo


async def _ask_openrouter(
    session: aiohttp.ClientSession, prompt: str, system: str, max_tokens: int
) -> str:
    return await _chat_completion(
        session,
        "https://openrouter.ai/api/v1/chat/completions",
        OPENROUTER_API_KEY,
        "meta-llama/llama-3.3-70b-instruct:free",
        prompt,
        system,
        max_tokens,
    )


async def _ask_pollinations(
    session: aiohttp.ClientSession, prompt: str, system: str, max_tokens: int
) -> str:
    fallos: List[str] = []
    # 1) Endpoint OpenAI-compatible con modelos VÁLIDOS (el alias por defecto
    #    de Pollinations está roto a fecha de hoy).
    for modelo in POLLINATIONS_MODELOS:
        try:
            texto = await _chat_completion(
                session,
                "https://text.pollinations.ai/openai",
                "",
                modelo,
                prompt,
                system,
                max_tokens,
            )
            if texto:
                return texto
        except Exception as exc:  # noqa: BLE001
            fallos.append(f"{modelo}: {exc}")
            if "402" in str(exc):
                # Límite gratuito (~1 respuesta / 45 s por red): no insistas más.
                break
    # 2) Vía simple: GET directo que devuelve texto plano.
    try:
        url = f"https://text.pollinations.ai/{quote(prompt[:2000])}"
        params = {"model": POLLINATIONS_MODELOS[0]}
        if system:
            params["system"] = system[:500]
        async with session.get(url, params=params, timeout=TIMEOUT) as resp:
            texto = _clean(await resp.text()) if resp.status == 200 else ""
            if texto and "free limit" not in texto.lower():
                return texto
            fallos.append(f"get: HTTP {resp.status}")
    except Exception as exc:  # noqa: BLE001
        fallos.append(f"get: {exc}")
    raise AIFailure(" | ".join(fallos)[:400] or "pollinations.ai sin respuesta")


async def ask_ai(prompt: str, system: str = "", max_tokens: int = 800) -> str:
    """Pregunta a la IA. Lanza AIFailure si ningún proveedor responde."""
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("pregunta vacía")
    fallos: List[str] = []
    async with aiohttp.ClientSession() as session:
        # 1) Groq (con clave): modelos descubiertos en caliente.
        if GROQ_API_KEY:
            try:
                _modelo, texto = await _ask_groq(session, prompt, system, max_tokens)
                if texto:
                    return texto
            except Exception as exc:  # noqa: BLE001
                fallos.append(f"groq: {exc}")
        # 2) OpenRouter (con clave).
        if OPENROUTER_API_KEY:
            try:
                texto = await _ask_openrouter(session, prompt, system, max_tokens)
                if texto:
                    return texto
            except Exception as exc:  # noqa: BLE001
                fallos.append(f"openrouter: {exc}")
        # 3) Pollinations: gratis y sin clave.
        try:
            texto = await _ask_pollinations(session, prompt, system, max_tokens)
            if texto:
                return texto
        except Exception as exc:  # noqa: BLE001
            fallos.append(f"pollinations: {exc}")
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
