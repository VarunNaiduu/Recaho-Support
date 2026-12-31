# Recaho Front-Door Customer Support Agent — Handover Document

**Repository:** [VarunNaiduu/Recaho-Support](https://github.com/VarunNaiduu/Recaho-Support)  
**Public Test UI (GitHub Pages):** [https://varunnaiduu.github.io/Recaho-Support/](https://varunnaiduu.github.io/Recaho-Support/)

---

## 1. Total Work Done

### Backend (`main.py`)
* Built a **Parlant 4.0.9 + Google Gemini (`gemini-3.1-flash-lite`)** Front-Door Support Agent with `reasoning="minimal"` for faster responses.
* Configured Recaho's **6 exact `Issue Type` dropdown categories** with tailored troubleshooting playbooks before ticket creation:
  * `Application Issue`
  * `Data Issue`
  * `Printer Issue`
  * `Training Required`
  * `Setup Pending`
  * `Query`
* Implemented `create_open_ticket` collecting `company_name`, `email_id`, `mobile_number`, `issue_type`, `description`, optional `attachment_url`, and optional `attachment_id`, with the **24-hour resolution SLA**.
* Wired `create_open_ticket` to Recaho's **AWS AppSync GraphQL** `sendEmailWithData` mutation (`ap-south-1`), sending tickets (including `attachment_url` in body text and binary image `attachments`) to the Backlog `OPEN` email address while maintaining a local log in `open_backlog.json`.
* Added validated binary image attachment support: `POST /attachments` validates raster image MIME types (`PNG`, `JPEG`, `GIF`, `WEBP`), magic-byte signatures, sanitized filenames, 5 MB max size, per-IP rate limiting, and automatic disk pruning (`MAX_UPLOAD_FILES = 500`, 7-day retention).
* Added permanent auth support (no 1-hour expiry):
  * `POST /sessions/{session_id}/auth` accepts a live Cognito JWT from the logged-in user (forwarded by `RecahoSupportWidget.jsx` via `authToken` or `getAuthToken` props), guarded against cross-user overwrites.
  * Automatic Cognito service-account login & token refresh (`RECAHO_COGNITO_CLIENT_ID`, `RECAHO_COGNITO_USERNAME`, `RECAHO_COGNITO_PASSWORD`, `RECAHO_COGNITO_REGION`) protected by an `asyncio.Lock` and automatic `401` retry.
* Added ticket queue, team & scheduling APIs (protected by `RECAHO_ADMIN_KEY`):
  * `GET /tickets`, `PATCH /tickets/{ticket_id}` (with optional two-way Nulab Backlog REST status push via `RECAHO_BACKLOG_BASE_URL` + `RECAHO_BACKLOG_API_KEY`), `POST /tickets/auto-assign`.
  * `GET /schedule`, `POST /schedule`, `POST /schedule/active-week`, `POST /schedule/upload` (supports matrix & flat CSV formats, preserves `role` & `auto_assign`).
  * `GET /team` (workload score, completion rate, on-shift status).
* Added Nulab Backlog webhook endpoint (`GET`/`POST /webhooks/backlog`) with fail-closed secret verification (`RECAHO_BACKLOG_WEBHOOK_SECRET`), hyphen-safe subject parsing, and word-boundary ticket ID matching.
* Replaced mock `lookup_recaho_account` and stdout-only `escalate_to_human`:
  * `lookup_recaho_account` queries `RECAHO_ACCOUNT_LOOKUP_URL` (when configured) and summarizes real local tickets for that email from `open_backlog.json`.
  * `escalate_to_human` persists an escalation ticket in `open_backlog.json` assigned to the Support Manager and optionally POSTs to `RECAHO_ESCALATION_WEBHOOK_URL`.
* Added `GET /health` endpoint, configurable `PORT` (default `8800`), `RECAHO_TIMEZONE` (default `Asia/Kolkata`), `Dockerfile`, and `.dockerignore` for container hosting.
* Added mtime-checked `_maybe_reload_env()` so local `.env` updates apply without thrashing `os.environ` on every request.

### Frontend & Embeddable Widget
* **`index.html` (`/chat` — Customer Support Test UI):**
  * Auto-starts a session on load with **6 clickable Issue Type chips**.
  * Supports **`+ Image`** attachment with client-side 5 MB & MIME validation, inline thumbnail preview, and upload to `POST /attachments`.
  * Polls `/sessions/{id}/events` every `350ms` with accurate `Typing...` indicator tracking (`seenAgentMsgIds` + `awaitingReply`) and error handling.
* **`dashboard.html` (`/dashboard` — All Tickets Dashboard):**
  * Displays KPIs, search, status/issue filters, server health badge, modal detail view with safe DOM-created attachment preview, and status updates.
* **`admin.html` (`/admin` — Manager Admin & Weekly Schedule):**
  * Weekly grid & shift editor (including `Role` and `Auto-Assign` controls), multi-week support, CSV upload/sample download, team workload cards, manual reassignment, and auto-assign button with full error handling.
* **`agent.html` (`/agent` — Support Person Dashboard):**
  * Personal assigned queue, KPIs, weekly shift chips, safe attachment preview, and status updates.
* **`RecahoSupportWidget.jsx` (Drop-in React Component for `mysnaptrade`):**
  * Floating **Recaho Support** button + chat drawer accepting `serverUrl`, `companyName`, `emailId`, `mobileNumber`, `authToken`, and `getAuthToken`.
  * Deduplicates session creation, strips internal tags (`[Account Context:...]`, `[Attachment:...]`), prevents unnecessary re-renders/scroll jumps, validates image type/size client-side, clears file input on remove, and tracks new agent replies accurately.

### Security & Verification
* `.gitignore` excludes `.env`, `.venv/`, `parlant-data/`, `open_backlog.json`, `schedule.json`, and `uploads/` from Git.
* Verified `main.py` compiles cleanly on Python 3.12 (`pip check` clean), all security/backend/mock-replacement unit checks pass, and all HTML `<script>` blocks pass `node --check`.

---

## 2. Known Demo-Phase Limitations (Not Bugs)
* **1-hour Cognito token:** Static `RECAHO_APPSYNC_TOKEN` expires hourly until wired to `mysnaptrade`'s live auth or a Cognito service account.
* **Speed:** Parlant + Gemini free tier averages ~3s (with occasional ~13s spikes on Gemini `503` retries) unless switched to **Option A** (lean 1-call FastAPI + Gemini).
* **Flat-file persistence:** `open_backlog.json`, `schedule.json`, and `uploads/` are suitable for demo/low-volume use; move to PostgreSQL + S3 before using this as Recaho's primary backlog system.

---

## 3. What To Do Next (Production & Demo Integration Roadmap)

1. **Permanent Auth (Remove 1-hour token expiry):**
   * Pass the logged-in user's live Cognito JWT from `mysnaptrade` to the backend, **or** configure a Cognito service-account login / AWS SES sender so the backend never expires.
2. **Host Backend 24/7:**
   * Deploy `main.py` (`requirements.txt` + HTML files + environment variables) to **AWS** (App Runner, ECS, or EC2 in `ap-south-1`) or **Render / Railway** on a permanent HTTPS URL.
3. **Embed in `mysnaptrade`:**
   * Drop `RecahoSupportWidget.jsx` into the `mysnaptrade` React app with `serverUrl` pointing to your hosted backend.
4. **Performance & Security Hygiene:**
   * *(Optional)* Switch `main.py` to **Option A** (single-call FastAPI + Gemini) for ~1-second responses.
   * Rotate the `GEMINI_API_KEY` in Google AI Studio before going live.
5. **Primary Backlog Readiness (Beyond Demo):**
   * Migrate `open_backlog.json`/`schedule.json` to PostgreSQL and `uploads/` to S3; add multi-user RBAC & audit logs; add manual ticket CRUD, comments/internal notes, priority & real SLA timers; wire live CRM lookup (`RECAHO_ACCOUNT_LOOKUP_URL`) and escalation notifications (`RECAHO_ESCALATION_WEBHOOK_URL`); add automated tests & monitoring.

---

## 4. Local Fixes & Changes Applied (Audit Remediation Log)

The following fixes were applied locally on top of `main` (`d2775d3`):

### #1. Deployment / Build-Breaking Issues
* **`Dockerfile`:** Updated `COPY main.py .` to `COPY main.py index.html admin.html agent.html dashboard.html ./` so all web routes work inside Docker.
* **`requirements.txt`:** Added direct imports (`fastapi`, `httpx`, `pydantic`) and pinned all versions to the verified Python 3.12 build (`parlant[gemini]==4.0.9`, `python-dotenv==1.2.5`, `fastapi==0.170.2`, `httpx==0.29.0`, `pydantic==2.14.4`).

### #2. Security Issues
* **Stored XSS fix (`dashboard.html`, `agent.html`):** Replaced raw `innerHTML` image rendering with `document.createElement("img")`, MIME allowlisting (`png`/`jpeg`/`gif`/`webp`), and base64 character sanitization.
* **Upload hardening (`main.py`):** Added raster image MIME allowlist, magic-byte signature verification, filename sanitization, per-IP rate limiting (`20` / `60s`), and automatic upload pruning (`MAX_UPLOAD_FILES = 500`, 7 days).
* **Fail-closed auth & constant-time checks (`main.py`):** `_require_admin_key` and `POST /webhooks/backlog` return `503` when secrets are unset unless `RECAHO_ALLOW_INSECURE_DEV=true`; switched secret comparisons to `hmac.compare_digest` and prioritized `x-backlog-secret` header over query param.
* **Session auth hardening (`main.py`):** Validated `session_id` with `_SAFE_ID_RE`, capped token length (`8192`) and map size (`5000`), and blocked cross-user token overwrites unless matching admin key or JWT `sub`.
* **Removed hardcoded personal fallbacks & PII logs (`main.py`):** Replaced hardcoded manager name/email and `sumantdemo.inmyarea.in` domain fallback with env vars (`RECAHO_DEFAULT_MANAGER_NAME`, `RECAHO_DEFAULT_MANAGER_EMAIL`, required `RECAHO_DOMAIN`); removed raw ticket dicts and customer emails/summaries from stdout logs (added `_mask_email`).

### #3. Backend Functional & Logic Bugs (`main.py`)
* **Timezone-aware IST timestamps (`_now()`):** Uses `ZoneInfo(RECAHO_TIMEZONE)` defaulting to `Asia/Kolkata` (`+05:30` fallback) across shifts, assignments, and webhooks.
* **Atomic writes & concurrency locks:** Added `_BACKLOG_LOCK`, `_SCHEDULE_LOCK`, and `_atomic_write_json()` (`tempfile` + `fsync` + `os.replace`) for `open_backlog.json` and `schedule.json`.
* **Monotonic ticket IDs (`_next_ticket_id`):** Computes `REC-{max + 1}` instead of `len(tickets) + 1001`.
* **`attachment_url` forwarded to AppSync:** Appends `Attachment URL: ...` to the Backlog email text body.
* **Two-way Backlog status push:** Added optional `_push_status_to_backlog()` on `PATCH /tickets/{ticket_id}` when `RECAHO_BACKLOG_BASE_URL` and `RECAHO_BACKLOG_API_KEY` are configured.
* **CSV & time normalization:** Added `_normalize_time()` (`09:00` zero-padding & `00:00–23:59` validation) for flat/matrix CSV uploads and `POST /schedule`; CSV uploads now parse optional `role`/`auto_assign` and preserve existing agent flags.
* **Webhook parsing & safety:** Handled invalid/non-dict JSON (`400`), changed ID matching to word-boundary regex (`\bREC-1001\b`), and added `_parse_backlog_summary()` for hyphenated company names.
* **Cognito/AppSync reliability:** Added `_COGNITO_LOCK`, stopped `401` on session tokens from silently falling back to static `RECAHO_APPSYNC_TOKEN`, guarded `resp.json()` against non-JSON bodies, switched to mtime-checked `_maybe_reload_env()`, added `domain` check to `/health`, and printed the configured `{port}` at startup.

### #4. Frontend & Widget Bugs
* **Accurate `Typing...` indicator (`index.html`, `RecahoSupportWidget.jsx`):** Tracks seen agent message IDs and `awaitingReply` so historical agent messages don't clear the indicator prematurely.
* **Smooth scrolling & render deduplication (`RecahoSupportWidget.jsx`):** Added `lastSignatureRef` and near-bottom auto-scroll guard.
* **Session race condition fix (`RecahoSupportWidget.jsx`):** Added `sessionIdRef` + `sessionPromiseRef` and `res.ok` checking.
* **Attachment UX (`index.html`, `RecahoSupportWidget.jsx`):** Added client-side 5 MB & MIME checks, stripped `[Attachment: ... | id=...]` tags from displayed bubbles, and cleared `fileRef.current.value` on remove.
* **Admin UI & dashboard polish (`admin.html`, `dashboard.html`):** Added `Role` and `Auto-Assign` controls to `admin.html`, full `res.ok`/error handling, `?server=` preservation on static-host agent links, and fixed `dashboard.html` error row `colspan` (`8` → `9`).

### #5. Mocked Features & Config / Docs Drift
* **Replaced `MOCK_ACCOUNTS` (`main.py`):** `lookup_recaho_account` now queries `RECAHO_ACCOUNT_LOOKUP_URL` when configured and summarizes matching tickets from `open_backlog.json`.
* **Wired `escalate_to_human` (`main.py`):** Persists escalation tickets into `open_backlog.json` (assigned to Support Manager) and optionally POSTs to `RECAHO_ESCALATION_WEBHOOK_URL`.
* **Updated config & docs:** Completed `.env.example` with all environment variables, rewrote `README.md` with accurate setup/routes/Docker docs, fixed repo URL in `HANDOVER.md`, and logged all local fixes above.

---

## 5. Local Environment Setup & Verification

### Local Environment Prepared
* **Conda environment:** `recaho-support` (`C:\Users\prakh\.conda\envs\recaho-support`, Python `3.12.16` via `conda-forge`).
  * *Why Python 3.12:* Python 3.14 on Windows failed to build `immutables` (pulled in by `contextvars`) because no prebuilt wheel exists and MSVC C++ Build Tools are not installed.
* **Dependencies installed:** `parlant-4.0.9`, `python-dotenv-1.2.5`, `fastapi-0.170.2`, `httpx-0.29.0`, `pydantic-2.14.4` (verified with `pip check` → `No broken requirements found.`).
* **Local `.env` created** (gitignored) from `.env.example`: cleared AppSync/Cognito/admin-key placeholders, set `RECAHO_ALLOW_INSECURE_DEV=true` for local testing, and added `GEMINI_API_KEY` locally *(remember to rotate before going live)*.
* **Server verified live on `QA`:** Started `main.py` on Python 3.12 (`Parlant 4.0.9`); all endpoints (`/health`, `/chat`, `/dashboard`, `/admin`, `/agent`) returned `200 OK`.

### UX/UI Redesign Applied (`QA` Branch)
* **Unified Recaho Support Console Theme:** Deep ink-to-indigo sticky header with SVG brand mark, consistent segmented pill navigation (`All Tickets`, `Admin & Schedule`, `Agent View`, `Support Chat ↗`), soft cool canvas, indigo brand accent (`#4f46e5`), tabular KPI numbers, and crisp hover/modal transitions.
* **`index.html` (`/chat`):** Radial soft-gradient backdrop, live pulsing connection dot, 2×3 icon cards for the 6 issue types, gradient user bubbles, animated 3-dot typing indicator, sleek attachment preview tray, and full mobile layout (`100dvh`).
* **`dashboard.html` (`/dashboard`):** Color-accented KPI cards, inline search icon toolbar, monospace ticket ID pills, dot-accented status badges, agent initials avatars, issue tags, and blurred-backdrop detail modal.
* **`admin.html` (`/admin`):** Segmented **Week Grid / Edit Shifts** toggle, highlighted **Today** column with shift pills, gradient **On Shift Now** bar, team cards with avatars, mini stat tiles, animated completion bars, and polished queue selectors.
* **`agent.html` (`/agent`):** Dynamic agent initials avatar in selector bar, pulsing `On Shift Now` pill, accented KPI cards, indigo-tinted weekly shift chips, upgraded queue table, and matching detail modal.

### Checks Executed & Passed
* `python -m py_compile main.py` — passed with no syntax errors.
* `pip check` — `No broken requirements found.`
* Security unit checks — verified PNG/JPEG accepted, `svg+xml`/`text/html`/spoofed PNG rejected, filename traversal stripped, email masking works, and hardcoded manager fallback removed.
* Backend unit checks — verified IST timezone-aware `_now()`, non-colliding `_next_ticket_id()`, `_normalize_time()` padding/bounds, flat CSV time padding & `role`/`auto_assign` preservation, hyphenated Backlog summary parsing, word-boundary ID matching, and atomic JSON writes.
* Frontend syntax checks — `node --check` passed on all `<script>` blocks in `index.html`, `admin.html`, `dashboard.html`, and `agent.html`.
* UI safety checks — verified `colspan="9"`, XSS-safe `createElement("img")`, `seenAgentMsgIds`, and `agentHref` are preserved.
* Issue #5 checks — verified `MOCK_ACCOUNTS` removed, invalid emails rejected, `escalate_to_human` persists escalation ticket `REC-1001` with masked log, and `lookup_recaho_account` reports live local ticket counts.
* Live HTTP checks — `/health`, `/chat`, `/dashboard`, `/admin`, and `/agent` all returned `200 OK` on `http://localhost:8800`.

### Local URLs (`QA` Branch Running)
* **Customer Chat UI:** `http://localhost:8800/chat`
* **All Tickets Dashboard:** `http://localhost:8800/dashboard`
* **Admin & Weekly Schedule:** `http://localhost:8800/admin`
* **Agent Personal View:** `http://localhost:8800/agent`
* **Health Check:** `http://localhost:8800/health`

### Run & Test Locally
```powershell
cd "C:\Users\prakh\OneDrive\Desktop\recaho support\Recaho-Support-QA"
C:\Users\prakh\.conda\envs\recaho-support\python.exe main.py
```

To test Docker (with Docker Desktop running):
```powershell
docker build -t recaho-support .
docker run --rm -p 8800:8800 --env-file .env recaho-support
```

### Branch Isolation
* **Isolated `QA` clone:** `C:\Users\prakh\OneDrive\Desktop\recaho support\Recaho-Support-QA` (`--single-branch QA`, tracks `origin/QA` only).
* **Main repo folder:** `C:\Users\prakh\OneDrive\Desktop\recaho support\Recaho-Support` (stays clean on `main` @ `d2775d3`; `origin/main` and its GitHub Pages site are untouched).
