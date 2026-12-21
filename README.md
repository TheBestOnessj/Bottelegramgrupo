# Remi — Bot de administración para grupos de Telegram

Bot de Telegram escrito en Python (`python-telegram-bot`) para moderación, antispam, federaciones, citas estilo *quot.ly*, ranking de actividad, matrimonios, AFK e integración con proveedores de IA.

## Requisitos

- Python 3.10 o superior
- Dependencias en `requirements.txt`

## Instalación

```bash
python -m venv .venv
source .venv/bin/activate  # En Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Variables de entorno

| Variable | Obligatoria | Descripción |
|---|---|---|
| `TOKEN` | Sí | Token del bot obtenido en `@BotFather` |
| `DATABASE_URL` | No | URL de PostgreSQL. Si se omite, usa SQLite local (`bot_local.db`) |
| `SQLITE_PATH` | No | Ruta personalizada para SQLite cuando no hay PostgreSQL |
| `SUDO_USERS` | No | IDs numéricos y/o `@usuarios` separados por comas para comandos de desarrollador |
| `PORT` | No | Puerto HTTP para el servidor de salud (por defecto `10000`) |
| `GEMINI_API_KEY` | No | Clave de API para Gemini |
| `CEREBRAS_API_KEY` | No | Clave de API para Cerebras |
| `OPENROUTER_API_KEY` | No | Clave de API para OpenRouter |
| `GROQ_API_KEY` | No | Clave de API para Groq |
| `SUPPORT_URL` | No | Enlace al grupo de soporte |
| `ANNOUNCE_URL` | No | Enlace al canal de anuncios |
| `FEEDBACK_CHAT` | No | ID de chat donde reenviar feedback |

Las claves de IA también pueden colocarse en archivos locales (`gemini_key.txt`, `cerebras_key.txt`, `openrouter_key.txt`, `groq_key.txt`), ya excluidos en `.gitignore`.

## Ejecución

```bash
python bot.py
```

## Privacidad

Consulta [PRIVACIDAD.md](PRIVACIDAD.md).
