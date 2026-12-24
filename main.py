import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv
import parlant.sdk as p

load_dotenv()

BACKLOG_FILE = Path(__file__).parent / "open_backlog.json"

ISSUE_CATEGORIES = [
    "Application Issue",
    "Data Issue",
    "Printer Issue",
    "Training Required",
    "Setup Pending",
    "Query",
]

TROUBLESHOOTING_POLICIES = [
    (
        "Troubleshooting: Printer Issue",
        "When a client reports a printing problem (KOT, bill, or receipt printer): "
        "1) Ask them to check printer power, paper roll, and cable/Bluetooth/Wi-Fi connection. "
        "2) Ask them to verify the correct printer is selected in Recaho POS/app settings and restart the app/printer. "
        "3) If it still does not print, proceed to create_open_ticket with issue_type='Printer Issue'.",
    ),
    (
        "Troubleshooting: Application Issue",
        "When a client reports a crash, freeze, loading error, or QR/app bug: "
        "1) Ask which screen or action is failing. "
        "2) Suggest refreshing the page, clearing browser/app cache, or logging out and back in, and checking internet connectivity. "
        "3) If the issue persists, proceed to create_open_ticket with issue_type='Application Issue'.",
    ),
    (
        "Troubleshooting: Data Issue",
        "When a client reports wrong numbers, missing items, or mismatched records/reports: "
        "1) Ask which specific item, bill, date, or report is affected and ask them to refresh/sync once. "
        "2) Do not guess or alter data; if the mismatch remains, proceed to create_open_ticket with issue_type='Data Issue' "
        "including the affected record details in the description.",
    ),
    (
        "Troubleshooting: Training Required",
        "When a client asks how to use a Recaho feature or requests staff training: "
        "1) Ask which feature or workflow they need help with (e.g., billing, menu, reports, QR ordering) and give brief guidance if it's a quick question. "
        "2) If they want a guided walkthrough or team training session, proceed to create_open_ticket with issue_type='Training Required'.",
    ),
    (
        "Troubleshooting: Setup Pending",
        "When a client says onboarding, store setup, menu upload, QR, or tax/payment configuration is incomplete: "
        "1) Ask which part of the setup is pending. "
        "2) Collect their details and proceed to create_open_ticket with issue_type='Setup Pending' so the team can complete it within 24 hrs.",
    ),
    (
        "Troubleshooting: Query",
        "When a client has a general question about Recaho: "
        "1) Answer clearly if it is a general question you can help with, or ask clarifying details. "
        "2) If it needs account-specific confirmation or follow-up from Recaho's team, proceed to create_open_ticket with issue_type='Query'.",
    ),
]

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


@p.tool
async def create_open_ticket(
    company_name: str,
    email_id: str,
    mobile_number: str,
    issue_type: str,
    description: str,
    attachment_url: str = "",
) -> p.ToolResult:
    """Create a new ticket in Recaho's OPEN support backlog."""
    if issue_type not in ISSUE_CATEGORIES:
        return p.ToolResult(
            data=(
                f"Invalid issue_type '{issue_type}'. "
                f"Must be one of: {', '.join(ISSUE_CATEGORIES)}."
            )
        )

    # TODO: Replace this local file write with a POST request to Recaho's backlog API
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
        "description": description,
        "sla": "24 hrs",
    }
    tickets.append(ticket)
    BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
    print(f"\n[OPEN BACKLOG] Created {ticket_id}: {ticket}")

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
        models={
            "react": p.ModelConfig(model="gemini:gemini-3.1-flash-lite"),
            "review.*": p.ModelConfig(model="gemini:gemini-3.1-flash-lite"),
            "matching.*": p.ModelConfig(model="gemini:gemini-3.1-flash-lite"),
            "*": "gemini",
        }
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
            title="Front-door ticket creation",
            content=(
                "When a client has an issue you cannot resolve directly, or asks to raise a support ticket: "
                "1) Offer brief troubleshooting first (especially for Printer Issue, Training Required, or Query). "
                "2) Collect their Company Name, Email Id, Mobile Number, and a clear Description of the issue. "
                "3) Map their problem to one of these exact Issue Type dropdown options: "
                f"{', '.join(ISSUE_CATEGORIES)}. "
                "4) Ask if they have an attachment/screenshot URL (optional). "
                "5) Call create_open_ticket and share the ticket ID, noting that resolution time is 24 hrs."
            ),
            tools=[create_open_ticket],
        )

        for title, content in TROUBLESHOOTING_POLICIES:
            await agent.create_policy(
                title=title,
                content=content,
                tools=[create_open_ticket],
            )

        print("\nSetup complete! Starting Parlant server on http://localhost:8800 (Ctrl+C to stop)...")


if __name__ == "__main__":
    asyncio.run(main())
