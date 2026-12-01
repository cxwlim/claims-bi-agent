
# Claims BI Agent — Design & Evaluation

## 1. Architecture & Tool Design

The agent is implemented as a deterministic tool-calling loop (`run_agent.py`) backed by DuckDB (`run_sql.py`) and an OpenAI-compatible chat completions client (`temperature=0.0`). Keeping the architecture to a single loop with three focused tools makes behavior transparent, auditable, and easy to debug:

1. **`get_schema`**: Queries `information_schema.columns` and `SELECT DISTINCT type, value, descr FROM lookup` on a read-only DuckDB connection, explicitly excluding `claim_diagnosis.diagnosis_note` so restricted columns are never surfaced to the model.
2. **`run_sql`**: Delegates directly to `execute_sql()` in `run_sql.py`—the exact same function invoked by the `<sql_cmd>` CLI contract—ensuring identical validation and read-only enforcement for both the standalone CLI and the agent.
3. **`submit_answer`**: Enforces the structured JSON output contract (`status`, `answer`, `tables`, `sql`, `assumptions`) and terminates the loop cleanly. If the model outputs prose without invoking a tool, the loop nudges it once to call `submit_answer` so structured tables are never omitted.

All tool calls and tool results are appended as JSON lines to `TRACE_FILE` when configured.

## 2. Preventing Wrong-But-Plausible Answers

Every business rule in the system prompt targets a specific **wrong-but-plausible failure mode** uncovered while profiling `claims.duckdb`:

- **Edit deduplication (`loaded_at`)**: `claim` contains 82,549 rows across 60,000 distinct `claim_id` values due to post-load edits (including claims approved or rejected initially and updated in a later load). Deduplicating `claim` in a CTE first (`ROW_NUMBER() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1`) before status/date filtering prevents double-counting or counting voided edits.
- **Reference date & future visits**: Anchoring relative windows ("last month", "last quarter", "last 12 months") to `--as-of` (never `CURRENT_DATE`) and filtering `visit_date <= --as-of` prevents clock drift and excludes 506 future-dated rows (up to `2099-12-21`). Monthly columns use `YYYY-MM`.
- **Approval vs. rejection logic**: Approved claims require `approved_on IS NOT NULL AND voided_on IS NULL` (`rejected_on` does not override approval). Rejected claims require `rejected_on IS NOT NULL AND approved_on IS NULL AND voided_on IS NULL`.
- **Currency normalization & net amounts**: Defaulting to net `claim_amt` (excluding taxes/fees in `grand_total`) converted via `claim_amt / currency_rate` (`SGD=1.0`, `MYR=3.3`, `IDR=11500.0`) prevents summing mixed currencies as if they were SGD.
- **Dirty joins & reconciliation (`Unknown`)**: 22,388 deduplicated claims (~37%) reference `provider_id` or `doctor_id` values absent from `provider` or `doctor`. Using `LEFT JOIN` with `COALESCE(..., 'Unknown')` prevents silently dropping ~37% of claims. `claim.doctor_id` (`VARCHAR`) is cast via `TRY_CAST(TRIM(...) AS BIGINT)`, `provider.type` (`BIGINT`) matches zero-padded `lookup.value` (`'001'`) via `TRY_CAST`, `lookup` is deduplicated, and many-to-many tables (`claim_diagnosis`, `claim_drug`) use `COUNT(DISTINCT claim_id)` to prevent fan-out.
- **Refusal & ambiguity handling**: Requests for `diagnosis_note` return `status="declined"`; requests for unavailable attributes (e.g., patient age/gender, SLA targets) return `status="unanswerable"`; underspecified questions return `status="clarify"` rather than guessing.

## 3. Safety & Privacy Guard (`run_sql.py`)

Both `run_sql.py` and the agent's `run_sql` tool enforce defense-in-depth:

1. **Single read-only statement check**: Rejects empty inputs, multi-statement strings (`;`), and queries not starting with `SELECT` or `WITH`.
2. **Engine-level read-only connection**: Connects via `duckdb.connect(db_path(), read_only=True)` so write/DDL queries are rejected by DuckDB itself.
3. **Pre- and post-execution column blocking**: Rejects SQL text referencing `diagnosis_note` and inspects `cur.description` before returning rows so `SELECT * FROM claim_diagnosis` is blocked before data leaves the function.

## 4. Evaluation & Trade-offs

`eval.py` evaluates 6 representative questions (`Q1`, `Q2`, `Q5`, `Q6`, `Q9`, `Q10`) covering monthly windows, 12-month SGD conversion, zero-padded lookups, many-to-many diagnosis deduplication, quarterly rejection logic, and `diagnosis_note` refusal, writing `eval_summary.json` (**5/6 passed**):

- **What passed (Q1, Q2, Q5, Q6, Q10)**: Exact matches on last-month approved count (`1,775`), 12-month SGD totals by month, provider counts by type, top 10 diagnoses by distinct approved claim count, and refusing `diagnosis_note` with `status="declined"`.
- **Why Q9 failed (`1,430` vs. `700`)**: The model placed `WHERE rejected_on IS NOT NULL AND approved_on IS NULL AND voided_on IS NULL` in the same query block as `QUALIFY ROW_NUMBER()...`. Because SQL executes `WHERE` before `QUALIFY`, claims rejected initially and approved in a later load had their later approved row filtered out first, leaving their earlier rejected row counted.
- **Broader exploratory findings**: Testing additional sample prompts also surfaced unnormalized duplicate provider names in `provider` (e.g., `"Harbour Family Clinic 1"` vs. `"harbour family clinic 1."`) and metric ambiguity around `"claim volume"` (claim count vs. SGD dollar total), which could be improved via entity normalization and stricter `clarify` triggers.

**What I would improve with another week / in production:**

- **Database-enforced views**: Expose pre-deduplicated and column-restricted read-only views (`v_latest_claims` deduplicated by `loaded_at`, and `v_claim_diagnosis` omitting `diagnosis_note`) so the LLM cannot filter prior to `ROW_NUMBER()` or access restricted columns.
- **Result size & query time caps**: Wrap or rewrite queries via AST parsing (`sqlglot`) to enforce a hard row cap (e.g., `LIMIT 1000`, warning when truncated) so unbounded `SELECT *` queries cannot blow up LLM context or memory, and execute DuckDB queries inside a worker thread with a timer calling `con.interrupt()` after a strict deadline (e.g., 10 seconds) to abort runaway joins.
- **Grounded submission check**: Require at least one successful `run_sql` execution in code before accepting `submit_answer(status="answered")`.

## Models and AI Usage

- **Runtime model selection**: I initially prototyped with `gemini-2.5-flash` (strong tool-calling compliance, but constrained by tight free-tier daily/per-minute quotas during multi-turn evaluation) and switched to **`openai/gpt-oss-120b`** via Groq's OpenAI-compatible endpoint (`temperature=0.0`). It generates accurate DuckDB SQL (`QUALIFY`, `TRY_CAST`, `DATE_TRUNC`) while offering low latency and generous rate limits; configuring the client via generic `AI_API_KEY`, `AI_BASE_URL`, and `MODEL_NAME` environment variables keeps the submission portable across any OpenAI-compatible provider.
- **AI coding assistant usage**: I used an AI coding assistant to scaffold the tool-calling loop, CLI JSON plumbing, and evaluation harness after manually profiling `claims.duckdb` to identify the edit history duplicates, orphan foreign keys, lookup formatting, and date anomalies. All code, SQL queries, and failure analyses were verified via `check_contract.py` and `eval.py`.
