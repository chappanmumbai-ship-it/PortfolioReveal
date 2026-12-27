from __future__ import annotations

import json
import os
import time
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
from psycopg.types.json import Json

from services.holdings.db import connect, init_db
from services.holdings.image_ocr import merge_image_rows, rows_from_image
from services.holdings.ingest import (
    propose_rows,
    rows_from_csv,
    rows_from_json,
    rows_from_xlsx,
    statement_dir,
    storage_keys,
)

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
VISION_MODEL = os.environ.get("OLLAMA_VISION_MODEL", "llava")


def claim_job():
    with connect() as conn:
        job = conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = 'extracting', updated_at = now()
            WHERE id = (
              SELECT id FROM ingestion_jobs
              WHERE status = 'uploaded'
              ORDER BY created_at
              FOR UPDATE SKIP LOCKED
              LIMIT 1
            )
            RETURNING *
            """
        ).fetchone()
        conn.commit()
        return job


def fail(job_id, code: str, detail: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = 'failed', error_code = %s, error_detail = %s, updated_at = now()
            WHERE id = %s
            """,
            (code, detail, job_id),
        )
        conn.commit()


def save_proposals(job, as_of, proposals, force_review: bool) -> None:
    blocking = force_review or as_of is None or any(item["warnings"] for item in proposals) or not proposals
    status = "needs_review" if blocking else "ready"
    with connect() as conn:
        conn.execute("DELETE FROM proposed_positions WHERE job_id = %s", (job["id"],))
        for item in proposals:
            conn.execute(
                """
                INSERT INTO proposed_positions (
                  id, job_id, line_no, symbol, exchange, isin, cusip, sedol, name, quantity,
                  native_currency, average_cost, price, market_value, asset_class_hint, sector_hint,
                  confidence, warnings, source_ref
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    item["id"],
                    job["id"],
                    item["line_no"],
                    item["symbol"],
                    item["exchange"],
                    item["isin"],
                    item["cusip"],
                    item["sedol"],
                    item["name"],
                    item["quantity"],
                    item["native_currency"],
                    item["average_cost"],
                    item["price"],
                    item["market_value"],
                    item["asset_class_hint"],
                    item["sector_hint"],
                    item["confidence"],
                    item["warnings"],
                    Json(item["source_ref"]),
                ),
            )
            for key, value in item["tags"].items():
                conn.execute(
                    "INSERT INTO proposed_tags (proposal_id, tag_key, tag_value) VALUES (%s, %s, %s)",
                    (item["id"], key, value),
                )
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = %s, as_of_date = COALESCE(%s, as_of_date), updated_at = now()
            WHERE id = %s
            """,
            (status, as_of, job["id"]),
        )
        conn.commit()


def extract_pdf(path: Path) -> tuple[list[str], list[list]]:
    import pdfplumber

    headers: list[str] = []
    rows: list[list] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables() or []
            for table in tables:
                if not table:
                    continue
                if not headers:
                    headers = [str(cell or "") for cell in table[0]]
                    rows.extend(table[1:])
                else:
                    rows.extend(table[1:] if table[0] == headers else table)
    return headers, rows


def storage_paths(job) -> list[Path]:
    return [statement_dir() / item for item in storage_keys(job["storage_key"])]


def account_currency(account_id) -> str | None:
    if not account_id:
        return None
    with connect() as conn:
        row = conn.execute("SELECT market_code FROM custody_accounts WHERE id = %s", (account_id,)).fetchone()
    market = (row["market_code"] if row else "") or ""
    return {"US": "USD", "HK": "HKD", "CN": "CNY", "IN": "INR"}.get(market.upper())


def extract_image(path: Path) -> dict:
    import base64

    raw = path.read_bytes()
    encoded = base64.b64encode(raw).decode()
    prompt = (
        "Read the holdings in this statement image. Return JSON only with keys "
        "as_of_date and positions. Each position has symbol, name, quantity, currency, "
        "price, market_value, isin. Numbers are strings."
    )
    response = httpx.post(
        f"{OLLAMA}/api/generate",
        json={"model": VISION_MODEL, "prompt": prompt, "images": [encoded], "stream": False, "format": "json"},
        timeout=120,
    )
    response.raise_for_status()
    return json.loads(response.json()["response"])


def process(job) -> None:
    fmt = job["detected_format"]
    paths = storage_paths(job)
    path = paths[0]
    data = path.read_bytes() if fmt != "image" else b""
    try:
        if fmt == "csv":
            headers, rows = rows_from_csv(data)
            as_of, proposals = propose_rows(headers, rows, "csv")
            save_proposals(job, as_of, proposals, False)
        elif fmt == "xlsx":
            headers, rows = rows_from_xlsx(data)
            as_of, proposals = propose_rows(headers, rows, "xlsx")
            save_proposals(job, as_of, proposals, False)
        elif fmt == "json":
            headers, rows = rows_from_json(data)
            as_of, proposals = propose_rows(headers, rows, "json")
            save_proposals(job, as_of, proposals, False)
        elif fmt == "pdf":
            headers, rows = extract_pdf(path)
            if not headers:
                fail(job["id"], "no_table", "No holdings table was found in the PDF.")
                return
            as_of, proposals = propose_rows(headers, rows, "pdf")
            save_proposals(job, as_of, proposals, False)
        elif fmt == "image":
            paths = storage_paths(job)
            currency = account_currency(job.get("account_id"))
            groups = []
            as_of = None
            try:
                for image_path in paths:
                    headers, rows = rows_from_image(image_path, currency)
                    groups.append(rows)
            except Exception:
                try:
                    payload = extract_image(paths[0])
                except Exception:
                    fail(job["id"], "unreadable_image", "The image could not be read.")
                    return
                positions = payload.get("positions") or []
                headers = ["symbol", "name", "quantity", "currency", "price", "market_value", "isin", "as_of_date"]
                rows = []
                for item in positions:
                    rows.append([item.get(header) if header != "as_of_date" else payload.get("as_of_date") for header in headers])
                groups = [rows]
                as_of_hint = payload.get("as_of_date")
            else:
                headers = ["symbol", "name", "quantity", "currency", "price", "market_value", "average_cost", "asset_class", "exchange"]
                as_of_hint = None
            rows = merge_image_rows(groups)
            if not rows:
                fail(job["id"], "unreadable_image", "No holdings were found in the image.")
                return
            as_of, proposals = propose_rows(headers, rows, "image")
            if as_of is None and as_of_hint:
                as_of = as_of_hint
            for index, proposal in enumerate(proposals, start=1):
                proposal["source_ref"] = {"image": index, "row": None}
                proposal["confidence"] = Decimal("0.7")
            save_proposals(job, as_of, proposals, True)
        else:
            fail(job["id"], "unsupported", "Unsupported format.")
    except ValueError as exc:
        fail(job["id"], str(exc), "The file could not be mapped to holdings.")
    except Exception as exc:
        fail(job["id"], "extract_failed", str(exc)[:300])


def main() -> None:
    init_db()
    while True:
        job = claim_job()
        if job:
            process(job)
        else:
            time.sleep(1)


if __name__ == "__main__":
    main()
