# Claims BI Agent

A read-only Business Intelligence (BI) SQL agent backed by DuckDB and an OpenAI-compatible LLM (`openai/gpt-oss-120b` via Groq by default). The agent enforces claims business rules (latest-load deduplication, `--as-of` relative time windows, approval/rejection logic, SGD currency normalization, and `'Unknown'` reconciliation for missing dimension keys) while blocking write queries and restricted columns (`claim_diagnosis.diagnosis_note`).

## Setup

1. Create and activate a virtual environment (Python 3.10+):

   ```bash
   python -m venv .venv
   # macOS / Linux:
   source .venv/bin/activate
   # Windows (PowerShell):
   .venv\Scripts\Activate.ps1
   ```
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and add your API key (supports any OpenAI-compatible provider):

   ```bash
   cp .env.example .env
   ```
4. Place `claims.duckdb` in the project root (or pass `--db <path>`).

## Run

- **Ask a question:**

  ```bash
  python run_agent.py --question "How many approved claims were there last month?" --as-of 2026-11-30
  ```
- **Run a read-only SQL query:**

  ```bash
  python run_sql.py --sql "SELECT COUNT(*) FROM drug" --db claims.duckdb
  ```
- **Run the evaluation suite:**

  ```bash
  python eval.py
  ```
