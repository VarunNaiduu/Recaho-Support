# Recaho Customer Support Agent (Parlant + Gemini Free Tier)

## Prerequisites
- Python **3.10–3.14**
- A free Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)

## Setup & Run
```bash
cd recaho-support
python3.12 -m venv .venv   # or python3.10 / python3.11 / uv venv --python 3.12
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and paste your GEMINI_API_KEY

python main.py
```

## Customizing for Recaho
- **Add your real integrations** in `main.py` as `@p.tool` functions (e.g., querying Recaho's database, CRM, or Zendesk/Slack).
- **Add support rules** via `agent.create_policy(...)` in plain English.
- **Lock down exact wording** for sensitive replies via `agent.create_canned_response(...)`.
