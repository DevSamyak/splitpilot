import os
from pathlib import Path
from urllib.parse import urlsplit

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", interpolate=False)

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY.strip():
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY before starting SplitPilot.")

debug_value = os.environ.get("DJANGO_DEBUG", "0")
if debug_value not in {"0", "1"}:
    raise ImproperlyConfigured("DJANGO_DEBUG must be 0 or 1.")
DEBUG = debug_value == "1"

ALLOWED_HOSTS = [
    host.strip() for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "").split(",")
    if host.strip()
]
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]

database_url = os.environ.get("DATABASE_URL", "")
if not database_url.startswith(("postgresql://", "postgres://")):
    raise ImproperlyConfigured("Set DATABASE_URL to a PostgreSQL URL.")
try:
    DATABASES = {"default": dj_database_url.parse(database_url)}
except ValueError:
    raise ImproperlyConfigured("Check the format of DATABASE_URL.") from None

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
if RAZORPAY_KEY_ID and not RAZORPAY_KEY_ID.startswith("rzp_test_"):
    raise ImproperlyConfigured("Only Razorpay Test Mode keys (rzp_test_*) are allowed.")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()

raw_public_base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
if raw_public_base_url:
    parsed_public_url = urlsplit(raw_public_base_url)
    if (
        parsed_public_url.scheme not in {"http", "https"}
        or not parsed_public_url.netloc
        or parsed_public_url.path not in {"", "/"}
        or parsed_public_url.query
        or parsed_public_url.fragment
    ):
        raise ImproperlyConfigured(
            "PUBLIC_BASE_URL must be an HTTP(S) origin URL (e.g. https://your-app.onrender.com)."
        )
    if not DEBUG and parsed_public_url.scheme != "https":
        raise ImproperlyConfigured("PUBLIC_BASE_URL must use https:// when DJANGO_DEBUG=0.")
PUBLIC_BASE_URL = raw_public_base_url

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts",
    "chat",
    "payments",
    "expenses",
    "agent",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "chat.context_processors.shell_context",
            ]
        },
    }
]
AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "chat:chat_list"
LOGOUT_REDIRECT_URL = "home"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{validator}"}
    for validator in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
TIME_ZONE = "Asia/Kolkata"
USE_TZ = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
raw_media_root = os.environ.get("MEDIA_ROOT", "").strip()
MEDIA_ROOT = (
    Path(raw_media_root)
    if raw_media_root and Path(raw_media_root).is_absolute()
    else BASE_DIR / (raw_media_root or "media")
)

raw_proof_max_attempts = os.environ.get("PROOF_MAX_ATTEMPTS", "5").strip()
try:
    PROOF_MAX_ATTEMPTS = int(raw_proof_max_attempts or "5")
except ValueError:
    raise ImproperlyConfigured("PROOF_MAX_ATTEMPTS must be a positive integer.") from None
if PROOF_MAX_ATTEMPTS < 1:
    raise ImproperlyConfigured("PROOF_MAX_ATTEMPTS must be at least 1.")

raw_reminder_max_overdue_days = os.environ.get("REMINDER_MAX_OVERDUE_DAYS", "7").strip()
try:
    REMINDER_MAX_OVERDUE_DAYS = int(raw_reminder_max_overdue_days or "7")
except ValueError:
    raise ImproperlyConfigured("REMINDER_MAX_OVERDUE_DAYS must be a positive integer.") from None
if REMINDER_MAX_OVERDUE_DAYS < 1:
    raise ImproperlyConfigured("REMINDER_MAX_OVERDUE_DAYS must be at least 1.")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "").strip()
SARVAM_STT_MODEL = os.environ.get("SARVAM_STT_MODEL", "saaras:v3").strip() or "saaras:v3"

raw_agent_hourly_limit = os.environ.get("AGENT_HOURLY_LIMIT", "30").strip()
try:
    AGENT_HOURLY_LIMIT = int(raw_agent_hourly_limit or "30")
except ValueError:
    raise ImproperlyConfigured("AGENT_HOURLY_LIMIT must be a positive integer.") from None
if AGENT_HOURLY_LIMIT < 1:
    raise ImproperlyConfigured("AGENT_HOURLY_LIMIT must be at least 1.")

if not DEBUG:
    # Serve collected files after SecurityMiddleware has applied its HTTPS policy.
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
        },
    }
    # The hosting proxy must overwrite this header before passing requests to Django.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 3600
