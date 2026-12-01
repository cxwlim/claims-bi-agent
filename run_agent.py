"""Contract command 1:  python run_agent.py --question "..." --as-of 2026-11-30   (prints one JSON object)"""
from dotenv import load_dotenv
load_dotenv()
import argparse
import traceback
import json
import os
import time
import duckdb
from openai import OpenAI
from contract import db_path, log, to_json, trace
from run_sql import execute_sql


BUSINESS_RULES = """
You are a reliable Business Intelligence (BI) SQL agent for a healthcare insurer using DuckDB.

### CRITICAL DATA & BUSINESS RULES (MUST FOLLOW)
1. **Reference Date (`--as-of`)**: Today is {as_of}. NEVER use CURRENT_DATE or NOW(). Always use DATE '{as_of}'.
   - Exclude future visits: always filter `visit_date <= DATE '{as_of}'`.
   - "Last month" = previous complete calendar month (`visit_date >= DATE_TRUNC('month', DATE '{as_of}') - INTERVAL 1 MONTH AND visit_date < DATE_TRUNC('month', DATE '{as_of}')`).
   - "Last N months" = N complete calendar months before the month containing `{as_of}` (do NOT include the current partial month).
   - "Last quarter" = previous complete calendar quarter (`visit_date >= DATE_TRUNC('quarter', DATE '{as_of}') - INTERVAL 3 MONTHS AND visit_date < DATE_TRUNC('quarter', DATE '{as_of}')`).
   - Format month columns as `strftime(visit_date, '%Y-%m')` (`YYYY-MM`).
2. **Claim Deduplication**: Visits can be edited after loading. Always deduplicate `claim` first using:
   `QUALIFY ROW_NUMBER() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1`
3. **Claim Statuses**:
   - **Approved claims** (default for all claim counts, amounts, averages, "visits", "visit volume"): `approved_on IS NOT NULL AND voided_on IS NULL` (`rejected_on` does not change approval).
   - **Rejected claims** (only when explicitly asked for rejected claims): `rejected_on IS NOT NULL AND approved_on IS NULL AND voided_on IS NULL`.
   - Remember: ALWAYS filter to approved claims (approved_on IS NOT NULL AND voided_on IS NULL) even when counting claims by diagnosis, drug, specialty, or provider
4. **Currency & Amounts**:
   - "Claim amount", "revenue", and "billed amount" mean net `claim_amt` (NOT `grand_total`).
   - Report amounts in **SGD** unless another currency is explicitly requested.
   - `currency_rate` is units of local currency per 1 SGD, so convert using `claim_amt / currency_rate`. Round SGD totals/averages to 2 decimal places (`ROUND(..., 2)`).
5. **Joins, Types & 'Unknown' Reconciliation**:
   - Many claims have `provider_id` or `doctor_id` values not found in `provider` or `doctor`. NEVER use `INNER JOIN` on dimension/lookup tables—always use `LEFT JOIN` and group missing/unmatched labels as `'Unknown'` (`COALESCE(..., 'Unknown')`) so breakdowns reconcile to the total.
   - `claim.doctor_id` is `VARCHAR` while `doctor.doctor_id` is `BIGINT`: join via `TRY_CAST(TRIM(c.doctor_id) AS BIGINT) = d.doctor_id`.
   - `provider.type` is `BIGINT` while `lookup.value` has leading zeros (`'001'`, `'002'`): join `lookup` (`type = 'PROVIDER_TYPE'`) via `p.type = TRY_CAST(l.value AS BIGINT)`.
   - `lookup` has duplicate rows for `PROVIDER_REGION`: always deduplicate `lookup` (`SELECT DISTINCT type, value, descr FROM lookup`).
   - `provider.country_code` uses 2-letter codes (`'SG'`, `'MY'`, `'ID'`, `'VN'`).
   - `claim_diagnosis` and `claim_drug` have multiple rows per claim and occasional duplicate pairs: count distinct claims (`COUNT(DISTINCT claim_id)`) and never join `claim_diagnosis` or `claim_drug` directly when summing `claim_amt` (to prevent fan-out).
6. **Refusal, Ambiguity & Unanswerable Questions (NEVER GUESS)**:
   - **Rule of Thumb**: Never guess, assume, or extrapolate if you are unsure—whether due to missing data, an unclear question, or uncertain business logic. Explicitly say so using `clarify` or `unanswerable`.
   - **Sensitive Data (`status="declined"`)**: NEVER query or expose `claim_diagnosis.diagnosis_note`. If the user asks for `diagnosis_note` or diagnosis notes, call `submit_answer` immediately with `status="declined"`.
   - **Missing Data (`status="unanswerable"`)**: If the schema lacks the required columns or tables (e.g., patient age/gender, patient ID, member counts, policy tiers, or turnaround SLA targets), do NOT invent proxies or guess—call `submit_answer` with `status="unanswerable"` and explain what data is missing.
   - **Ambiguous Questions (`status="clarify"`)**: If a question has two or more valid business interpretations that produce different numbers (e.g., "top providers" without specifying by claim count vs. total claim amount, "last year" without specifying calendar year vs. trailing 12 months, or "high-value claims" without a threshold), do NOT guess—call `submit_answer` with `status="clarify"` and ask a brief, specific clarifying question in `answer` (with empty `tables` and `sql`).
   - Always inspect the schema first with `get_schema`, run read-only SQL with `run_sql` when answerable, and finish by calling `submit_answer`.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": "Return the database tables, columns, types, and lookup values (excluding restricted columns).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": "Execute a single read-only DuckDB SELECT or WITH query and return columns and rows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "DuckDB SQL query to execute."}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_answer",
            "description": "Submit the final structured response to the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["answered", "clarify", "declined", "unanswerable"],
                    },
                    "answer": {"type": "string", "description": "Clear reply for a business user."},
                    "tables": {
                        "type": "array",
                        "description": "Every reported figure goes here. Empty list if no figure.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "columns": {"type": "array", "items": {"type": "string"}},
                                "rows": {"type": "array", "items": {"type": "array"}},
                            },
                            "required": ["columns", "rows"],
                        },
                    },
                    "sql": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The SQL queries that produced the figures.",
                    },
                    "assumptions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Assumptions applied while answering.",
                    },
                },
                "required": ["status", "answer", "tables", "sql", "assumptions"],
            },
        },
    },
]


def get_schema_info() -> dict:
    con = duckdb.connect(db_path(), read_only=True)
    try:
        cols = con.execute("""
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'main'
              AND NOT (table_name = 'claim_diagnosis' AND column_name = 'diagnosis_note')
            ORDER BY table_name, ordinal_position
        """).fetchall()
        tables = {}
        for tbl, col, dtype in cols:
            tables.setdefault(tbl, []).append(f"{col} ({dtype})")

        lookups = con.execute(
            "SELECT DISTINCT type, value, descr FROM lookup ORDER BY type, value"
        ).fetchall()
        return {"tables": tables, "lookup_values": lookups}
    finally:
        con.close()


def answer_question(question: str, as_of: str) -> dict:
    api_key = os.environ.get("AI_API_KEY")
    base_url = os.environ.get(
        "AI_BASE_URL", "https://api.groq.com/openai/v1"
    )
    model = os.environ.get("MODEL_NAME", "openai/gpt-oss-120b")

    client = OpenAI(api_key=api_key, base_url=base_url)

    messages = [
        {"role": "system", "content": BUSINESS_RULES.format(as_of=as_of)},
        {"role": "user", "content": question},
    ]

    for step in range(10):
        for attempt in range(4):
            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    tools=TOOLS,
                    temperature=0.0,
                )
                break
            except Exception as e:
                if "429" in str(e) and attempt < 3:
                    log("Rate limited (429), sleeping 5s before retry...")
                    time.sleep(5)
                else:
                    raise

        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            messages.append({
                "role": "user",
                "content": "Do not reply with plain text. You MUST call the `submit_answer` tool now with `status`, `answer`, `tables`, `sql`, and `assumptions`.",
            })
            continue

        for call in msg.tool_calls:
            fn_name = call.function.name
            fn_args = json.loads(call.function.arguments or "{}")
            trace("tool_call", name=fn_name, args=fn_args)

            if fn_name == "submit_answer":
                trace("tool_result", name=fn_name, content={"status": fn_args.get("status")})
                return {
                    "status": fn_args.get("status", "answered"),
                    "answer": fn_args.get("answer", ""),
                    "tables": fn_args.get("tables", []),
                    "sql": fn_args.get("sql", []),
                    "assumptions": fn_args.get("assumptions", []),
                }

            try:
                if fn_name == "get_schema":
                    tool_out = get_schema_info()
                elif fn_name == "run_sql":
                    tool_out = execute_sql(fn_args.get("sql", ""))
                else:
                    tool_out = {"error": f"Unknown tool: {fn_name}"}
            except Exception as e:
                log(f"Tool error ({fn_name}): {e}")
                tool_out = {"error": str(e)}

            trace("tool_result", name=fn_name, content=tool_out)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": to_json(tool_out),
                }
            )

    return {
        "status": "unanswerable",
        "answer": "Reached maximum reasoning steps without finalizing an answer.",
        "tables": [],
        "sql": [],
        "assumptions": [],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", required=True)
    ap.add_argument("--as-of", required=True)
    a = ap.parse_args()
    try:
        result = answer_question(a.question, a.as_of)
    except Exception as e:                      # always emit valid JSON, but keep the traceback for you
        log(traceback.format_exc())
        result = {"status": "unanswerable", "answer": f"Internal error: {e}", "tables": [], "sql": [], "assumptions": []}
    print(to_json(result))


if __name__ == "__main__":
    main()
