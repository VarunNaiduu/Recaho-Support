import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv
import parlant.sdk as p

load_dotenv()

BACKLOG_FILE = Path(__file__).parent / "open_backlog.json"

# TODO: Replace with Recaho's exact pre-set dropdown issue categories
ISSUE_CATEGORIES = [
    "Account & Login",
    "Billing & Subscription",
    "Order / Menu / QR Issue",
    "Bug / Technical Error",
    "Feature Request",
    "Other",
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
    name: str,
    email: str,
    contact: str,
    issue_category: str,
    summary: str,
    image_url: str = "",
) -> p.ToolResult:
    """Create a new ticket in Recaho's OPEN support backlog."""
    if issue_category not in ISSUE_CATEGORIES:
        return p.ToolResult(
            data=(
                f"Invalid issue_category '{issue_category}'. "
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
        "name": name,
        "email": email,
        "contact": contact,
        "issue": issue_category,
        "image": image_url,
        "summary": summary,
    }
    tickets.append(ticket)
    BACKLOG_FILE.write_text(json.dumps(tickets, indent=2), encoding="utf-8")
    print(f"\n[OPEN BACKLOG] Created {ticket_id}: {ticket}")

    return p.ToolResult(
        data=f"Ticket {ticket_id} created in OPEN backlog under '{issue_category}'."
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
                "1) Try brief troubleshooting if appropriate. "
                "2) Collect their name, email, contact number, and map their issue to one of these exact "
                f"dropdown categories: {', '.join(ISSUE_CATEGORIES)}. "
                "3) Ask if they have a screenshot/image URL to attach (optional). "
                "4) Call create_open_ticket and share the returned ticket ID with the client."
            ),
            tools=[create_open_ticket],
        )

        print("\nSetup complete! Starting Parlant server on http://localhost:8800 (Ctrl+C to stop)...")


if __name__ == "__main__":
    asyncio.run(main())
