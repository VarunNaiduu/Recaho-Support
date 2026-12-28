# Recaho Front-Door Customer Support Agent — Handover Document

**Repository:** [Varun-tech-hub/Recaho-Support](https://github.com/Varun-tech-hub/Recaho-Support)  
**Public Test UI (GitHub Pages):** [https://varun-tech-hub.github.io/Recaho-Support/](https://varun-tech-hub.github.io/Recaho-Support/)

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
* Implemented `create_open_ticket` collecting `company_name`, `email_id`, `mobile_number`, `issue_type`, `description`, and optional `attachment_url`, with the **24-hour resolution SLA**.
* Wired `create_open_ticket` to Recaho's **AWS AppSync GraphQL** `sendEmailWithData` mutation (`ap-south-1`), sending tickets to the Backlog `OPEN` email address (`issue-CUSTOMERSUPPORT-...`) while keeping a local log in `open_backlog.json`.
* Added binary image attachment support: `POST /attachments` endpoint via Parlant's `configure_api` (validating base64 data URLs up to 5 MB and storing them in `uploads/`), and wired `create_open_ticket` / `_submit_to_recaho_appsync` to pass `attachments: [{ content, filename, type, disposition: "attachment" }]` (`EmailAttachmentInput!`) into `sendEmailWithData`.
* Added permanent auth support (no 1-hour expiry):
  * `POST /sessions/{session_id}/auth` accepts a live Cognito JWT from the logged-in user (forwarded by `RecahoSupportWidget.jsx` via `authToken` or `getAuthToken` props).
  * Automatic Cognito service-account login & token refresh (`RECAHO_COGNITO_CLIENT_ID`, `RECAHO_COGNITO_USERNAME`, `RECAHO_COGNITO_PASSWORD`, `RECAHO_COGNITO_REGION`) with automatic `401` retry.
* Added `GET /health` endpoint, configurable `PORT` (default `8800`), `Dockerfile`, and `.dockerignore` for 24/7 container hosting.
* Added `load_dotenv(ENV_FILE, override=True)` so `.env` token updates apply without restarting the server regardless of working directory.

### Frontend & Embeddable Widget
* **`index.html` (GitHub Pages Test UI):**
  * Auto-starts a session on load and displays **6 clickable Issue Type chips**.
  * Supports **`+ Image`** attachment with inline thumbnail preview and uploads the binary image to `POST /attachments` before sending the message.
  * Polls `/sessions/{id}/events` every `350ms` with live streaming updates, `Typing...` indicator, and error handling.
* **`RecahoSupportWidget.jsx` (Drop-in React Component for `mysnaptrade`):**
  * Floating **Recaho Support** button + chat drawer.
  * Accepts `serverUrl`, `companyName`, `emailId`, `mobileNumber`, `authToken`, and `getAuthToken` props so logged-in `mysnaptrade` customers don't have to re-type their account info and their live Cognito JWT is forwarded automatically.
  * Uploads attached screenshots to `POST /attachments` and forwards the returned `attachment_id` to the agent.

### Security & Verification
* `.gitignore` excludes `.env`, `.venv/`, `parlant-data/`, `open_backlog.json`, and `uploads/` from Git.
* Verified `main.py` compiles cleanly, `POST /attachments` validates and stores images, `create_open_ticket` validates dropdown categories, and `sendEmailWithData` returns `200 OK` with binary PNG `attachments` against the demo AppSync endpoint.

---

## 2. Known Demo-Phase Limitations (Not Bugs)
* **1-hour Cognito token:** `RECAHO_APPSYNC_TOKEN` expires hourly until wired to `mysnaptrade`'s live auth or a service account.
* **Speed:** Parlant + Gemini free tier averages ~3s (with occasional ~13s spikes on Gemini `503` retries) unless switched to **Option A** (lean 1-call FastAPI + Gemini).

---

## 3. What To Do Next (Production & Demo Integration Roadmap)

1. **Permanent Auth (Remove 1-hour token expiry):**
   * Pass the logged-in user's live Cognito JWT from `mysnaptrade` to the backend, **or** configure a Cognito service-account login / AWS SES sender so the backend never expires.
2. **Host Backend 24/7:**
   * Deploy `main.py` (`requirements.txt` + environment variables) to **AWS** (App Runner, ECS, or EC2 in `ap-south-1`) or **Render / Railway** on a permanent HTTPS URL (replacing the temporary Cloudflare tunnel).
3. **Embed in `mysnaptrade`:**
   * Drop `RecahoSupportWidget.jsx` into the `mysnaptrade` React app with `serverUrl` pointing to your hosted backend.
4. **Performance & Security Hygiene:**
   * *(Optional)* Switch `main.py` to **Option A** (single-call FastAPI + Gemini) for ~1-second responses.
   * Rotate the `GEMINI_API_KEY` in Google AI Studio before going live.
