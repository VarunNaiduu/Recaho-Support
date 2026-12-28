import asyncio
import base64
import binascii
import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
import time
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
import httpx
import parlant.sdk as p
from pydantic import BaseModel

ENV_FILE = Path(__file__).parent / ".env"
load_dotenv(ENV_FILE)

BACKLOG_FILE = Path(__file__).parent / "open_backlog.json"
SCHEDULE_FILE = Path(__file__).parent / "schedule.json"
UPLOADS_DIR = Path(__file__).parent / "uploads"
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SESSION_TOKENS: dict[str, str] = {}
_COGNITO_CACHE: dict[str, object] = {
    "id_token": "",
    "refresh_token": "",
    "expires_at": 0.0,
}

ISSUE_CATEGORIES = [
    "Application Issue",
    "Data Issue",
    "Printer Issue",
    "Training Required",
    "Setup Pending",
    "Query",
]

TROUBLESHOOTING_GUIDE = """
Before creating a ticket, offer quick troubleshooting based on the matching Issue Type:
- Printer Issue: Check power, paper roll, USB/Bluetooth/Wi-Fi, POS printer selection, and restart the app/printer.
- Application Issue: Ask which screen/action is failing; suggest refresh, clearing cache, re-login, and checking internet.
- Data Issue: Ask which item, bill, date, or report is affected and suggest refreshing/syncing; never guess data.
- Training Required: Clarify the feature/workflow (billing, menu, reports, QR ordering), give brief guidance, or offer a walkthrough ticket.
- Setup Pending: Ask which onboarding step is pending (store, menu, QR, tax/payment) and file a ticket so the team completes it within 24 hrs.
- Query: Answer general Recaho questions directly, or file a ticket if account-specific follow-up is needed.
""".strip()

# Mock data — replace with your real Recaho DB / CRM / ticketing API calls
MOCK_ACCOUNTS = {
    "alex@example.com": {"plan": "Pro", "status": "active", "open_tickets": 0},
    "sam@example.com": {"plan": "Starter", "status": "past_due", "open_tickets": 1},
}


@p.tool
async def lookup_recaho_account(customer_email: str) -> p.ToolResult:
    """Look up a Recaho customer's plan, billing status, and open tickets."""
    account = MOCK_ACCOUNTS.get(customer_email.lower().strip())
    if account is None:
        return p.ToolResult(
            data=f"No Recaho account found for {customer_email}. Ask the customer to double-check their email."
        )
    return p.ToolResult(
        data=(
            f"Account {customer_email}: plan={account['plan']}, "
            f"status={account['status']}, open_tickets={account['open_tickets']}."
        )
    )


SEND_EMAIL_MUTATION = """
mutation sendEmailWithData($domain: String!, $from: String!, $to: String!, $subject: String, $content: String, $html: String, $text: String, $attachments: [EmailAttachmentInput!]) {
  sendEmailWithData(
    input: {domain: $domain, from: $from, to: $to, subject: $subject, content: $content, html: $html, text: $text, attachments: $attachments}
  )
}
"""


class AttachmentUploadRequest(BaseModel):
    filename: str
    content_type: str = "image/png"
    data_url: str


class SessionAuthRequest(BaseModel):
    token: str


class TicketStatusUpdateRequest(BaseModel):
    status: str | None = None
    assigned_to: str | None = None


class ScheduleShift(BaseModel):
    day: str
    start_time: str = "09:00"
    end_time: str = "18:00"
    assignee_name: str
    assignee_email: str = ""
    issue_types: list[str] = []
    role: str = "Support Executive"
    auto_assign: bool = True


class ScheduleUpdateRequest(BaseModel):
    shifts: list[ScheduleShift]
    week: str = "WEEK 1"
    set_active: bool = True


class ScheduleCsvUploadRequest(BaseModel):
    csv_text: str
    week: str = "WEEK 1"
    set_active: bool = True


class ActiveWeekRequest(BaseModel):
    week: str


_ALLOWED_TICKET_STATUSES = {"OPEN", "IN_PROGRESS", "RESOLVED"}
_DAYS_OF_WEEK = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


def _parse_data_url(data_url: str, fallback_type: str) -> tuple[str, str]:
    """Extract MIME type and raw base64 payload from a data URL or base64 string."""
    mime_type = fallback_type or "application/octet-stream"
    raw_b64 = data_url.strip()
    if raw_b64.startswith("data:"):
        header, sep, body = raw_b64.partition(",")
        if not sep:
            raise ValueError("Invalid data URL")
        meta = header[5:]
        if ";" in meta:
            mime_part = meta.split(";", 1)[0].strip()
            if mime_part:
                mime_type = mime_part
        raw_b64 = body.strip()

    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 attachment data") from exc

    if not decoded:
        raise ValueError("Attachment is empty")
    if len(decoded) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"Attachment exceeds {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit")

    return mime_type, base64.b64encode(decoded).decode("ascii")


def _load_attachment(attachment_id: str) -> dict[str, str] | None:
    """Load a previously uploaded attachment record by ID."""
    clean_id = attachment_id.strip()
    if not clean_id or not _SAFE_ID_RE.match(clean_id):
        return None
    path = UPLOADS_DIR / f"{clean_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _require_admin_key(request: Request) -> None:
    load_dotenv(ENV_FILE, override=True)
    expected = os.getenv("RECAHO_ADMIN_KEY", "").strip()
    if not expected:
        return
    provided = request.headers.get("x-admin-key", "").strip()
    if provided != expected:
        raise HTTPException(status_code=401, detail="Staff passkey required")


async def configure_api(app: FastAPI) -> None:
    """Register custom endpoints on Parlant's FastAPI server."""

    @app.get("/health")
    async def health_check() -> dict[str, object]:
        load_dotenv(ENV_FILE, override=True)
        return {
            "status": "ok",
            "appsync_configured": bool(
                os.getenv("RECAHO_APPSYNC_URL", "").strip()
                and os.getenv("RECAHO_BACKLOG_TO", "").strip()
            ),
            "cognito_service_account": bool(
                os.getenv("RECAHO_COGNITO_CLIENT_ID", "").strip()
                and os.getenv("RECAHO_COGNITO_USERNAME", "").strip()
                and os.getenv("RECAHO_COGNITO_PASSWORD", "").strip()
            ),
        }

    @app.post("/sessions/{session_id}/auth")
    async def set_session_auth(session_id: str, body: SessionAuthRequest) -> dict[str, str]:
        clean_token = body.token.strip()
        if not clean_token:
            raise HTTPException(status_code=400, detail="Auth token cannot be empty")
        _SESSION_TOKENS[session_id] = clean_token
        return {"status": "ok", "session_id": session_id}

    @app.post("/attachments")
    async def upload_attachment(body: AttachmentUploadRequest) -> dict[str, str]:
        safe_name = Path(body.filename).name.strip() or "attachment.png"
        try:
            mime_type, clean_b64 = _parse_data_url(body.data_url, body.content_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        attachment_id = f"att_{uuid.uuid4().hex[:12]}"
        record = {
            "attachment_id": attachment_id,
            "filename": safe_name,
            "type": mime_type,
            "content": clean_b64,
        }
        (UPLOADS_DIR / f"{attachment_id}.json").write_text(
            json.dumps(record), encoding="utf-8"
        )
        return {
            "attachment_id": attachment_id,
            "filename": safe_name,
            "type": mime_type,
        }

    @app.get("/attachments/{attachment_id}")
    async def get_attachment(attachment_id: str, request: Request) -> dict[str, str]:
        _require_admin_key(request)
        record = _load_attachment(attachment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Attachment not found")
        return record

    @app.get("/tickets")
    async def list_tickets(request: Request) -> list[dict[str, object]]:
        _require_admin_key(request)
        if not BACKLOG_FILE.exists():
            return []
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))
        return list(reversed(tickets))

    @app.patch("/tickets/{ticket_id}")
    async def update_ticket(
        ticket_id: str, body: TicketStatusUpdateRequest, request: Request
    ) -> dict[str, object]:
        _require_admin_key(request)
        if not BACKLOG_FILE.exists():
            raise HTTPException(status_code=404, detail="Ticket not found")
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))
        for ticket in tickets:
            if ticket.get("id") == ticket_id:
                if body.status is not None:
                    new_status = body.status.strip().upper()
                    if new_status not in _ALLOWED_TICKET_STATUSES:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Invalid status. Must be one of: {', '.join(sorted(_ALLOWED_TICKET_STATUSES))}",
                        )
                    ticket["status"] = new_status
                if body.assigned_to is not None:
                    assignee = body.assigned_to.strip()
                    ticket["assigned_to"] = assignee
                    ticket["assigned_email"] = _find_agent_email(assignee) if assignee else ""
                    ticket["assigned_at"] = datetime.now().isoformat(timespec="seconds") if assignee else ""
                    ticket["assignment_mode"] = "manual" if assignee else ""
                BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
                return ticket
        raise HTTPException(status_code=404, detail="Ticket not found")

    @app.post("/tickets/auto-assign")
    async def auto_assign_unassigned(request: Request) -> dict[str, object]:
        _require_admin_key(request)
        if not BACKLOG_FILE.exists():
            return {"assigned_count": 0, "tickets": []}
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))
        now = datetime.now()
        assigned_count = 0
        for ticket in tickets:
            if ticket.get("status") in {"OPEN", "IN_PROGRESS"} and (
                not ticket.get("assigned_to") or ticket.get("assignment_mode") == "manager_intake"
            ):
                issue_type = str(ticket.get("issue_type") or ticket.get("issue") or "")
                name, email, reason = _pick_assignee(issue_type, tickets, now=now)
                if name:
                    manager_name, _ = _find_support_manager()
                    ticket["created_under"] = ticket.get("created_under") or manager_name
                    ticket["assigned_to"] = name
                    ticket["assigned_email"] = email
                    ticket["assigned_at"] = now.isoformat(timespec="seconds")
                    ticket["assignment_mode"] = "auto_schedule"
                    ticket["assignment_reason"] = f"Generated under {ticket['created_under']} -> {reason}"
                    assigned_count += 1
        if assigned_count:
            BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
        return {"assigned_count": assigned_count}

    @app.get("/schedule")
    async def get_schedule(request: Request, week: str = "") -> dict[str, object]:
        _require_admin_key(request)
        store = _load_schedule_store()
        active_week = str(store.get("active_week") or "WEEK 1")
        selected_week = week.strip().upper() or active_week
        weeks: dict[str, list[dict[str, object]]] = store.get("weeks") or {}
        if selected_week not in weeks:
            weeks[selected_week] = []
        shifts = weeks[selected_week]
        now = datetime.now()
        active = [s for s in shifts if _is_shift_active(s, now)]
        return {
            "week": selected_week,
            "active_week": active_week,
            "available_weeks": _sorted_weeks(weeks),
            "shifts": shifts,
            "current_day": now.strftime("%A"),
            "current_time": now.strftime("%H:%M"),
            "on_shift_now": sorted({str(s["assignee_name"]) for s in active}),
        }

    @app.post("/schedule/active-week")
    async def set_active_week(body: ActiveWeekRequest, request: Request) -> dict[str, object]:
        _require_admin_key(request)
        store = _load_schedule_store()
        target = body.week.strip().upper() or "WEEK 1"
        weeks: dict[str, list[dict[str, object]]] = store.get("weeks") or {}
        if target not in weeks:
            weeks[target] = []
        store["active_week"] = target
        store["weeks"] = weeks
        _save_schedule_store(store)
        return {"status": "ok", "active_week": target}

    @app.post("/schedule")
    async def save_schedule(body: ScheduleUpdateRequest, request: Request) -> dict[str, object]:
        _require_admin_key(request)
        cleaned: list[dict[str, object]] = []
        for s in body.shifts:
            name = s.assignee_name.strip()
            if not name:
                continue
            cleaned.append(
                {
                    "day": _normalize_day(s.day),
                    "start_time": s.start_time.strip() or "09:00",
                    "end_time": s.end_time.strip() or "18:00",
                    "assignee_name": name,
                    "assignee_email": s.assignee_email.strip(),
                    "issue_types": [x.strip() for x in s.issue_types if x.strip()],
                    "role": s.role.strip() or "Support Executive",
                    "auto_assign": s.auto_assign,
                }
            )
        target_week = body.week.strip().upper() or "WEEK 1"
        _save_schedule(cleaned, week=target_week, set_active=body.set_active)
        return {"status": "ok", "week": target_week, "count": len(cleaned), "shifts": cleaned}

    @app.post("/schedule/upload")
    async def upload_schedule_csv(body: ScheduleCsvUploadRequest, request: Request) -> dict[str, object]:
        _require_admin_key(request)
        try:
            shifts = _parse_schedule_csv(body.csv_text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target_week = body.week.strip().upper() or "WEEK 1"
        _save_schedule(shifts, week=target_week, set_active=body.set_active)
        return {"status": "ok", "week": target_week, "count": len(shifts), "shifts": shifts}

    @app.get("/webhooks/backlog")
    async def backlog_webhook_check() -> dict[str, str]:
        return {"status": "ok", "webhook": "/webhooks/backlog"}

    @app.post("/webhooks/backlog")
    async def backlog_webhook(request: Request) -> dict[str, object]:
        """Receive Nulab Backlog webhook events and sync issue status/creation into open_backlog.json."""
        load_dotenv(ENV_FILE, override=True)
        secret = os.getenv("RECAHO_BACKLOG_WEBHOOK_SECRET", "").strip()
        if secret:
            provided = (
                request.query_params.get("secret", "").strip()
                or request.headers.get("x-backlog-secret", "").strip()
            )
            if provided != secret:
                raise HTTPException(status_code=401, detail="Invalid Backlog webhook secret")

        payload = await request.json()
        event_type = payload.get("type")
        content = payload.get("content") or {}
        if not isinstance(content, dict) or not content:
            return {"status": "ignored", "reason": "empty_content"}

        backlog_id = content.get("id")
        summary = str(content.get("summary") or "").strip()
        description = str(content.get("description") or "").strip()
        status_name = str((content.get("status") or {}).get("name") or "").strip().lower()
        status_map = {
            "open": "OPEN",
            "in progress": "IN_PROGRESS",
            "resolved": "RESOLVED",
            "closed": "RESOLVED",
        }
        mapped_status = status_map.get(status_name)

        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8")) if BACKLOG_FILE.exists() else []
        matched = None
        for t in tickets:
            if backlog_id and t.get("backlog_issue_id") == backlog_id:
                matched = t
                break
            expected_subject = (
                f"{t.get('company_name', '')}-{t.get('mobile_number', '')}-"
                f"{t.get('issue_type', '')}- AM (AI Support)"
            )
            if summary and (summary == expected_subject or str(t.get("id", "")) in summary):
                matched = t
                break

        if matched is not None:
            if backlog_id:
                matched["backlog_issue_id"] = backlog_id
            if mapped_status:
                matched["status"] = mapped_status
            matched["synced_to_backlog"] = True
            matched["last_backlog_event"] = event_type
            BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
            return {"status": "updated", "ticket_id": matched.get("id"), "new_status": matched.get("status")}

        if event_type == 1 and summary:
            now = datetime.now()
            parts = [p.strip() for p in summary.split("-")]
            company = parts[0] if len(parts) >= 1 and parts[0] else "Backlog Import"
            mobile = parts[1] if len(parts) >= 2 else ""
            issue_type = parts[2] if len(parts) >= 3 and parts[2] in ISSUE_CATEGORIES else "Query"
            manager_name, manager_email = _find_support_manager()
            assigned_to, assigned_email, reason = _pick_assignee(issue_type, tickets, now=now)
            ticket_id = f"REC-{len(tickets) + 1001}"
            new_ticket = {
                "id": ticket_id,
                "status": mapped_status or "OPEN",
                "created_under": manager_name,
                "company_name": company,
                "email_id": str((payload.get("createdUser") or {}).get("mailAddress") or ""),
                "mobile_number": mobile,
                "issue_type": issue_type,
                "attachment": "",
                "attachment_id": "",
                "attachment_filename": "",
                "description": description or summary,
                "sla": "24 hrs",
                "synced_to_backlog": True,
                "backlog_issue_id": backlog_id,
                "assigned_to": assigned_to or manager_name,
                "assigned_email": assigned_email or manager_email,
                "assigned_at": now.isoformat(timespec="seconds"),
                "assignment_mode": "auto_schedule" if assigned_to else "manager_intake",
                "assignment_reason": f"Backlog webhook -> {reason}" if assigned_to else f"Backlog webhook -> {manager_name}",
            }
            tickets.append(new_ticket)
            BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
            return {"status": "created", "ticket_id": ticket_id, "assigned_to": new_ticket["assigned_to"]}

        return {"status": "ignored", "reason": "no_matching_ticket"}

    @app.get("/team")
    async def list_support_team(request: Request) -> list[dict[str, object]]:
        _require_admin_key(request)
        shifts = _load_schedule()
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8")) if BACKLOG_FILE.exists() else []
        now = datetime.now()
        on_shift_names = {str(s["assignee_name"]) for s in shifts if _is_shift_active(s, now)}
        workloads = _compute_agent_workloads(tickets)

        agents: dict[str, dict[str, object]] = {}
        for s in shifts:
            name = str(s.get("assignee_name") or "").strip()
            if not name or name in agents:
                continue
            w = workloads.get(name, _empty_workload())
            agents[name] = {
                "name": name,
                "email": str(s.get("assignee_email") or ""),
                "role": str(s.get("role") or "Support Executive"),
                "auto_assign": s.get("auto_assign", True) is not False,
                "on_shift": name in on_shift_names,
                **w,
            }

        for name, w in workloads.items():
            if name not in agents:
                email = next(
                    (str(t.get("assigned_email") or "") for t in tickets if t.get("assigned_to") == name and t.get("assigned_email")),
                    "",
                )
                agents[name] = {
                    "name": name,
                    "email": email,
                    "on_shift": name in on_shift_names,
                    **w,
                }

        return sorted(
            agents.values(),
            key=lambda a: (0 if a["on_shift"] else 1, int(a["workload_score"]), str(a["name"]).lower()),
        )

    @app.get("/dashboard")
    async def serve_dashboard() -> FileResponse:
        dashboard_path = Path(__file__).parent / "dashboard.html"
        if not dashboard_path.exists():
            raise HTTPException(status_code=404, detail="dashboard.html not found")
        return FileResponse(dashboard_path, media_type="text/html")

    @app.get("/admin")
    async def serve_admin() -> FileResponse:
        admin_path = Path(__file__).parent / "admin.html"
        if not admin_path.exists():
            raise HTTPException(status_code=404, detail="admin.html not found")
        return FileResponse(admin_path, media_type="text/html")

    @app.get("/agent")
    async def serve_agent() -> FileResponse:
        agent_path = Path(__file__).parent / "agent.html"
        if not agent_path.exists():
            raise HTTPException(status_code=404, detail="agent.html not found")
        return FileResponse(agent_path, media_type="text/html")

    @app.get("/chat")
    async def serve_chat() -> FileResponse:
        chat_path = Path(__file__).parent / "index.html"
        if not chat_path.exists():
            raise HTTPException(status_code=404, detail="index.html not found")
        return FileResponse(chat_path, media_type="text/html")


async def _cognito_initiate_auth(
    auth_flow: str,
    auth_params: dict[str, str],
    region: str,
    client_id: str,
) -> dict[str, object]:
    """Authenticate against AWS Cognito Identity Provider without requiring boto3."""
    endpoint = f"https://cognito-idp.{region}.amazonaws.com/"
    headers = {
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
    }
    payload = {
        "AuthFlow": auth_flow,
        "ClientId": client_id,
        "AuthParameters": auth_params,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
    if not resp.is_success:
        raise RuntimeError(f"Cognito {auth_flow} failed ({resp.status_code}): {resp.text}")
    result = resp.json().get("AuthenticationResult") or {}
    if not result.get("IdToken"):
        raise RuntimeError(f"Cognito {auth_flow} did not return an IdToken")
    return result


async def _get_appsync_token(
    session_id: str = "",
    force_refresh: bool = False,
    skip_session: bool = False,
) -> tuple[str, str]:
    """Resolve an AppSync Cognito IdToken from session JWT, Cognito service account, or .env."""
    if not skip_session and session_id and session_id in _SESSION_TOKENS:
        return _SESSION_TOKENS[session_id], "session"

    client_id = os.getenv("RECAHO_COGNITO_CLIENT_ID", "").strip()
    username = os.getenv("RECAHO_COGNITO_USERNAME", "").strip()
    password = os.getenv("RECAHO_COGNITO_PASSWORD", "").strip()
    region = os.getenv("RECAHO_COGNITO_REGION", "ap-south-1").strip() or "ap-south-1"

    if client_id and username and password:
        now = time.time()
        cached_token = str(_COGNITO_CACHE.get("id_token") or "")
        expires_at = float(_COGNITO_CACHE.get("expires_at") or 0.0)
        if cached_token and not force_refresh and now < (expires_at - 60):
            return cached_token, "cognito"

        refresh_token = str(_COGNITO_CACHE.get("refresh_token") or "")
        result: dict[str, object] | None = None
        if refresh_token and not force_refresh:
            try:
                result = await _cognito_initiate_auth(
                    "REFRESH_TOKEN_AUTH",
                    {"REFRESH_TOKEN": refresh_token},
                    region,
                    client_id,
                )
            except RuntimeError:
                result = None

        if result is None:
            result = await _cognito_initiate_auth(
                "USER_PASSWORD_AUTH",
                {"USERNAME": username, "PASSWORD": password},
                region,
                client_id,
            )

        id_token = str(result["IdToken"])
        _COGNITO_CACHE["id_token"] = id_token
        if result.get("RefreshToken"):
            _COGNITO_CACHE["refresh_token"] = str(result["RefreshToken"])
        _COGNITO_CACHE["expires_at"] = now + int(result.get("ExpiresIn", 3600))
        return id_token, "cognito"

    env_token = os.getenv("RECAHO_APPSYNC_TOKEN", "").strip()
    return env_token, ("env" if env_token else "")


async def _submit_to_recaho_appsync(
    company_name: str,
    email_id: str,
    mobile_number: str,
    issue_type: str,
    description: str,
    attachment_id: str = "",
    session_id: str = "",
) -> str | None:
    """Send ticket to Recaho's AppSync Backlog integration if configured. Returns error string or None on success."""
    load_dotenv(ENV_FILE, override=True)
    url = os.getenv("RECAHO_APPSYNC_URL", "").strip()
    to_addr = os.getenv("RECAHO_BACKLOG_TO", "").strip()
    domain = os.getenv("RECAHO_DOMAIN", "sumantdemo.inmyarea.in").strip()

    try:
        token, source = await _get_appsync_token(session_id=session_id)
    except RuntimeError as exc:
        return str(exc)

    if not (url and token and to_addr):
        return "not_configured"

    variables: dict[str, object] = {
        "domain": domain,
        "from": email_id,
        "to": to_addr,
        "subject": f"{company_name}-{mobile_number}-{issue_type}- AM (AI Support)",
        "text": description,
    }

    attachment = _load_attachment(attachment_id) if attachment_id else None
    if attachment:
        variables["attachments"] = [
            {
                "content": attachment["content"],
                "filename": attachment["filename"],
                "type": attachment["type"],
                "disposition": "attachment",
            }
        ]

    payload = {
        "operationName": "sendEmailWithData",
        "variables": variables,
        "query": SEND_EMAIL_MUTATION,
    }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            url,
            json=payload,
            headers={"content-type": "application/json", "authorization": token},
        )
        if resp.status_code == 401 and (source == "cognito" or source == "session"):
            try:
                retry_token, _ = await _get_appsync_token(
                    session_id=session_id,
                    force_refresh=True,
                    skip_session=(source == "session"),
                )
            except RuntimeError as exc:
                return str(exc)
            if retry_token and retry_token != token:
                resp = await client.post(
                    url,
                    json=payload,
                    headers={"content-type": "application/json", "authorization": retry_token},
                )

    if resp.status_code == 401:
        return "AppSync token expired (Cognito JWT lasts 1 hour). Configure Cognito service account, pass live JWT, or refresh RECAHO_APPSYNC_TOKEN."
    if not resp.is_success:
        return f"AppSync HTTP {resp.status_code}: {resp.text}"

    body = resp.json()
    if body.get("errors"):
        return f"AppSync GraphQL error: {body['errors']}"
    return None


def _normalize_day(raw: str) -> str:
    clean = raw.strip().lower()
    for day in _DAYS_OF_WEEK:
        if day.lower() == clean or day.lower()[:3] == clean[:3]:
            return day
    raise ValueError(f"Invalid day '{raw}'. Use Monday..Sunday.")


_DEFAULT_WEEKS = ["WEEK 1", "WEEK 2", "WEEK 3", "WEEK 4"]


def _sorted_weeks(weeks: dict[str, list[dict[str, object]]]) -> list[str]:
    all_keys = set(_DEFAULT_WEEKS) | set(weeks.keys())

    def _week_key(k: str) -> tuple[int, str]:
        m = re.match(r"^WEEK\s*(\d+)$", k.strip().upper())
        return (int(m.group(1)), k) if m else (999, k)

    return sorted(all_keys, key=_week_key)


def _load_schedule_store() -> dict[str, object]:
    if not SCHEDULE_FILE.exists():
        return {"active_week": "WEEK 1", "weeks": {w: [] for w in _DEFAULT_WEEKS}}
    raw = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {
            "active_week": "WEEK 1",
            "weeks": {"WEEK 1": raw, "WEEK 2": [], "WEEK 3": [], "WEEK 4": []},
        }
    return raw


def _save_schedule_store(store: dict[str, object]) -> None:
    SCHEDULE_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")


def _load_schedule(week: str | None = None) -> list[dict[str, object]]:
    store = _load_schedule_store()
    target = (week or str(store.get("active_week") or "WEEK 1")).strip().upper()
    weeks: dict[str, list[dict[str, object]]] = store.get("weeks") or {}
    return list(weeks.get(target) or [])


def _save_schedule(
    shifts: list[dict[str, object]],
    week: str = "WEEK 1",
    set_active: bool = True,
) -> None:
    store = _load_schedule_store()
    weeks: dict[str, list[dict[str, object]]] = store.get("weeks") or {}
    target = week.strip().upper() or "WEEK 1"
    weeks[target] = shifts
    store["weeks"] = weeks
    if set_active or not store.get("active_week"):
        store["active_week"] = target
    _save_schedule_store(store)


def _parse_schedule_csv(csv_text: str) -> list[dict[str, object]]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        raise ValueError("CSV is empty or missing header row")

    field_map = {str(f).strip().lower(): f for f in reader.fieldnames if f}
    day_cols: dict[str, str] = {}
    for low, orig in field_map.items():
        for day in _DAYS_OF_WEEK:
            if low.startswith(day.lower()) or low.startswith(day.lower()[:3]):
                day_cols[day] = orig
                break

    shifts: list[dict[str, object]] = []
    is_matrix = len(day_cols) >= 2 and not ("day" in field_map)

    for row in reader:
        norm = {str(k).strip().lower(): str(v or "").strip() for k, v in row.items() if k is not None}
        if is_matrix:
            name = (
                norm.get("employee name")
                or norm.get("empolyee name")
                or norm.get("assignee_name")
                or norm.get("name")
                or ""
            )
            if not name:
                continue
            email = norm.get("email") or norm.get("assignee_email") or ""
            for day, orig_col in day_cols.items():
                cell = str(row.get(orig_col) or "").strip()
                if not cell or cell.lower() in {"week-off", "week off", "holiday", "leave", "off", "-"}:
                    continue
                for part in re.split(r"\s*&\s*", cell):
                    m = re.match(r"^(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})$", part.strip())
                    if m:
                        shifts.append(
                            {
                                "day": day,
                                "start_time": m.group(1).zfill(5),
                                "end_time": m.group(2).zfill(5),
                                "assignee_name": name,
                                "assignee_email": email,
                                "issue_types": [],
                            }
                        )
        else:
            name = norm.get("assignee_name") or norm.get("name") or norm.get("agent") or ""
            day_raw = norm.get("day") or ""
            if not name or not day_raw:
                continue
            issues_raw = norm.get("issue_types") or norm.get("issues") or ""
            issue_types = [x.strip() for x in re.split(r"[|;]", issues_raw) if x.strip()]
            shifts.append(
                {
                    "day": _normalize_day(day_raw),
                    "start_time": norm.get("start_time") or norm.get("start") or "09:00",
                    "end_time": norm.get("end_time") or norm.get("end") or "18:00",
                    "assignee_name": name,
                    "assignee_email": norm.get("assignee_email") or norm.get("email") or "",
                    "issue_types": issue_types,
                }
            )

    if not shifts:
        raise ValueError("No valid shift rows found in CSV")
    return shifts


def _is_shift_active(shift: dict[str, object], now: datetime) -> bool:
    if str(shift.get("day", "")).lower() != now.strftime("%A").lower():
        return False
    start = str(shift.get("start_time") or "00:00")
    end = str(shift.get("end_time") or "23:59")
    hhmm = now.strftime("%H:%M")
    if start <= end:
        return start <= hhmm <= end
    return hhmm >= start or hhmm <= end


def _find_agent_email(assignee_name: str) -> str:
    for shift in _load_schedule():
        if str(shift.get("assignee_name", "")).strip().lower() == assignee_name.lower():
            return str(shift.get("assignee_email") or "")
    return ""


def _empty_workload() -> dict[str, int]:
    return {
        "open": 0,
        "in_progress": 0,
        "resolved": 0,
        "total": 0,
        "active_tickets": 0,
        "workload_score": 0,
        "completion_rate": 100,
    }


def _compute_agent_workloads(tickets: list[dict[str, object]]) -> dict[str, dict[str, int]]:
    """Compute per-agent ticket counts, progress rate, and weighted workload score."""
    workloads: dict[str, dict[str, int]] = {}
    for t in tickets:
        name = str(t.get("assigned_to") or "").strip()
        if not name:
            continue
        w = workloads.setdefault(name, _empty_workload())
        status = str(t.get("status") or "OPEN").upper()
        w["total"] += 1
        if status == "OPEN":
            w["open"] += 1
        elif status == "IN_PROGRESS":
            w["in_progress"] += 1
        elif status == "RESOLVED":
            w["resolved"] += 1

    for w in workloads.values():
        w["active_tickets"] = w["open"] + w["in_progress"]
        w["workload_score"] = (w["open"] * 2) + w["in_progress"]
        w["completion_rate"] = round((w["resolved"] / w["total"]) * 100) if w["total"] > 0 else 100
    return workloads


def _find_support_manager() -> tuple[str, str]:
    for shift in _load_schedule():
        if shift.get("role") == "Support Manager" or shift.get("auto_assign") is False:
            return str(shift.get("assignee_name") or "Sumant"), str(shift.get("assignee_email") or "")
    return "Sumant", "sumantdixit@amonex.in"


def _pick_assignee(
    issue_type: str,
    tickets: list[dict[str, object]],
    now: datetime | None = None,
) -> tuple[str, str, str]:
    now = now or datetime.now()
    active_shifts = [
        s for s in _load_schedule()
        if _is_shift_active(s, now) and s.get("auto_assign", True) is not False
    ]
    if not active_shifts:
        return "", "", ""

    specialized = [
        s for s in active_shifts
        if issue_type and issue_type in (s.get("issue_types") or [])
    ]
    candidates = specialized or [
        s for s in active_shifts if not (s.get("issue_types") or [])
    ] or active_shifts

    workloads = _compute_agent_workloads(tickets)

    def _score_key(shift: dict[str, object]) -> tuple[int, int, int, str]:
        person = str(shift["assignee_name"])
        w = workloads.get(person, _empty_workload())
        return (w["workload_score"], w["active_tickets"], w["open"], person.lower())

    best = min(candidates, key=_score_key)
    name = str(best["assignee_name"])
    w = workloads.get(name, _empty_workload())
    reason = (
        f"Auto-assigned (score={w['workload_score']}: "
        f"{w['open']} Open, {w['in_progress']} In Progress, {w['resolved']} Resolved)"
    )
    return name, str(best.get("assignee_email") or ""), reason


@p.tool
async def create_open_ticket(
    context: p.ToolContext,
    company_name: str,
    email_id: str,
    mobile_number: str,
    issue_type: str,
    description: str,
    attachment_url: str = "",
    attachment_id: str = "",
) -> p.ToolResult:
    """Create a new ticket in Recaho's OPEN support backlog."""
    if issue_type not in ISSUE_CATEGORIES:
        return p.ToolResult(
            data=(
                f"Invalid issue_type '{issue_type}'. "
                f"Must be one of: {', '.join(ISSUE_CATEGORIES)}."
            )
        )

    appsync_err = await _submit_to_recaho_appsync(
        company_name=company_name,
        email_id=email_id,
        mobile_number=mobile_number,
        issue_type=issue_type,
        description=description,
        attachment_id=attachment_id,
        session_id=context.session_id,
    )

    attachment = _load_attachment(attachment_id) if attachment_id else None
    tickets = []
    if BACKLOG_FILE.exists():
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))

    now = datetime.now()
    manager_name, manager_email = _find_support_manager()
    assigned_to, assigned_email, reason = _pick_assignee(issue_type, tickets, now=now)

    if assigned_to:
        assignment_mode = "auto_schedule"
        assignment_reason = f"Generated under {manager_name} -> {reason}"
    else:
        assigned_to = manager_name
        assigned_email = manager_email
        assignment_mode = "manager_intake"
        assignment_reason = f"Generated under {manager_name} (no executive on shift)"

    ticket_id = f"REC-{len(tickets) + 1001}"
    ticket = {
        "id": ticket_id,
        "status": "OPEN",
        "created_under": manager_name,
        "company_name": company_name,
        "email_id": email_id,
        "mobile_number": mobile_number,
        "issue_type": issue_type,
        "attachment": attachment_url,
        "attachment_id": attachment_id,
        "attachment_filename": attachment["filename"] if attachment else "",
        "description": description,
        "sla": "24 hrs",
        "synced_to_backlog": appsync_err is None,
        "assigned_to": assigned_to,
        "assigned_email": assigned_email,
        "assigned_at": now.isoformat(timespec="seconds"),
        "assignment_mode": assignment_mode,
        "assignment_reason": assignment_reason,
    }
    tickets.append(ticket)
    BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
    print(f"\n[OPEN BACKLOG] Created {ticket_id} (synced={appsync_err is None}, assigned={assigned_to or 'Unassigned'}): {ticket}")

    assign_note = f" Assigned to {assigned_to}." if assigned_to else ""
    if appsync_err and appsync_err != "not_configured":
        return p.ToolResult(
            data=(
                f"Saved locally as {ticket_id}{assign_note}, but live Backlog sync failed: {appsync_err}"
            )
        )

    return p.ToolResult(
        data=(
            f"Ticket {ticket_id} created in OPEN backlog under '{issue_type}'.{assign_note} "
            "Resolution time is 24 hrs."
        )
    )


@p.tool
async def escalate_to_human(customer_email: str, summary: str) -> p.ToolResult:
    """Escalate a support conversation to Recaho's human support team."""
    # TODO: Integrate with Slack webhook, Zendesk, Freshdesk, or email
    print(f"\n[ESCALATION] Customer: {customer_email} | Summary: {summary}")
    return p.ToolResult(
        data=f"Ticket created and escalated to Recaho human support for {customer_email}."
    )


async def main() -> None:
    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Copy .env.example to .env and add your key."
        )

    port = int(os.getenv("PORT", "8800"))

    async with p.Server(
        port=port,
        configure_api=configure_api,
        models={
            "react": p.ModelConfig(model="gemini:gemini-3.1-flash-lite", reasoning="minimal"),
            "review.*": p.ModelConfig(model="gemini:gemini-3.1-flash-lite", reasoning="minimal"),
            "matching.*": p.ModelConfig(model="gemini:gemini-3.1-flash-lite", reasoning="minimal"),
            "*": "gemini",
        },
    ) as server:
        agent = await server.create_agent(
            id="recaho-support",
            name="Recaho Support",
            instructions=(
                "You are Recaho's customer support specialist. "
                "Be warm, concise, and accurate. Never invent account details or policy terms."
            ),
        )

        escalation_reply = await agent.create_canned_response(
            "I've escalated your request to our Recaho support team, and a specialist will follow up with you shortly.",
            note="Use whenever a conversation is handed off to a human agent.",
        )

        await agent.create_policy(
            title="Account & billing lookup",
            content=(
                "When a customer asks about their account, subscription plan, or billing status, "
                "ask for their email address if they have not provided it yet, call lookup_recaho_account, "
                "and answer strictly using the returned data."
            ),
            tools=[lookup_recaho_account],
        )

        await agent.create_policy(
            title="Refunds, disputes & human handoff",
            content=(
                "Never approve or promise a refund directly. If a customer asks for a refund, "
                "reports a billing dispute, or asks to speak to a human, ask for their email if missing "
                "and call escalate_to_human with a concise summary."
            ),
            tools=[escalate_to_human],
            canned_responses=[escalation_reply],
        )

        await agent.create_policy(
            title="Front-door troubleshooting and ticket creation",
            content=(
                "When a client has an issue you cannot resolve directly, or asks to raise a support ticket:\n"
                f"{TROUBLESHOOTING_GUIDE}\n\n"
                "If troubleshooting does not resolve it (or they still want a ticket):\n"
                "1) Collect their Company Name, Email Id, Mobile Number, and a clear Description.\n"
                f"2) Map their problem to one exact Issue Type: {', '.join(ISSUE_CATEGORIES)}.\n"
                "3) If the customer already attached an image (shown as [Attachment: <filename> | id=<attachment_id>]), "
                "pass that exact attachment_id to create_open_ticket. Otherwise ask if they have an attachment/screenshot URL (optional).\n"
                "4) Call create_open_ticket and share the ticket ID, noting that resolution time is 24 hrs."
            ),
            tools=[create_open_ticket],
        )

        print("\nSetup complete! Starting Parlant server on http://localhost:8800 (Ctrl+C to stop)...")


if __name__ == "__main__":
    asyncio.run(main())
