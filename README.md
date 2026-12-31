# Recaho Front-Door Customer Support Agent

AI customer support front-door and internal ticket queue built with **Parlant 4.0.9 + Google Gemini (`gemini-3.1-flash-lite`)**, FastAPI custom endpoints, AWS AppSync/Cognito integration, Nulab Backlog webhooks, and an embeddable React widget (`RecahoSupportWidget.jsx`).

## Pages & Endpoints

| Route | Purpose |
| --- | --- |
| `/chat` (`index.html`) | Customer-facing chat UI with 6 Issue Type chips & image upload |
| `/dashboard` (`dashboard.html`) | All tickets queue, search/filter, status updates & attachment preview |
| `/admin` (`admin.html`) | Weekly shift scheduler (grid, editor, CSV upload), roles & auto-assignment |
| `/agent` (`agent.html`) | Individual support executive dashboard |
| `/health` | Health check & integration config status |
| `/webhooks/backlog` | Nulab Backlog webhook endpoint (`GET` check, `POST` event sync) |
| `/attachments` | Validated raster image upload (`PNG`/`JPEG`/`GIF`/`WEBP`, max 5 MB) |
| `/sessions/{id}/auth` | Per-session Cognito JWT forwarding for `RecahoSupportWidget.jsx` |

## Prerequisites
- **Python 3.12** recommended (Python 3.10–3.13; Python 3.14 on Windows lacks prebuilt `immutables` wheels without MSVC Build Tools)
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)

## Local Setup & Run

```powershell
# Using Python 3.12 venv (or conda: conda create -n recaho-support -c conda-forge python=3.12 -y)
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy .env.example .env
# Edit .env:
#   GEMINI_API_KEY=<your key>
#   RECAHO_ADMIN_KEY=<staff passkey>   (or set RECAHO_ALLOW_INSECURE_DEV=true for local dev only)

python main.py
```

Open `http://localhost:8800/chat`, `/dashboard`, `/admin`, `/agent`, or `/health`.

## Docker Run

```bash
docker build -t recaho-support .
docker run --rm -p 8800:8800 --env-file .env recaho-support
```

## Key Environment Variables
See [.env.example](.env.example) for the complete list, including:
- **Required:** `GEMINI_API_KEY`
- **Security:** `RECAHO_ADMIN_KEY`, `RECAHO_BACKLOG_WEBHOOK_SECRET`, `RECAHO_ALLOW_INSECURE_DEV`
- **Server:** `PORT` (default `8800`), `RECAHO_TIMEZONE` (default `Asia/Kolkata`)
- **AppSync & Cognito:** `RECAHO_APPSYNC_URL`, `RECAHO_DOMAIN`, `RECAHO_BACKLOG_TO`, `RECAHO_COGNITO_*`, `RECAHO_APPSYNC_TOKEN`
- **Backlog REST two-way sync (optional):** `RECAHO_BACKLOG_BASE_URL`, `RECAHO_BACKLOG_API_KEY`
- **CRM & Escalation (optional):** `RECAHO_ACCOUNT_LOOKUP_URL`, `RECAHO_ACCOUNT_LOOKUP_API_KEY`, `RECAHO_ESCALATION_WEBHOOK_URL`
- **Fallback manager:** `RECAHO_DEFAULT_MANAGER_NAME`, `RECAHO_DEFAULT_MANAGER_EMAIL`
