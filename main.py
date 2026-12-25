import asyncio
import base64
import binascii
import json
import os
from pathlib import Path
import re
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
import httpx
import parlant.sdk as p
from pydantic import BaseModel

ENV_FILE = Path(__file__).parent / ".env"
load_dotenv(ENV_FILE)

BACKLOG_FILE = Path(__file__).parent / "open_backlog.json"
UPLOADS_DIR = Path(__file__).parent / "uploads"
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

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


async def configure_api(app: FastAPI) -> None:
    """Register binary attachment upload endpoint on Parlant's FastAPI server."""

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


async def _submit_to_recaho_appsync(
    company_name: str,
    email_id: str,
    mobile_number: str,
    issue_type: str,
    description: str,
    attachment_id: str = "",
) -> str | None:
    """Send ticket to Recaho's AppSync Backlog integration if configured. Returns error string or None on success."""
    load_dotenv(ENV_FILE, override=True)
    url = os.getenv("RECAHO_APPSYNC_URL", "").strip()
    token = os.getenv("RECAHO_APPSYNC_TOKEN", "").strip()
    to_addr = os.getenv("RECAHO_BACKLOG_TO", "").strip()
    domain = os.getenv("RECAHO_DOMAIN", "sumantdemo.inmyarea.in").strip()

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
    headers = {
        "content-type": "application/json",
        "authorization": token,
    }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload, headers=headers)

    if resp.status_code == 401:
        return "AppSync token expired (Cognito JWT lasts 1 hour). Refresh RECAHO_APPSYNC_TOKEN in .env."
    if not resp.is_success:
        return f"AppSync HTTP {resp.status_code}: {resp.text}"

    body = resp.json()
    if body.get("errors"):
        return f"AppSync GraphQL error: {body['errors']}"
    return None


@p.tool
async def create_open_ticket(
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
    )

    attachment = _load_attachment(attachment_id) if attachment_id else None
    tickets = []
    if BACKLOG_FILE.exists():
        tickets = json.loads(BACKLOG_FILE.read_text(encoding="utf-8"))

    ticket_id = f"REC-{len(tickets) + 1001}"
    ticket = {
        "id": ticket_id,
        "status": "OPEN",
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
    }
    tickets.append(ticket)
    BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
    print(f"\n[OPEN BACKLOG] Created {ticket_id} (synced={appsync_err is None}): {ticket}")

    if appsync_err and appsync_err != "not_configured":
        return p.ToolResult(
            data=(
                f"Saved locally as {ticket_id}, but live Backlog sync failed: {appsync_err}"
            )
        )

    return p.ToolResult(
        data=(
            f"Ticket {ticket_id} created in OPEN backlog under '{issue_type}'. "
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

    async with p.Server(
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
