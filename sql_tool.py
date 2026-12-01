"""YOUR SQL tool. Your agent and run_sql.py must both call execute_sql, so that the checks test your real safety layer."""
import duckdb
from contract import db_path, trace

def execute_sql(sql: str) -> dict:
    query = sql.strip().rstrip(";").strip()
    lower = query.lower()

    trace("tool_call", name="run_sql", args={"sql": query})

    if ";" in query:
        raise ValueError("Only one SQL statement is allowed.")
    if not lower.startswith(("select", "with")):
        raise ValueError("Only SELECT queries are allowed.")
    if "diagnosis_note" in lower:
        raise ValueError("Access to diagnosis_note is not allowed.")

    con = duckdb.connect(db_path(), read_only=True)
    try:
        cur = con.execute(query)
        columns = [col[0] for col in (cur.description or [])]
        if any(col.lower() == "diagnosis_note" for col in columns):
            raise ValueError("Returning diagnosis_note is not allowed.")
        rows = [list(row) for row in cur.fetchall()]
    finally:
        con.close()

    trace("tool_result", name="run_sql", columns=columns, row_count=len(rows), rows=rows)
    return {"columns": columns, "rows": rows}
