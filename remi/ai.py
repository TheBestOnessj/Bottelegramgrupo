"""IA para Remi — cadena de proveedores gratis con autodetección de modelos.

Orden de uso (el primero que funciona):

1. **Gemini** (Google AI Studio) — gratis, SIN tarjeta. Clave: GEMINI_API_KEY.
2. **Cerebras** — gratis (~1M tokens/día). Clave: CEREBRAS_API_KEY.
3. **OpenRouter** — modelos `:free`. Clave: OPENROUTER_API_KEY.
4. **Groq** — ⚠️ desde 2026 los modelos de chat se pagan por tokens.
   Clave: GROQ_API_KEY (solo si aceptas ese coste).
5. **Pollinations.ai** — gratis y SIN clave (~1 respuesta cada 45 s).

Los modelos NO van fijos en el código: cada proveedor se consulta en caliente
(endpoint /models) y se prueban del más barato al más caro hasta que uno
responda. Así el bot aguanta que los proveedores cambien de modelos.

Las claves se leen de las variables de entorno o de archivos locales
(``gemini_key.txt``, ``cerebras_key.txt``, ``openrouter_key.txt``,
``groq_key.txt``) al lado de bot.py, todos en .gitignore.
⚠️  NUNCA escribas una clave dentro del código: el repositorio es público.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp

logger = logging.getLogger("remi")

TIMEOUT = aiohttp.ClientTimeout(total=50)

# Modelos que no son de chat (se descartan al descubrir la lista de un proveedor).
_EXCLUIR = (
    "whisper", "guard", "safeguard", "orpheus", "tts", "stt", "embed",
    "moderation", "realtime", "image", "imagen", "video", "audio", "search",
)

# Proveedores con clave (gratis salvo Groq). Se prueban en este orden.
_PROVEEDORES: List[Dict[str, Any]] = [
    {
        "nombre": "Gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "modelos_url": "https://generativelanguage.googleapis.com/v1beta/openai/models",
        "env": "GEMINI_API_KEY",
        "archivo": "gemini_key.txt",
        "preferidos": [
            "gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash",
            "gemini-3.6-flash", "gemini-3.8-flash", "gemma-4-31b-it",
        ],
    },
    {
        "nombre": "Cerebras",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "modelos_url": "https://api.cerebras.ai/v1/models",
        "env": "CEREBRAS_API_KEY",
        "archivo": "cerebras_key.txt",
        "preferidos": [
            "gpt-oss-120b", "llama-3.3-70b", "qwen-3-235b-a22b-instruct",
            "llama-3.1-8b",
        ],
    },
    {
        "nombre": "OpenRouter",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "modelos_url": "https://openrouter.ai/api/v1/models",
        "env": "OPENROUTER_API_KEY",
        "archivo": "openrouter_key.txt",
        "preferidos": [
            "meta-llama/llama-3.3-70b-instruct:free",
            "deepseek/deepseek-chat:free",
            "qwen/qwen3-235b-a22b:free",
        ],
        "solo_sufijo": ":free",  # en OpenRouter solo los modelos :free son gratis
    },
    {
        "nombre": "Groq",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "modelos_url": "https://api.groq.com/openai/v1/models",
        "env": "GROQ_API_KEY",
        "archivo": "groq_key.txt",
        "preferidos": [
            "openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b",
            "llama-3.3-70b-versatile", "llama-3.1-8b-instant",
        ],
    },
]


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


for _p in _PROVEEDORES:
    _p["key"] = _load_key(_p["env"], _p["archivo"])
    _p["_modelos"] = None
    _p["_ok"] = None
    if _p["key"]:
        logger.info("IA: clave de %s cargada ✓", _p["nombre"])

# Compatibilidad con versiones anteriores del bot.
GROQ_API_KEY = next((p["key"] for p in _PROVEEDORES if p["nombre"] == "Groq"), "")
OPENROUTER_API_KEY = next(
    (p["key"] for p in _PROVEEDORES if p["nombre"] == "OpenRouter"), ""
)


class AIFailure(Exception):
    """Ningún proveedor de IA pudo responder."""


# Finales de frase normales (no parecen un corte).
_FINALES = (".", "!", "?", "…", ":", ";", '"', "'", ")", "]", "}", "`", "*", "%", "~", "—")

# Palabras con las que NADIE termina una frase salvo que el texto se cortara.
_PALABRAS_COLGANTES = frozenset(
    """de del la el los las un una unos unas y o u e que fue es era son eran ser al
    en con para por se su sus lo le les mi tu suyo más the an of and or was is were
    to in for with that which as by from on it its at this these those a""".split()
)


def _clean(text: str) -> str:
    return (text or "").strip()


def _extraer_texto(choice: dict) -> Tuple[str, bool]:
    """(texto, truncado) de una opción de respuesta estilo OpenAI.

    `truncado` es True cuando el modelo se cortó por límite de tokens
    (finish_reason = "length"), es decir: la respuesta llegó a medias.
    """
    msg = choice.get("message") or {}
    texto = msg.get("content")
    if isinstance(texto, list):
        texto = "".join(
            (p.get("text") or "") if isinstance(p, dict) else str(p) for p in texto
        )
    texto = _clean(str(texto or ""))
    if not texto:
        # Algunos modelos de razonamiento dejan el texto en reasoning_content.
        texto = _clean(str(msg.get("reasoning_content") or msg.get("reasoning") or ""))
    finish = str(choice.get("finish_reason") or "").lower()
    # Corte detectado: lo dice el proveedor ("length") o lo delata el texto
    # mismo — se quedó a media frase colgando de una palabra de enlace.
    colgando = (
        bool(texto)
        and not texto.endswith(_FINALES)
        and texto.split()[-1].lower().strip("¿¡\"'«»") in _PALABRAS_COLGANTES
    )
    return texto, finish == "length" or colgando


async def _chat_con_reintento(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, bool]:
    """Pide la respuesta y, si llegó cortada, repite con mucho más margen.

    Los modelos de razonamiento (Gemini 2.5/3.x, gpt-oss, deepseek-r1…) se
    gastan parte del presupuesto «pensando»; con un límite bajo la respuesta
    visible se corta a media frase. Aquí se reintenta con ×4 de tokens.
    """
    texto, truncado = await _chat_completion(
        session, url, api_key, model, prompt, system, max_tokens
    )
    if texto and truncado:
        mas = min(6000, max(1500, max_tokens * 4))
        if mas > max_tokens:
            logger.info("Respuesta cortada en %s; reintento con %s tokens", model, mas)
            try:
                texto2, _ = await _chat_completion(
                    session, url, api_key, model, prompt, system, mas
                )
                if texto2 and len(texto2) > len(texto):
                    texto, truncado = texto2, False
            except Exception as exc:  # noqa: BLE001 — se queda con lo que haya
                logger.debug("Reintento con más tokens falló: %s", exc)
    return texto, truncado


def con_clave() -> bool:
    """¿Hay algún proveedor con clave configurada?"""
    return any(p["key"] for p in _PROVEEDORES)


def estado_proveedores() -> List[Tuple[str, bool]]:
    """[(nombre, tiene_clave), ...] para mostrar el estado en el chat."""
    return [(p["nombre"], bool(p["key"])) for p in _PROVEEDORES]


async def _chat_completion(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, bool]:
    """Llamada estilo OpenAI → (texto, truncado_por_límite_de_tokens)."""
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
    return _extraer_texto(choices[0])


async def _modelos_prov(
    session: aiohttp.ClientSession, prov: Dict[str, Any]
) -> List[str]:
    """Modelos de chat del proveedor (descubiertos en caliente)."""
    if prov.get("_modelos"):
        return prov["_modelos"]
    ids: List[str] = []
    try:
        async with session.get(
            prov["modelos_url"],
            headers={"Authorization": f"Bearer {prov['key']}"},
            timeout=TIMEOUT,
        ) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                bruto = data.get("data") or []
                ids = [
                    (m.get("id") or m.get("name") or "")
                    for m in bruto
                    if isinstance(m, dict)
                ]
                ids = [i.split("/")[-1] if i.startswith("models/") else i for i in ids]
    except Exception as exc:  # noqa: BLE001
        logger.warning("No pude listar los modelos de %s: %s", prov["nombre"], exc)
    sufijo = prov.get("solo_sufijo")
    ids = [
        i for i in ids
        if i
        and not any(x in i.lower() for x in _EXCLUIR)
        and (not sufijo or i.endswith(sufijo))
    ]
    orden = [m for m in prov["preferidos"] if m in ids]
    orden += [i for i in ids if i not in orden]
    if not orden:
        orden = list(prov["preferidos"])
    prov["_modelos"] = orden
    return orden


async def _ask_proveedor(
    session: aiohttp.ClientSession,
    prov: Dict[str, Any],
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, str]:
    """Prueba los modelos del proveedor hasta que uno responda → (modelo, texto)."""
    modelos = await _modelos_prov(session, prov)
    if prov.get("_ok"):
        modelos = [prov["_ok"]] + [m for m in modelos if m != prov["_ok"]]
    fallos: List[str] = []
    for modelo in modelos[:5]:
        try:
            texto, _truncado = await _chat_con_reintento(
                session, prov["url"], prov["key"], modelo, prompt, system, max_tokens
            )
            if texto:
                prov["_ok"] = modelo
                return modelo, texto
        except Exception as exc:  # noqa: BLE001
            fallos.append(f"{modelo}: {exc}")
            logger.warning("%s (%s) falló: %s", prov["nombre"], modelo, exc)
    raise AIFailure("; ".join(fallos)[:400] or f"{prov['nombre']} sin modelos de chat")


async def test_proveedor(nombre: str) -> str:
    """Prueba en real un proveedor con clave. Devuelve el modelo que responde."""
    prov = next((p for p in _PROVEEDORES if p["nombre"].lower() == nombre.lower()), None)
    if not prov:
        raise AIFailure(f"proveedor desconocido: {nombre}")
    if not prov["key"]:
        raise AIFailure(f"sin clave de {prov['nombre']} (variable {prov['env']})")
    async with aiohttp.ClientSession() as session:
        modelo, _texto = await _ask_proveedor(
            session, prov, "responde solo: ok", "", 16
        )
    return modelo


async def _ask_pollinations(
    session: aiohttp.ClientSession, prompt: str, system: str, max_tokens: int
) -> str:
    # Modelos gratuitos actuales de Pollinations (el catálogo cambia con el tiempo:
    # los antiguos «mistral»/«deepseek» ya devuelven 404/402).
    modelos = ["openai-fast", "openai", "gpt-oss", "openai-large", "searchgpt"]
    fallos: List[str] = []
    # 1) Endpoint OpenAI-compatible con modelos VÁLIDOS (el alias por defecto
    #    de Pollinations está roto a fecha de hoy).
    for modelo in modelos:
        try:
            texto, _truncado = await _chat_con_reintento(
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
        params = {"model": modelos[0]}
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


async def ask_ai(prompt: str, system: str = "", max_tokens: int = 1500) -> str:
    """Pregunta a la IA. Lanza AIFailure si ningún proveedor responde."""
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("pregunta vacía")
    fallos: List[str] = []
    async with aiohttp.ClientSession() as session:
        # 1) Proveedores con clave (gratis primero; Groq al final por ser de pago).
        for prov in _PROVEEDORES:
            if not prov["key"]:
                continue
            try:
                _modelo, texto = await _ask_proveedor(
                    session, prov, prompt, system, max_tokens
                )
                if texto:
                    return texto
            except Exception as exc:  # noqa: BLE001
                fallos.append(f"{prov['nombre'].lower()}: {exc}")
        # 2) Pollinations: gratis y sin clave.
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
