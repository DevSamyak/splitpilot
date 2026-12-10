# SplitPilot

SplitPilot is a group-chat and shared-expense web application built with Django, PostgreSQL, HTMX, Tailwind CSS, and daisyUI. Group chats stay clean while automated payment requests, deadline countdowns, and settlement receipts arrive privately in one-to-one payer–debtor direct chats and a personal Pilot activity log.

## Key Features

- **Clean conversation architecture (`chat/`)**
  - Separate **Group** chats (`/groups/<id>/`), **1:1 Direct** chats (`/chats/<id>/`), and a private **Pilot** activity log (`/pilot/`) backed by `Conversation`, `ConversationMember`, and `Message` models with PostgreSQL constraints and triggers.
  - 3-second cursor-based HTMX polling (`?after=<id>`) that preserves unsent drafts, plus private invite links (`/join/<token>/`) and personal chat links (`/c/<token>/`).
  - Dual **light** and **dark** themes (`splitpilot-light` / `splitpilot-dark`) with pre-paint theme initialization, mobile-first layout (`375 px` and `1280 px`), and `prefers-reduced-motion` support.
- **Exact money & expense tracking (`expenses/`)**
  - All monetary values are stored as integer paise (`PositiveBigIntegerField`) with deterministic equal splits and validated custom splits (`expenses/splits.py`).
  - Server-enforced member-only access, `ActivityLog` audit records, preview-and-confirm expense creation, and a live HTMX dashboard (`/groups/<id>/expenses/`).
  - Private payer QR uploads (PNG/JPEG/WebP up to 5 MB, Pillow-verified, SHA-256 hashed, served strictly through authorized views) and member-level UPI ID support.
  - Rich direct-chat cards with live 1-second deadline countdowns (`Asia/Kolkata`), tap-to-enlarge QR lightbox, one-tap UPI ID copy, and one-time settlement confetti.
- **Demo & zero-fee real payment modes (`payments/`)**
  - **Demo groups:** Razorpay **Test Mode** (`rzp_test_*` enforced in configuration) with per-share Standard Payment Links, verified idempotent webhook handling (`/webhooks/razorpay/`), and server-side status-check fallback.
  - **Real groups:** Uses the payer's own UPI QR / UPI ID directly with zero payment-gateway fees.

## Tech Stack

- **Backend:** Python 3.12 · Django 6.0.11 · PostgreSQL (`psycopg[binary]`, `dj-database-url`)
- **Frontend:** Server-rendered Django templates · HTMX 2.0.11 · Tailwind CSS 4.3.5 + daisyUI 5.8.3 · small vanilla JS modules (`static/js/`)
- **Media & Payments:** Pillow 13.0.0 · Razorpay Python SDK 2.0.1 (Test Mode) · `requests`
- **Production & Testing:** Gunicorn · WhiteNoise · `pytest` + `pytest-django`

## Repository Structure

```text
splitpilot/
├── accounts/        # Custom user model, signup/login/logout, personal connect tokens
├── chat/            # Conversations (group/direct/pilot), polling chat, shell UI & rich cards
├── expenses/        # Expenses, shares, split math, group clock, QR uploads, dashboard
├── payments/        # Razorpay Test Mode provider, payment links, verified webhook handler
├── config/          # Django settings, root URL routing, WSGI entrypoint
├── templates/       # Base layout and landing page
├── assets/          # Tailwind CSS v4 + daisyUI source (assets/input.css)
├── static/js/       # Vanilla JS helpers (theme, shell, chat, countdown, confetti)
├── scripts/         # Tailwind/daisyUI binary download & CSS build script
├── build.sh         # Production build & migration script
├── requirements.txt # Pinned Python dependencies
└── .env.example     # Environment variable template
```

## Local Development Setup

### 1. Prerequisites

- Python **3.12** (see `.python-version`)
- **PostgreSQL** (SQLite is not used; the local role needs `CREATEDB` so `pytest` can create an isolated test database)
- `curl` (used by `scripts/build-css.sh` to fetch the pinned Tailwind CSS CLI and daisyUI plugin into `assets/.tools/`)

### 2. Install dependencies

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 3. Configure environment variables

Copy the template and fill in your local values:

```bash
cp -n .env.example .env
```

| Variable | Local Development | Production | Notes |
|---|---|---|---|
| `DJANGO_SECRET_KEY` | Random 50+ char string | Unique 50+ char secret | Required; app refuses to start if blank |
| `DJANGO_DEBUG` | `1` | `0` | Must be `0` or `1` |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Your domain (e.g. `app.onrender.com`) | Comma-separated hostnames, no `https://` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Leave empty | Leave empty (or extra `https://` origins) | Comma-separated origins with scheme |
| `DATABASE_URL` | `postgresql://user:pass@localhost:5432/splitpilot` | Managed Postgres URL | Must start with `postgresql://` or `postgres://` |
| `RAZORPAY_KEY_ID` | `rzp_test_...` (optional for non-demo flows) | `rzp_test_...` | Only `rzp_test_*` keys are permitted |
| `RAZORPAY_KEY_SECRET` | Test key secret | Test key secret | Pairs with `RAZORPAY_KEY_ID` |
| `RAZORPAY_WEBHOOK_SECRET` | Webhook secret | Webhook secret | Used to verify `/webhooks/razorpay/` |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | `https://your-domain` | Must use `https://` when `DJANGO_DEBUG=0` |
| `MEDIA_ROOT` | Leave blank (`media/`) or custom path | Persistent volume path | Stores private QR/attachment uploads |

### 4. Build assets, migrate, and run

```bash
./scripts/build-css.sh
python manage.py check
python manage.py migrate
python manage.py runserver
```

Open `http://127.0.0.1:8000/`.

## Running Tests

Tests run against PostgreSQL via `pytest` (using `DJANGO_SETTINGS_MODULE = config.settings` from `pytest.ini`) and mock external Razorpay calls:

```bash
pytest
```

Check for uncreated model migrations before committing:

```bash
python manage.py makemigrations --check --dry-run
```

## Production Deployment (e.g., Render)

The repository includes `build.sh` and WhiteNoise static-file serving (`CompressedManifestStaticFilesStorage` when `DJANGO_DEBUG=0`):

- **Build command:** `./build.sh` (installs requirements, builds minified CSS, runs `collectstatic`, applies migrations)
- **Start command:** `gunicorn config.wsgi:application --bind 0.0.0.0:$PORT`
- **Health check path:** `/`
- **Razorpay webhook URL:** `https://<your-hostname>/webhooks/razorpay/`

When `DJANGO_DEBUG=0`, Django enforces HTTPS cookies, `SECURE_SSL_REDIRECT`, `SECURE_HSTS_SECONDS = 3600`, and `X-Forwarded-Proto: https` proxy headers.

## Roadmap Status

| Phase | Scope | Status |
|---|---|---|
| 0 – 2.5 | Django + Postgres scaffold, auth, groups, polling chat, Razorpay Test Mode & webhook ingestion | Done |
| 3 – 5 | Expense domain, deterministic splits, QR uploads, Razorpay Test Mode payment links & settlement sync | Done |
| 5A – 5D | Direct chats (`group`/`direct`/`pilot`), dual-theme messaging shell, rich cards, live countdowns & confetti | Done |
| 6 | Payment screenshot proof upload, payer confirm/reject workflow, optional verification extraction | Next |
| 7 | Scheduled deadline reminders + demo simulated clock | Planned |
| 8 | LangGraph `@pilot` natural-language expense intake | Planned |
| 9 | Payer controls, polish, edge cases, final deployment verification | Planned |
