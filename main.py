import asyncio
import os

from dotenv import load_dotenv
import parlant.sdk as p

load_dotenv()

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
            "react": p.ModelConfig(model="gemini:gemini-3.5-flash-lite"),
            "review.*": p.ModelConfig(model="gemini:gemini-3.5-flash-lite"),
            "matching.*": p.ModelConfig(model="gemini:gemini-3.5-flash-lite"),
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

        print("\nSetup complete! Starting Parlant server on http://localhost:8800 (Ctrl+C to stop)...")


if __name__ == "__main__":
    asyncio.run(main())
