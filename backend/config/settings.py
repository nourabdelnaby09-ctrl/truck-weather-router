import os
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "development-only-key")
DEBUG = os.getenv("DJANGO_DEBUG", "true").lower() == "true"
ALLOWED_HOSTS = [host.strip() for host in os.getenv(
    "DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1"
).split(",") if host.strip()]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    "corsheaders",
    "routing",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
]

CORS_ALLOWED_ORIGINS = os.getenv(
    "CORS_ALLOWED_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173",
)
CORS_ALLOWED_ORIGINS = [
    origin if "://" in origin else f"https://{origin}"
    for value in CORS_ALLOWED_ORIGINS.split(",")
    if (origin := value.strip())
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
STATIC_URL = "/static/"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

USE_TZ = True
TIME_ZONE = "UTC"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
ROUTING_API_URL = os.getenv(
    "ROUTING_API_URL",
    "https://router.project-osrm.org/route/v1/driving",
).rstrip("/")


def _weather_cache_location():
    """Writable directory for the forecast cache, or None to stay in memory.

    The forecast cache has to outlive a worker restart and be shared by every
    worker, otherwise each cold start re-fetches a whole trip from the weather
    service. A read-only filesystem falls back to the in-memory cache rather
    than breaking startup.
    """
    location = os.getenv("WEATHER_CACHE_DIR", "/tmp/weather-forecast-cache")
    try:
        os.makedirs(location, exist_ok=True)
        # A unique probe file: the prewarm child and Gunicorn can start together,
        # and a shared name would make the loser look unwritable.
        with tempfile.NamedTemporaryFile(dir=location, prefix=".writable-") as handle:
            handle.write(b"ok")
    except OSError:
        return None
    return location


_WEATHER_CACHE_DIR = _weather_cache_location()
CACHES = {
    "default": {
        "BACKEND": (
            "django.core.cache.backends.filebased.FileBasedCache"
            if _WEATHER_CACHE_DIR
            else "django.core.cache.backends.locmem.LocMemCache"
        ),
        "LOCATION": _WEATHER_CACHE_DIR or "weather-forecast-cache",
        "TIMEOUT": 60 * 60,
        # MAX_ENTRIES belongs in OPTIONS: at the top level the backends ignore it
        # and cull a shared forecast cache at their 300-entry default.
        "OPTIONS": {"MAX_ENTRIES": 20000},
    }
}
