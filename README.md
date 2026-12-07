# Wayfare

A Django flight-search app. Users sign up, set a travel budget and interests,
search one-way/round-trip/multi-city flights (via SerpAPI's Google Flights
engine), and can ask an AI chat assistant (backed by a local Ollama model)
questions that pull in their own saved preferences and city data.

## Features

- **Accounts** — email-based sign-up/login/MFA via `django-allauth`.
- **Profile** — each user has a budget preference (Budget/Comfort/Luxury)
  and a set of interests, auto-created on signup.
- **Flight search** — one-way, round-trip, and multi-city search backed by
  [SerpAPI's Google Flights engine](https://serpapi.com/google-flights-api),
  with airport autocomplete and drill-down into specific flights/booking
  options.
- **City/airport lookup APIs** — simple JSON endpoints used by the search
  forms and the chat assistant.
- **Chat assistant** — a conversational endpoint backed by a local Ollama
  model that can call the app's own APIs (scoped to the signed-in user) to
  answer questions about cities, airports, and the user's own saved
  preferences.

## Tech stack

- Django 5.x
- PostgreSQL (via `psycopg`)
- Redis (general cache + a separate cache for chat state)
- `django-allauth` (incl. MFA) for auth
- SerpAPI (Google Flights) for flight data
- Ollama (local LLM) for the chat assistant

## Project layout

```
manage.py
config/            # Django project settings, URLs, WSGI/ASGI
wayfare/           # the app: models, views, forms, templates, tests
compose.yaml       # Postgres + Redis + Ollama + web, for local/dev use
Dockerfile         # image for the `web` service
.env-example       # template for the required environment variables
```

## Running it locally (Docker Compose)

1. Copy the env template and fill in real values:

   ```
   cp .env-example .env
   ```

   At minimum set `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, and `SERPAPI_KEY`
   (a free SerpAPI key works for light use). See [Environment variables](#environment-variables) below for what each one does.

2. Build and start everything (Postgres, Redis, Ollama, and the Django app):

   ```
   docker compose up --build
   ```

   The `web` service runs migrations automatically on startup. The `ollama`
   service pulls the `qwen2.5:7b` model on first start, which can take a
   while depending on your connection; the chat assistant won't work until
   that finishes. The `ollama` service also requests a GPU by default — if
   you don't have one, remove or adjust the `deploy.resources` block in
   `compose.yaml`.

3. Visit `http://localhost:8000`.

## Running it without Docker

You'll need your own PostgreSQL and Redis instances (and optionally Ollama
for the chat feature) and the environment variables below set in your shell.

```
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

## Environment variables

| Variable | Purpose |
|---|---|
| `DJANGO_SECRET_KEY` | Django's `SECRET_KEY`. |
| `DJANGO_DEBUG` | Set to `1` for debug mode, anything else for off. |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated list for `ALLOWED_HOSTS`. |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | Database credentials. |
| `DB_HOST` | Postgres host (defaults to `db`, the compose service name). |
| `SERPAPI_KEY` | API key for [SerpAPI](https://serpapi.com/) (flight search). |
| `CHAT_OLLAMA_URL` | URL of the Ollama chat endpoint (defaults to `http://ollama:11434/api/chat`). |
| `ADMIN` | Set to `1` to enable `/admin/`. |

## Tests

```
python manage.py test
```

## Notes

- The chat assistant's model-facing APIs (`user_preferences`, `user_intrests`)
  always resolve against the signed-in user making the request — the model
  cannot steer them toward another user's data.
- Flight-search form fields (airport codes, dates, time ranges, layover
  duration) are validated against SerpAPI's documented formats where one
  exists; where SerpAPI documents no upper bound, a generous sanity cap is
  applied and noted in a comment in `wayfare/forms.py`.
