"""IA para Remi: proveedores compatibles con OpenAI y alternativas gratuitas.

Mantiene la API pública usada por bot_app.py:
AIFailure, ask_ai, generate_image, close_session, con_clave,
estado_proveedores y test_proveedor.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import quote

import aiohttp

from remi.config import load_secret_key

logger = logging.getLogger("remi")

# Límite total por petición y límite más corto para descubrir modelos.
TIMEOUT = aiohttp.ClientTimeout(total=45, connect=10, sock_read=35)
MODELS_TIMEOUT = aiohttp.ClientTimeout(total=12, connect=5, sock_read=8)
MODEL_CACHE_TTL = 900  # 15 minutos: los catálogos de modelos cambian.
MODEL_FALLBACK_TTL = 60  # 1 minuto si falló la consulta del catálogo.
MAX_MODELS_PER_PROVIDER = 5
MAX_AI_TOTAL_SECONDS = 120
MAX_CONCURRENT_REQUESTS = 3

_shared_session: aiohttp.ClientSession | None = None
_shared_session_loop: asyncio.AbstractEventLoop | None = None
_provider_semaphore: asyncio.Semaphore | None = None
_provider_semaphore_loop: asyncio.AbstractEventLoop | None = None


def _get_session() -> aiohttp.ClientSession:
    """Devuelve una ClientSession reutilizable asociada al event loop actual."""
    global _shared_session, _shared_session_loop
    loop = asyncio.get_running_loop()
    if (
        _shared_session is None
        or _shared_session.closed
        or _shared_session_loop is not loop
    ):
        connector = aiohttp.TCPConnector(limit=8, ttl_dns_cache=300)
        _shared_session = aiohttp.ClientSession(timeout=TIMEOUT, connector=connector)
        _shared_session_loop = loop
    return _shared_session


def _get_semaphore() -> asyncio.Semaphore:
    """Crea el semáforo de forma lazy asociado al event loop actual."""
    global _provider_semaphore, _provider_semaphore_loop
    loop = asyncio.get_running_loop()
    if _provider_semaphore is None or _provider_semaphore_loop is not loop:
        _provider_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        _provider_semaphore_loop = loop
    return _provider_semaphore


async def close_session() -> None:
    """Cierra la sesión HTTP compartida al apagar el bot."""
    global _shared_session, _shared_session_loop
    if _shared_session is not None and not _shared_session.closed:
        await _shared_session.close()
    _shared_session = None
    _shared_session_loop = None


_EXCLUIR = (
    "whisper", "guard", "safeguard", "orpheus", "tts", "stt", "embed",
    "moderation", "realtime", "image", "imagen", "video", "audio", "search",
)

_PROVEEDORES: List[Dict[str, Any]] = [
    {
        "nombre": "Gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "modelos_url": "https://generativelanguage.googleapis.com/v1beta/openai/models",
        "env": "GEMINI_API_KEY",
        "archivo": "gemini_key.txt",
        "preferidos": [
            "gemini-2.5-flash-lite",
            "gemini-2.5-flash",
            "gemini-2.0-flash",
        ],
    },
    {
        "nombre": "Cerebras",
        "url": "https://api.cerebras.ai/v1/chat/completions",
        "modelos_url": "https://api.cerebras.ai/v1/models",
        "env": "CEREBRAS_API_KEY",
        "archivo": "cerebras_key.txt",
        "preferidos": [
            "llama-3.3-70b",
            "llama-3.1-8b",
            "gpt-oss-120b",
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
        "solo_sufijo": ":free",
    },
    {
        "nombre": "Groq",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "modelos_url": "https://api.groq.com/openai/v1/models",
        "env": "GROQ_API_KEY",
        "archivo": "groq_key.txt",
        "preferidos": [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "openai/gpt-oss-20b",
            "openai/gpt-oss-120b",
        ],
    },
]


for _provider in _PROVEEDORES:
    _provider["key"] = load_secret_key(_provider["env"], _provider["archivo"])
    _provider["_modelos"] = []
    _provider["_modelos_at"] = 0.0
    _provider["_modelos_fallback"] = False
    _provider["_ok"] = None
    if _provider["key"]:
        logger.info("IA: clave de %s cargada", _provider["nombre"])

GROQ_API_KEY = next((p["key"] for p in _PROVEEDORES if p["nombre"] == "Groq"), "")
OPENROUTER_API_KEY = next(
    (p["key"] for p in _PROVEEDORES if p["nombre"] == "OpenRouter"), ""
)


class AIFailure(Exception):
    """Ningún proveedor de IA pudo responder."""


_FINALES = (".", "!", "?", "…", ":", ";", '"', "'", ")", "]", "}", "`", "*", "%", "~", "—")
_PALABRAS_COLGANTES = frozenset(
    """de del la el los las un una unos unas y o u e que fue es era son eran ser al
    en con para por se su sus lo le les mi tu suyo más the an of and or was is were
    to in for with that which as by from on it its at this these those a""".split()
)


def _clean(text: str) -> str:
    return (text or "").strip()


def _extraer_texto(choice: dict) -> Tuple[str, bool]:
    msg = choice.get("message") or {}
    value = msg.get("content")
    if isinstance(value, list):
        value = "".join(
            (part.get("text") or "") if isinstance(part, dict) else str(part)
            for part in value
        )
    value = _clean(str(value or ""))
    # No hacer fallback a reasoning_content/reasoning para evitar filtrar
    # pensamientos internos del modelo directamente al chat del grupo.
    finish = str(choice.get("finish_reason") or "").lower()
    hanging = (
        bool(value)
        and not value.endswith(_FINALES)
        and value.split()[-1].lower().strip("¿¡\"'«»") in _PALABRAS_COLGANTES
    )
    return value, finish == "length" or hanging


def con_clave() -> bool:
    return any(p["key"] for p in _PROVEEDORES)


def estado_proveedores() -> List[Tuple[str, bool]]:
    return [(p["nombre"], bool(p["key"])) for p in _PROVEEDORES]


def _retry_after(resp: aiohttp.ClientResponse) -> float:
    raw = resp.headers.get("Retry-After", "")
    try:
        return max(1.0, min(float(raw), 8.0))
    except (TypeError, ValueError):
        return 2.0


async def _post_completion(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, bool]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max(32, min(int(max_tokens), 6000)),
        "temperature": 0.7,
    }

    semaphore = _get_semaphore()
    for attempt in range(2):
        try:
            async with semaphore:
                async with session.post(
                    url, json=payload, headers=headers, timeout=TIMEOUT
                ) as resp:
                    if resp.status == 429 or 500 <= resp.status <= 599:
                        detail = (await resp.text())[:220]
                        if attempt == 0:
                            delay = _retry_after(resp) if resp.status == 429 else 1.0
                            logger.warning(
                                "Proveedor IA temporalmente ocupado (HTTP %s); reintento en %.1fs",
                                resp.status,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise AIFailure(f"{url.split('/')[2]} HTTP {resp.status}: {detail}")
                    if resp.status != 200:
                        detail = (await resp.text())[:220]
                        raise AIFailure(f"{url.split('/')[2]} HTTP {resp.status}: {detail}")
                    data = await resp.json(content_type=None)
            choices = data.get("choices") or []
            if not choices:
                raise AIFailure(f"{url.split('/')[2]} devolvió una respuesta vacía")
            return _extraer_texto(choices[0])
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt == 0:
                await asyncio.sleep(0.8)
                continue
            raise AIFailure(
                f"{url.split('/')[2]}: conexión/tiempo agotado ({type(exc).__name__})"
            ) from exc
    raise AIFailure("sin respuesta del proveedor")


async def _chat_con_reintento(
    session: aiohttp.ClientSession,
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, bool]:
    text, truncated = await _post_completion(
        session, url, api_key, model, prompt, system, max_tokens
    )
    if text and truncated and max_tokens >= 128:
        larger = min(6000, max(1500, max_tokens * 4))
        if larger > max_tokens:
            try:
                text2, _ = await _post_completion(
                    session, url, api_key, model, prompt, system, larger
                )
                if text2 and len(text2) > len(text):
                    return text2, False
            except Exception as exc:  # noqa: BLE001
                logger.debug("Reintento de respuesta larga falló: %s", exc)
    return text, truncated


async def _modelos_prov(
    session: aiohttp.ClientSession, provider: Dict[str, Any]
) -> List[str]:
    now = time.monotonic()
    cached = provider.get("_modelos") or []
    ttl = MODEL_FALLBACK_TTL if provider.get("_modelos_fallback") else MODEL_CACHE_TTL
    if cached and now - float(provider.get("_modelos_at") or 0) < ttl:
        return list(cached)

    ids: List[str] = []
    try:
        async with session.get(
            provider["modelos_url"],
            headers={"Authorization": f"Bearer {provider['key']}"},
            timeout=MODELS_TIMEOUT,
        ) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                ids = [
                    str(item.get("id") or item.get("name") or "")
                    for item in (data.get("data") or [])
                    if isinstance(item, dict)
                ]
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning(
            "No pude consultar modelos de %s: %s", provider["nombre"], type(exc).__name__
        )

    suffix = provider.get("solo_sufijo")
    ids = [
        model
        for model in ids
        if model
        and not any(word in model.lower() for word in _EXCLUIR)
        and (not suffix or model.endswith(suffix))
    ]
    preferred = [m for m in provider["preferidos"] if m in ids]
    ordered = preferred + [m for m in ids if m not in preferred]
    fallback = not ordered
    if fallback:
        ordered = list(provider["preferidos"])
    provider["_modelos"] = ordered
    provider["_modelos_at"] = now
    provider["_modelos_fallback"] = fallback
    return list(ordered)


async def _ask_proveedor(
    session: aiohttp.ClientSession,
    provider: Dict[str, Any],
    prompt: str,
    system: str,
    max_tokens: int,
) -> Tuple[str, str]:
    models = await _modelos_prov(session, provider)
    working = provider.get("_ok")
    if working:
        models = [working] + [m for m in models if m != working]
    failures: List[str] = []
    for model in models[:MAX_MODELS_PER_PROVIDER]:
        try:
            text, _truncated = await _chat_con_reintento(
                session, provider["url"], provider["key"], model,
                prompt, system, max_tokens,
            )
            if text:
                provider["_ok"] = model
                return model, text
        except Exception as exc:  # noqa: BLE001
            if provider.get("_ok") == model:
                provider["_ok"] = None
            failures.append(f"{model}: {str(exc)[:100]}")
            logger.warning("%s (%s) falló: %s", provider["nombre"], model, str(exc)[:180])
    raise AIFailure(
        "; ".join(failures)[:400] or f"{provider['nombre']} sin modelos disponibles"
    )


async def test_proveedor(nombre: str) -> str:
    provider = next(
        (p for p in _PROVEEDORES if p["nombre"].lower() == nombre.lower()), None
    )
    if not provider:
        raise AIFailure(f"proveedor desconocido: {nombre}")
    if not provider["key"]:
        raise AIFailure(f"sin clave de {provider['nombre']} (variable {provider['env']})")
    session = _get_session()
    model, _ = await _ask_proveedor(session, provider, "responde solo: ok", "", 32)
    return model


async def _ask_pollinations(
    session: aiohttp.ClientSession,
    prompt: str,
    system: str,
    max_tokens: int,
) -> str:
    models = ["openai-fast", "openai", "gpt-oss", "openai-large", "searchgpt"]
    failures: List[str] = []
    for model in models:
        try:
            text, _ = await _chat_con_reintento(
                session,
                "https://text.pollinations.ai/openai",
                "",
                model,
                prompt,
                system,
                max_tokens,
            )
            if text:
                return text
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{model}: {str(exc)[:100]}")
            if "402" in str(exc):
                break

    try:
        params = {"model": models[0]}
        if system:
            params["system"] = system[:500]
        async with _get_semaphore():
            async with session.get(
                f"https://text.pollinations.ai/{quote(prompt[:1800])}",
                params=params,
                timeout=TIMEOUT,
            ) as resp:
                body = _clean(await resp.text()) if resp.status == 200 else ""
                if body and "free limit" not in body.lower():
                    return body
                failures.append(f"GET HTTP {resp.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        failures.append(f"GET {type(exc).__name__}")
    raise AIFailure(" | ".join(failures)[:400] or "Pollinations sin respuesta")


async def ask_ai(prompt: str, system: str = "", max_tokens: int = 1500) -> str:
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("pregunta vacía")
    failures: List[str] = []
    deadline = time.monotonic() + MAX_AI_TOTAL_SECONDS
    session = _get_session()

    for provider in _PROVEEDORES:
        if not provider["key"]:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            _model, text = await asyncio.wait_for(
                _ask_proveedor(session, provider, prompt, system, max_tokens),
                timeout=remaining,
            )
            if text:
                return text
        except asyncio.TimeoutError:
            failures.append(f"{provider['nombre'].lower()}: tiempo máximo agotado")
            break
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{provider['nombre'].lower()}: {str(exc)[:160]}")

    remaining = deadline - time.monotonic()
    if remaining > 1:
        try:
            text = await asyncio.wait_for(
                _ask_pollinations(session, prompt, system, max_tokens),
                timeout=remaining,
            )
            if text:
                return text
        except asyncio.TimeoutError:
            failures.append("pollinations: tiempo máximo agotado")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"pollinations: {str(exc)[:160]}")
    raise AIFailure("; ".join(failures) or "sin proveedores de IA")


async def generate_image(prompt: str, width: int = 1024, height: int = 1024) -> bytes:
    prompt = _clean(prompt)
    if not prompt:
        raise AIFailure("descripción vacía")
    width = max(256, min(int(width), 1536))
    height = max(256, min(int(height), 1536))
    url = (
        f"https://image.pollinations.ai/prompt/{quote(prompt[:800])}"
        f"?width={width}&height={height}&nologo=true"
    )
    try:
        session = _get_session()
        img_timeout = aiohttp.ClientTimeout(total=120, connect=10, sock_read=100)
        async with _get_semaphore():
            async with session.get(url, timeout=img_timeout) as resp:
                if resp.status != 200:
                    raise AIFailure(f"Pollinations respondió HTTP {resp.status}")
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if content_type and not content_type.startswith("image/"):
                    raise AIFailure(
                        f"Pollinations no devolvió una imagen (Content-Type: {content_type})"
                    )
                data = await resp.read()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise AIFailure(f"No se pudo generar la imagen: {type(exc).__name__}") from exc
    if not data or len(data) < 1000:
        raise AIFailure("la imagen generada llegó vacía")
    return data