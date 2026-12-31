import asyncio
import base64
import binascii
from collections import deque
import csv
from datetime import datetime, timedelta, timezone
import hmac
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
MAX_UPLOAD_FILES = 500
UPLOAD_MAX_AGE_SECONDS = 7 * 24 * 3600
UPLOAD_RATE_LIMIT = 20
UPLOAD_RATE_WINDOW_SECONDS = 60
MAX_SESSION_TOKENS = 5000
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ALLOWED_IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
}
_UPLOAD_HISTORY: dict[str, deque[float]] = {}
_SESSION_TOKENS: dict[str, str] = {}
_BACKLOG_LOCK = asyncio.Lock()
_SCHEDULE_LOCK = asyncio.Lock()
_COGNITO_LOCK = asyncio.Lock()
_ENV_MTIME: float | None = None
_COGNITO_CACHE: dict[str, object] = {
    "id_token": "",
    "refresh_token": "",
    "expires_at": 0.0,
}


def _now() -> datetime:
    tz_name = os.getenv("RECAHO_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
    try:
        return datetime.now(ZoneInfo(tz_name))
    except ZoneInfoNotFoundError:
        return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def _maybe_reload_env() -> None:
    """Reload .env only when the file's mtime changes, avoiding per-request os.environ thrashing."""
    global _ENV_MTIME
    if not ENV_FILE.exists():
        return
    mtime = ENV_FILE.stat().st_mtime
    if _ENV_MTIME is None or mtime != _ENV_MTIME:
        load_dotenv(ENV_FILE, override=True)
        _ENV_MTIME = mtime


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _read_tickets() -> list[dict[str, object]]:
    if not BACKLOG_FILE.exists():
        return []
    raw = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))
    return raw if isinstance(raw, list) else []


def _write_tickets(tickets: list[dict[str, object]]) -> None:
    _atomic_write_json(BACKLOG_FILE, tickets)


def _next_ticket_id(tickets: list[dict[str, object]]) -> str:
    max_num = 1000
    for t in tickets:
        m = re.match(r"^REC-(\d+)$", str(t.get("id") or "").strip())
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"REC-{max_num + 1}"


def _normalize_time(raw: str, default: str = "09:00") -> str:
    text = (raw or "").strip() or default
    m = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if not m:
        raise ValueError(f"Invalid time '{raw}'. Use HH:MM (24-hour format).")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid time '{raw}'. Hour must be 00-23 and minute 00-59.")
    return f"{hour:02d}:{minute:02d}"


def _parse_bool(raw: str, default: bool = True) -> bool:
    clean = (raw or "").strip().lower()
    if not clean:
        return default
    if clean in {"1", "true", "yes", "y"}:
        return True
    if clean in {"0", "false", "no", "n"}:
        return False
    return default


def _parse_backlog_summary(summary: str) -> tuple[str, str, str]:
    """Parse company, mobile, and issue_type from Backlog subject even when company has hyphens."""
    pattern = re.compile(
        r"^(?P<company>.+?)-(?P<mobile>[^-]+)-(?P<issue>[^-]+)-\s*AM\s*\(AI Support\)$",
        re.IGNORECASE,
    )
    m = pattern.match(summary)
    if m:
        company = m.group("company").strip() or "Backlog Import"
        mobile = m.group("mobile").strip()
        raw_issue = m.group("issue").strip()
        issue = raw_issue if raw_issue in ISSUE_CATEGORIES else "Query"
        return company, mobile, issue

    parts = [p.strip() for p in summary.split("-")]
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] in ISSUE_CATEGORIES:
            company = "-".join(parts[: max(0, idx - 1)]).strip() or "Backlog Import"
            mobile = parts[idx - 1].strip() if idx >= 1 else ""
            return company, mobile, parts[idx]

    company = parts[0] if parts and parts[0] else "Backlog Import"
    mobile = parts[1] if len(parts) >= 2 else ""
    return company, mobile, "Query"


def _has_cognito_service_account() -> bool:
    return bool(
        os.getenv("RECAHO_COGNITO_CLIENT_ID", "").strip()
        and os.getenv("RECAHO_COGNITO_USERNAME", "").strip()
        and os.getenv("RECAHO_COGNITO_PASSWORD", "").strip()
    )


async def _push_status_to_backlog(backlog_issue_id: object, status: str) -> str | None:
    """Best-effort push of status changes back to Nulab Backlog when API credentials are configured."""
    base_url = os.getenv("RECAHO_BACKLOG_BASE_URL", "").strip().rstrip("/")
    api_key = os.getenv("RECAHO_BACKLOG_API_KEY", "").strip()
    if not (base_url and api_key and backlog_issue_id):
        return None
    status_id_map = {"OPEN": 1, "IN_PROGRESS": 2, "RESOLVED": 3}
    status_id = status_id_map.get(status)
    if status_id is None:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.patch(
                f"{base_url}/api/v2/issues/{backlog_issue_id}",
                params={"apiKey": api_key},
                data={"statusId": str(status_id)},
            )
        if not resp.is_success:
            return f"Backlog API HTTP {resp.status_code}"
        return None
    except httpx.HTTPError as exc:
        return f"Backlog API error: {exc}"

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

@p.tool
async def lookup_recaho_account(customer_email: str) -> p.ToolResult:
    """Look up a Recaho customer's account details via CRM API (if configured) and local ticket queue."""
    clean_email = customer_email.strip().lower()
    if not clean_email or "@" not in clean_email:
        return p.ToolResult(data="Please provide a valid email address so I can look up the account.")

    _maybe_reload_env()
    lookup_url = os.getenv("RECAHO_ACCOUNT_LOOKUP_URL", "").strip()
    api_key = os.getenv("RECAHO_ACCOUNT_LOOKUP_API_KEY", "").strip()

    remote_info: str | None = None
    if lookup_url:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(lookup_url, params={"email": clean_email}, headers=headers)
            if resp.status_code == 404:
                remote_info = f"No CRM account found for {clean_email}."
            elif resp.is_success:
                data = resp.json()
                remote_info = (
                    f"CRM account {clean_email}: plan={data.get('plan', 'unknown')}, "
                    f"status={data.get('status', 'unknown')}, company={data.get('company_name', 'unknown')}."
                )
            else:
                remote_info = f"Account lookup API returned HTTP {resp.status_code}."
        except (httpx.HTTPError, ValueError) as exc:
            remote_info = f"Account lookup API unavailable ({exc})."

    tickets = _read_tickets()
    matching = [t for t in tickets if str(t.get("email_id") or "").strip().lower() == clean_email]
    open_count = sum(1 for t in matching if str(t.get("status") or "").upper() in {"OPEN", "IN_PROGRESS"})
    ticket_ids = [str(t.get("id")) for t in matching[-5:] if t.get("id")]
    local_info = (
        f"Support tickets for {clean_email}: total={len(matching)}, active={open_count}"
        + (f", recent={', '.join(ticket_ids)}." if ticket_ids else ".")
    )

    if remote_info:
        return p.ToolResult(data=f"{remote_info} {local_info}")
    return p.ToolResult(
        data=(
            f"Live CRM/billing lookup is not configured yet (set RECAHO_ACCOUNT_LOOKUP_URL). "
            f"{local_info}"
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


def _normalize_image_mime(raw_mime: str) -> str:
    clean = raw_mime.strip().lower()
    if clean == "image/jpg":
        clean = "image/jpeg"
    if clean not in _ALLOWED_IMAGE_TYPES:
        raise ValueError(
            f"Unsupported attachment type '{raw_mime}'. Allowed: PNG, JPEG, GIF, WEBP."
        )
    return clean


def _matches_image_signature(data: bytes, mime_type: str) -> bool:
    if mime_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mime_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _sanitize_filename(filename: str) -> str:
    base = Path(filename).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    return cleaned[:120] or "attachment.png"


def _mask_email(email: str) -> str:
    local, sep, domain = email.strip().partition("@")
    if not sep:
        return "***"
    prefix = local[:1] if local else ""
    return f"{prefix}***@{domain}"


def _jwt_subject(token: str) -> str:
    """Extract JWT 'sub' claim (without signature verification) solely to guard session overwrite."""
    parts = token.split(".")
    if len(parts) != 3:
        return ""
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode((payload + padding).encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
        sub = claims.get("sub") if isinstance(claims, dict) else ""
        return str(sub).strip() if sub else ""
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return ""


def _allow_insecure_dev() -> bool:
    return os.getenv("RECAHO_ALLOW_INSECURE_DEV", "").strip().lower() in {"1", "true", "yes"}


def _check_upload_rate_limit(client_ip: str) -> None:
    now = time.monotonic()
    cutoff = now - UPLOAD_RATE_WINDOW_SECONDS
    bucket = _UPLOAD_HISTORY.setdefault(client_ip, deque())
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= UPLOAD_RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many uploads; please wait a moment.")
    bucket.append(now)


def _prune_uploads() -> None:
    if not UPLOADS_DIR.exists():
        return
    now = time.time()
    files = sorted(UPLOADS_DIR.glob("att_*.json"), key=lambda f: f.stat().st_mtime)
    for f in files:
        if now - f.stat().st_mtime > UPLOAD_MAX_AGE_SECONDS:
            f.unlink(missing_ok=True)
    remaining = sorted(UPLOADS_DIR.glob("att_*.json"), key=lambda f: f.stat().st_mtime)
    excess = len(remaining) - MAX_UPLOAD_FILES
    for f in remaining[: max(0, excess)]:
        f.unlink(missing_ok=True)


def _parse_data_url(data_url: str, fallback_type: str) -> tuple[str, str]:
    """Extract and validate image MIME type, magic bytes, and raw base64 payload."""
    mime_type = fallback_type or "image/png"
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

    mime_type = _normalize_image_mime(mime_type)

    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 attachment data") from exc

    if not decoded:
        raise ValueError("Attachment is empty")
    if len(decoded) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"Attachment exceeds {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit")
    if not _matches_image_signature(decoded, mime_type):
        raise ValueError(f"File contents do not match declared image type '{mime_type}'.")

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
    _maybe_reload_env()
    expected = os.getenv("RECAHO_ADMIN_KEY", "").strip()
    if not expected:
        if _allow_insecure_dev():
            return
        raise HTTPException(
            status_code=503,
            detail="Admin access is disabled until RECAHO_ADMIN_KEY is configured.",
        )
    provided = request.headers.get("x-admin-key", "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Staff passkey required")


async def configure_api(app: FastAPI) -> None:
    """Register custom endpoints on Parlant's FastAPI server."""

    @app.get("/health")
    async def health_check() -> dict[str, object]:
        _maybe_reload_env()
        return {
            "status": "ok",
            "appsync_configured": bool(
                os.getenv("RECAHO_APPSYNC_URL", "").strip()
                and os.getenv("RECAHO_BACKLOG_TO", "").strip()
                and os.getenv("RECAHO_DOMAIN", "").strip()
            ),
            "cognito_service_account": _has_cognito_service_account(),
        }

    @app.post("/sessions/{session_id}/auth")
    async def set_session_auth(
        session_id: str, body: SessionAuthRequest, request: Request
    ) -> dict[str, str]:
        if not _SAFE_ID_RE.match(session_id):
            raise HTTPException(status_code=400, detail="Invalid session ID")
        clean_token = body.token.strip()
        if not clean_token:
            raise HTTPException(status_code=400, detail="Auth token cannot be empty")
        if len(clean_token) > 8192:
            raise HTTPException(status_code=400, detail="Auth token is too large")

        existing = _SESSION_TOKENS.get(session_id)
        if existing and not hmac.compare_digest(
            existing.encode("utf-8"), clean_token.encode("utf-8")
        ):
            _maybe_reload_env()
            admin_key = os.getenv("RECAHO_ADMIN_KEY", "").strip()
            provided_admin = request.headers.get("x-admin-key", "").strip()
            is_admin = bool(
                admin_key
                and provided_admin
                and hmac.compare_digest(
                    provided_admin.encode("utf-8"), admin_key.encode("utf-8")
                )
            )
            old_sub = _jwt_subject(existing)
            new_sub = _jwt_subject(clean_token)
            same_subject = bool(
                old_sub
                and new_sub
                and hmac.compare_digest(old_sub.encode("utf-8"), new_sub.encode("utf-8"))
            )
            if not (is_admin or same_subject):
                raise HTTPException(
                    status_code=403,
                    detail="Cannot overwrite an existing session token for a different user.",
                )

        if session_id not in _SESSION_TOKENS and len(_SESSION_TOKENS) >= MAX_SESSION_TOKENS:
            oldest_key = next(iter(_SESSION_TOKENS))
            _SESSION_TOKENS.pop(oldest_key, None)
        _SESSION_TOKENS[session_id] = clean_token
        return {"status": "ok", "session_id": session_id}

    @app.post("/attachments")
    async def upload_attachment(
        body: AttachmentUploadRequest, request: Request
    ) -> dict[str, str]:
        client_ip = request.client.host if request.client else "unknown"
        _check_upload_rate_limit(client_ip)
        safe_name = _sanitize_filename(body.filename)
        try:
            mime_type, clean_b64 = _parse_data_url(body.data_url, body.content_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        _prune_uploads()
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
        return list(reversed(_read_tickets()))

    @app.patch("/tickets/{ticket_id}")
    async def update_ticket(
        ticket_id: str, body: TicketStatusUpdateRequest, request: Request
    ) -> dict[str, object]:
        _require_admin_key(request)
        async with _BACKLOG_LOCK:
            tickets = _read_tickets()
            for ticket in tickets:
                if ticket.get("id") == ticket_id:
                    status_to_sync: str | None = None
                    if body.status is not None:
                        new_status = body.status.strip().upper()
                        if new_status not in _ALLOWED_TICKET_STATUSES:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Invalid status. Must be one of: {', '.join(sorted(_ALLOWED_TICKET_STATUSES))}",
                            )
                        ticket["status"] = new_status
                        status_to_sync = new_status
                    if body.assigned_to is not None:
                        assignee = body.assigned_to.strip()
                        ticket["assigned_to"] = assignee
                        ticket["assigned_email"] = _find_agent_email(assignee) if assignee else ""
                        ticket["assigned_at"] = _now().isoformat(timespec="seconds") if assignee else ""
                        ticket["assignment_mode"] = "manual" if assignee else ""
                    _write_tickets(tickets)
                    result = dict(ticket)
                    backlog_id = ticket.get("backlog_issue_id")
                    break
            else:
                raise HTTPException(status_code=404, detail="Ticket not found")

        if status_to_sync and backlog_id:
            sync_err = await _push_status_to_backlog(backlog_id, status_to_sync)
            if sync_err:
                result["backlog_sync_error"] = sync_err
        return result

    @app.post("/tickets/auto-assign")
    async def auto_assign_unassigned(request: Request) -> dict[str, object]:
        _require_admin_key(request)
        async with _BACKLOG_LOCK:
            tickets = _read_tickets()
            if not tickets:
                return {"assigned_count": 0, "tickets": []}
            now = _now()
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
                _write_tickets(tickets)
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
        now = _now()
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
        async with _SCHEDULE_LOCK:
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
        try:
            for s in body.shifts:
                name = s.assignee_name.strip()
                if not name:
                    continue
                cleaned.append(
                    {
                        "day": _normalize_day(s.day),
                        "start_time": _normalize_time(s.start_time, "09:00"),
                        "end_time": _normalize_time(s.end_time, "18:00"),
                        "assignee_name": name,
                        "assignee_email": s.assignee_email.strip(),
                        "issue_types": [x.strip() for x in s.issue_types if x.strip()],
                        "role": s.role.strip() or "Support Executive",
                        "auto_assign": s.auto_assign,
                    }
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target_week = body.week.strip().upper() or "WEEK 1"
        async with _SCHEDULE_LOCK:
            _save_schedule(cleaned, week=target_week, set_active=body.set_active)
        return {"status": "ok", "week": target_week, "count": len(cleaned), "shifts": cleaned}

    @app.post("/schedule/upload")
    async def upload_schedule_csv(body: ScheduleCsvUploadRequest, request: Request) -> dict[str, object]:
        _require_admin_key(request)
        target_week = body.week.strip().upper() or "WEEK 1"
        async with _SCHEDULE_LOCK:
            existing_shifts = _load_schedule(week=target_week)
            try:
                shifts = _parse_schedule_csv(body.csv_text, existing_shifts=existing_shifts)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            _save_schedule(shifts, week=target_week, set_active=body.set_active)
        return {"status": "ok", "week": target_week, "count": len(shifts), "shifts": shifts}

    @app.get("/webhooks/backlog")
    async def backlog_webhook_check() -> dict[str, str]:
        return {"status": "ok", "webhook": "/webhooks/backlog"}

    @app.post("/webhooks/backlog")
    async def backlog_webhook(request: Request) -> dict[str, object]:
        """Receive Nulab Backlog webhook events and sync issue status/creation into open_backlog.json."""
        _maybe_reload_env()
        secret = os.getenv("RECAHO_BACKLOG_WEBHOOK_SECRET", "").strip()
        if not secret:
            if not _allow_insecure_dev():
                raise HTTPException(
                    status_code=503,
                    detail="Webhook disabled until RECAHO_BACKLOG_WEBHOOK_SECRET is configured.",
                )
        else:
            provided = (
                request.headers.get("x-backlog-secret", "").strip()
                or request.query_params.get("secret", "").strip()
            )
            if not provided or not hmac.compare_digest(
                provided.encode("utf-8"), secret.encode("utf-8")
            ):
                raise HTTPException(status_code=401, detail="Invalid Backlog webhook secret")

        try:
            payload = await request.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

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

        async with _BACKLOG_LOCK:
            tickets = _read_tickets()
            matched = None
            for t in tickets:
                if backlog_id and t.get("backlog_issue_id") == backlog_id:
                    matched = t
                    break
                expected_subject = (
                    f"{t.get('company_name', '')}-{t.get('mobile_number', '')}-"
                    f"{t.get('issue_type', '')}- AM (AI Support)"
                )
                tid = str(t.get("id") or "").strip()
                if summary and (
                    summary == expected_subject
                    or (tid and re.search(rf"\b{re.escape(tid)}\b", summary))
                ):
                    matched = t
                    break

            if matched is not None:
                if backlog_id:
                    matched["backlog_issue_id"] = backlog_id
                if mapped_status:
                    matched["status"] = mapped_status
                matched["synced_to_backlog"] = True
                matched["last_backlog_event"] = event_type
                _write_tickets(tickets)
                return {"status": "updated", "ticket_id": matched.get("id"), "new_status": matched.get("status")}

            if event_type == 1 and summary:
                now = _now()
                company, mobile, issue_type = _parse_backlog_summary(summary)
                manager_name, manager_email = _find_support_manager()
                assigned_to, assigned_email, reason = _pick_assignee(issue_type, tickets, now=now)
                ticket_id = _next_ticket_id(tickets)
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
                _write_tickets(tickets)
                return {"status": "created", "ticket_id": ticket_id, "assigned_to": new_ticket["assigned_to"]}

        return {"status": "ignored", "reason": "no_matching_ticket"}

    @app.get("/team")
    async def list_support_team(request: Request) -> list[dict[str, object]]:
        _require_admin_key(request)
        shifts = _load_schedule()
        tickets = _read_tickets()
        now = _now()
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
    try:
        body = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"Cognito {auth_flow} returned non-JSON response") from exc
    result = body.get("AuthenticationResult") or {}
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
        async with _COGNITO_LOCK:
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
    attachment_url: str = "",
    session_id: str = "",
) -> str | None:
    """Send ticket to Recaho's AppSync Backlog integration if configured. Returns error string or None on success."""
    _maybe_reload_env()
    url = os.getenv("RECAHO_APPSYNC_URL", "").strip()
    to_addr = os.getenv("RECAHO_BACKLOG_TO", "").strip()
    domain = os.getenv("RECAHO_DOMAIN", "").strip()

    try:
        token, source = await _get_appsync_token(session_id=session_id)
    except RuntimeError as exc:
        return str(exc)

    if not (url and token and to_addr and domain):
        return "not_configured"

    body_text = description.strip()
    clean_url = attachment_url.strip()
    if clean_url:
        body_text = f"{body_text}\n\nAttachment URL: {clean_url}" if body_text else f"Attachment URL: {clean_url}"

    variables: dict[str, object] = {
        "domain": domain,
        "from": email_id,
        "to": to_addr,
        "subject": f"{company_name}-{mobile_number}-{issue_type}- AM (AI Support)",
        "text": body_text,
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
        if resp.status_code == 401 and (
            source == "cognito" or (source == "session" and _has_cognito_service_account())
        ):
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
        if source == "session":
            return "Session Cognito token expired. Please refresh your login and retry."
        return "AppSync token expired (Cognito JWT lasts 1 hour). Configure Cognito service account, pass live JWT, or refresh RECAHO_APPSYNC_TOKEN."
    if not resp.is_success:
        return f"AppSync HTTP {resp.status_code}: {resp.text}"

    try:
        body = resp.json()
    except ValueError:
        return f"AppSync returned non-JSON response (HTTP {resp.status_code})"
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
    _atomic_write_json(SCHEDULE_FILE, store)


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


def _parse_schedule_csv(
    csv_text: str,
    existing_shifts: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        raise ValueError("CSV is empty or missing header row")

    existing_meta: dict[str, tuple[str, bool]] = {}
    for s in existing_shifts or []:
        key = str(s.get("assignee_name") or "").strip().lower()
        if key and key not in existing_meta:
            existing_meta[key] = (
                str(s.get("role") or "Support Executive"),
                s.get("auto_assign", True) is not False,
            )

    def _resolve_meta(name: str, norm: dict[str, str]) -> tuple[str, bool]:
        prev_role, prev_auto = existing_meta.get(name.lower(), ("Support Executive", True))
        role = norm.get("role") or prev_role
        auto_assign = _parse_bool(norm.get("auto_assign", ""), default=prev_auto)
        return role, auto_assign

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
            role, auto_assign = _resolve_meta(name, norm)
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
                                "start_time": _normalize_time(m.group(1), "09:00"),
                                "end_time": _normalize_time(m.group(2), "18:00"),
                                "assignee_name": name,
                                "assignee_email": email,
                                "issue_types": [],
                                "role": role,
                                "auto_assign": auto_assign,
                            }
                        )
        else:
            name = norm.get("assignee_name") or norm.get("name") or norm.get("agent") or ""
            day_raw = norm.get("day") or ""
            if not name or not day_raw:
                continue
            issues_raw = norm.get("issue_types") or norm.get("issues") or ""
            issue_types = [x.strip() for x in re.split(r"[|;]", issues_raw) if x.strip()]
            role, auto_assign = _resolve_meta(name, norm)
            shifts.append(
                {
                    "day": _normalize_day(day_raw),
                    "start_time": _normalize_time(norm.get("start_time") or norm.get("start") or "", "09:00"),
                    "end_time": _normalize_time(norm.get("end_time") or norm.get("end") or "", "18:00"),
                    "assignee_name": name,
                    "assignee_email": norm.get("assignee_email") or norm.get("email") or "",
                    "issue_types": issue_types,
                    "role": role,
                    "auto_assign": auto_assign,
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
            return str(shift.get("assignee_name") or "Support Manager"), str(shift.get("assignee_email") or "")
    default_name = os.getenv("RECAHO_DEFAULT_MANAGER_NAME", "Support Manager").strip() or "Support Manager"
    default_email = os.getenv("RECAHO_DEFAULT_MANAGER_EMAIL", "").strip()
    return default_name, default_email


def _pick_assignee(
    issue_type: str,
    tickets: list[dict[str, object]],
    now: datetime | None = None,
) -> tuple[str, str, str]:
    now = now or _now()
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
        attachment_url=attachment_url,
        session_id=context.session_id,
    )

    attachment = _load_attachment(attachment_id) if attachment_id else None
    async with _BACKLOG_LOCK:
        tickets = _read_tickets()
        now = _now()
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

        ticket_id = _next_ticket_id(tickets)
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
        _write_tickets(tickets)
    print(
        f"\n[OPEN BACKLOG] Created {ticket_id} "
        f"(issue_type={issue_type}, synced={appsync_err is None}, assigned={assigned_to or 'Unassigned'})"
    )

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
    """Escalate a support conversation to Recaho's human support team and record an escalation ticket."""
    _maybe_reload_env()
    clean_email = customer_email.strip()
    clean_summary = summary.strip()

    async with _BACKLOG_LOCK:
        tickets = _read_tickets()
        now = _now()
        manager_name, manager_email = _find_support_manager()
        ticket_id = _next_ticket_id(tickets)
        ticket = {
            "id": ticket_id,
            "status": "OPEN",
            "created_under": manager_name,
            "company_name": "Escalation Request",
            "email_id": clean_email,
            "mobile_number": "",
            "issue_type": "Query",
            "attachment": "",
            "attachment_id": "",
            "attachment_filename": "",
            "description": f"[HUMAN ESCALATION] {clean_summary}",
            "sla": "24 hrs",
            "synced_to_backlog": False,
            "assigned_to": manager_name,
            "assigned_email": manager_email,
            "assigned_at": now.isoformat(timespec="seconds"),
            "assignment_mode": "escalation",
            "assignment_reason": f"Escalated to {manager_name}",
        }
        tickets.append(ticket)
        _write_tickets(tickets)

    webhook_status = "not_configured"
    webhook_url = os.getenv("RECAHO_ESCALATION_WEBHOOK_URL", "").strip()
    if webhook_url:
        payload = {
            "text": (
                f"Recaho Support Escalation {ticket_id}\n"
                f"Assigned to: {manager_name}\n"
                f"Customer: {_mask_email(clean_email)}\n"
                f"Summary: {clean_summary}"
            ),
            "ticket_id": ticket_id,
            "assigned_to": manager_name,
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(webhook_url, json=payload)
            webhook_status = "sent" if resp.is_success else f"http_{resp.status_code}"
        except httpx.HTTPError:
            webhook_status = "failed"

    print(
        f"\n[ESCALATION] Created {ticket_id} | customer={_mask_email(clean_email)} "
        f"| webhook={webhook_status} | summary_length={len(clean_summary)}"
    )
    return p.ToolResult(
        data=(
            f"Escalation ticket {ticket_id} created and assigned to {manager_name} "
            f"for {clean_email}."
        )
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

        print(f"\nSetup complete! Starting Parlant server on http://localhost:{port} (Ctrl+C to stop)...")


if __name__ == "__main__":
    asyncio.run(main())
