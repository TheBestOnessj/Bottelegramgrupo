"""Configuración y logging de Remi."""
import logging
import os

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("remi")

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.getenv("TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SQLITE_PATH = os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "bot_local.db")).strip() or os.path.join(
    BASE_DIR, "bot_local.db"
)
_raw_port = (os.getenv("PORT") or "10000").strip()
try:
    PORT = int(_raw_port) if _raw_port else 10000
except ValueError:
    PORT = 10000

WELCOME_VIDEO_PATH = os.getenv(
    "WELCOME_VIDEO_PATH", os.path.join(BASE_DIR, "welcome.mp4")
)
WELCOME_GIF_PATH = os.getenv(
    "WELCOME_GIF_PATH", os.path.join(BASE_DIR, "welcome.gif")
)
# GIF que acompaña al aviso de baneo (por defecto se busca junto a bot.py).
BAN_GIF_PATH = os.getenv(
    "BAN_GIF_PATH",
    os.path.join(BASE_DIR, "thanos_1.3x.gif"),
)
# GIF de celebración al aceptar un matrimonio (por defecto: boda.gif junto a bot.py).
WEDDING_GIF_PATH = os.getenv(
    "WEDDING_GIF_PATH",
    os.path.join(BASE_DIR, "boda.gif"),
)
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/soportebotremi")
# Canal de anuncios del bot: aparece el botón "📢 Anuncios" en el /start.
ANNOUNCE_URL = os.getenv("ANNOUNCE_URL", "https://t.me/anuncioaremibot").strip()
FEEDBACK_CHAT = os.getenv("FEEDBACK_CHAT", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

_SUDO_TOKENS = [
    x.strip()
    for x in os.getenv("SUDO_USERS", "").replace(" ", "").split(",")
    if x.strip()
]
# Los IDs de usuario en Telegram son siempre enteros positivos.
SUDO_USERS: set = {
    int(x) for x in _SUDO_TOKENS if x.isdigit()
}
SUDO_USERNAMES: set = {
    x.lstrip("@").lower() for x in _SUDO_TOKENS if not x.isdigit() and not x.lstrip("-").isdigit()
}


def load_secret_key(env_name: str, file_name: str) -> str:
    """Lee una clave desde variable de entorno o desde un archivo local."""
    value = (os.environ.get(env_name) or "").strip()
    if value:
        return value
    for path in (os.path.join(BASE_DIR, file_name), file_name):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if "pega_aqui" in low or "tu_clave" in low:
                continue
            return line
    return ""


def validate_config() -> None:
    """Valida los parámetros mínimos necesarios antes de arrancar el bot."""
    if not TOKEN:
        raise RuntimeError(
            "Falta la variable de entorno TOKEN (obtén tu token con @BotFather)."
        )
    if SUDO_USERNAMES:
        logger.warning(
            "SUDO_USERS incluye @usuarios (%s). En producción es más seguro "
            "usar únicamente IDs numéricos positivos.",
            ", ".join(sorted(SUDO_USERNAMES)),
        )