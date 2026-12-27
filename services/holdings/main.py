from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from psycopg.types.json import Json
from pydantic import BaseModel

from packages.kernel.money import decimal_string
from services.holdings import auth
from services.holdings.db import connect, init_db
from services.holdings.ingest import detect_format, holding_key, statement_dir, storage_keys

app = FastAPI(title="Aavishkar Holdings")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:3000", "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup() -> None:
    init_db()


class AuthBody(BaseModel):
    email: str
    password: str
    organisation_name: str = "Personal"


class PortfolioBody(BaseModel):
    name: str
    base_currency: str
    kind: str


class AccountBody(BaseModel):
    label: str
    broker_name: str = ""
    market_code: str
    account_mask: str = ""


class MemberBody(BaseModel):
    child_id: str
    member_weight: str = "1"


class TagBody(BaseModel):
    holding_key: str
    tags: dict[str, str | None]


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def portfolio_for(conn, organisation_id: str, portfolio_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM portfolios WHERE id = %s AND organisation_id = %s",
        (portfolio_id, organisation_id),
    ).fetchone()
    if not row:
        raise error(404, "not_found", "Portfolio not found.")
    return row


@app.post("/v1/auth/register")
def register(body: AuthBody):
    return auth.register(body.email, body.password, body.organisation_name)


@app.post("/v1/auth/login")
def login(body: AuthBody):
    return auth.login(body.email, body.password)


@app.post("/v1/portfolios")
def create_portfolio(body: PortfolioBody, user: dict = Depends(auth.current_user)):
    if body.kind not in {"leaf", "tree"}:
        raise error(400, "invalid", "kind must be leaf or tree.")
    currency = body.base_currency.strip().upper()
    portfolio_id = uuid.uuid4()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO portfolios (id, organisation_id, name, kind, base_currency)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (portfolio_id, user["organisation_id"], body.name.strip(), body.kind, currency),
        )
        conn.commit()
    return {"id": str(portfolio_id), "name": body.name, "kind": body.kind, "base_currency": currency}


@app.get("/v1/portfolios")
def list_portfolios(user: dict = Depends(auth.current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, kind, base_currency FROM portfolios WHERE organisation_id = %s ORDER BY created_at",
            (user["organisation_id"],),
        ).fetchall()
    return {"portfolios": [{**row, "id": str(row["id"])} for row in rows]}


@app.post("/v1/portfolios/{portfolio_id}/accounts")
def create_account(portfolio_id: str, body: AccountBody, user: dict = Depends(auth.current_user)):
    account_id = uuid.uuid4()
    mask = "".join(ch for ch in body.account_mask if ch.isalnum())[-4:]
    with connect() as conn:
        portfolio = portfolio_for(conn, user["organisation_id"], portfolio_id)
        if portfolio["kind"] != "leaf":
            raise error(422, "not_leaf", "Accounts belong on a leaf portfolio.")
        conn.execute(
            """
            INSERT INTO custody_accounts (id, portfolio_id, label, broker_name, market_code, account_mask)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (account_id, portfolio_id, body.label, body.broker_name, body.market_code.upper(), mask),
        )
        conn.commit()
    return {"id": str(account_id), "label": body.label, "market_code": body.market_code.upper()}


@app.get("/v1/portfolios/{portfolio_id}/accounts")
def list_accounts(portfolio_id: str, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        portfolio_for(conn, user["organisation_id"], portfolio_id)
        rows = conn.execute(
            "SELECT id, label, broker_name, market_code, account_mask FROM custody_accounts WHERE portfolio_id = %s",
            (portfolio_id,),
        ).fetchall()
    return {"accounts": [{**row, "id": str(row["id"])} for row in rows]}


def _would_cycle(conn, parent_id: str, child_id: str) -> bool:
    stack = [child_id]
    seen = set()
    while stack:
        current = stack.pop()
        if current == parent_id:
            return True
        if current in seen:
            continue
        seen.add(current)
        children = conn.execute("SELECT child_id FROM portfolio_members WHERE parent_id = %s", (current,)).fetchall()
        stack.extend(str(row["child_id"]) for row in children)
    return False


@app.post("/v1/portfolios/{portfolio_id}/members")
def add_member(portfolio_id: str, body: MemberBody, user: dict = Depends(auth.current_user)):
    weight = Decimal(body.member_weight)
    if weight <= 0 or weight > 1:
        raise error(422, "bad_weight", "member_weight must be greater than 0 and at most 1.")
    with connect() as conn:
        parent = portfolio_for(conn, user["organisation_id"], portfolio_id)
        child = portfolio_for(conn, user["organisation_id"], body.child_id)
        if parent["kind"] != "tree":
            raise error(422, "not_tree", "Only a tree can have members.")
        if _would_cycle(conn, portfolio_id, str(child["id"])):
            raise error(409, "cycle", "That member would create a cycle.")
        conn.execute(
            """
            INSERT INTO portfolio_members (parent_id, child_id, member_weight)
            VALUES (%s, %s, %s)
            ON CONFLICT (parent_id, child_id) DO UPDATE SET member_weight = EXCLUDED.member_weight
            """,
            (portfolio_id, body.child_id, weight),
        )
        conn.commit()
    return {"parent_id": portfolio_id, "child_id": body.child_id, "member_weight": decimal_string(weight)}


def _latest_versions(conn, portfolio_id: str) -> list[dict]:
    portfolio = conn.execute("SELECT * FROM portfolios WHERE id = %s", (portfolio_id,)).fetchone()
    leaves: list[tuple[str, Decimal]] = []

    def walk(node_id: str, weight: Decimal, depth: int) -> None:
        if depth > 5:
            raise error(422, "tree_too_deep", "Tree is deeper than 5.")
        node = conn.execute("SELECT kind FROM portfolios WHERE id = %s", (node_id,)).fetchone()
        if node["kind"] == "leaf":
            leaves.append((node_id, weight))
            return
        members = conn.execute(
            "SELECT child_id, member_weight FROM portfolio_members WHERE parent_id = %s",
            (node_id,),
        ).fetchall()
        for member in members:
            walk(str(member["child_id"]), weight * member["member_weight"], depth + 1)

    walk(portfolio_id, Decimal("1"), 0)
    seen_accounts: set[str] = set()
    chosen = []
    for leaf_id, weight in leaves:
        accounts = conn.execute("SELECT * FROM custody_accounts WHERE portfolio_id = %s", (leaf_id,)).fetchall()
        for account in accounts:
            account_id = str(account["id"])
            if account_id in seen_accounts:
                raise error(422, "duplicate_leaf", "The same account is reached twice in this tree.")
            seen_accounts.add(account_id)
            version = conn.execute(
                """
                SELECT * FROM position_versions
                WHERE account_id = %s AND is_latest
                ORDER BY as_of_date DESC
                LIMIT 1
                """,
                (account_id,),
            ).fetchone()
            if version:
                chosen.append({"account": account, "version": version, "leaf_id": leaf_id, "weight": weight})
    return chosen


def _positions_payload(conn, organisation_id: str, portfolio_id: str) -> dict:
    portfolio = portfolio_for(conn, organisation_id, portfolio_id)
    chosen = _latest_versions(conn, portfolio_id)
    dates = {item["version"]["as_of_date"] for item in chosen}
    positions = []
    versions = []
    for item in chosen:
        version = item["version"]
        account = item["account"]
        versions.append(
            {
                "version_id": str(version["id"]),
                "account_id": str(account["id"]),
                "as_of_date": version["as_of_date"].isoformat(),
                "version": version["version"],
                "loaded_at": version["loaded_at"].isoformat(),
            }
        )
        rows = conn.execute(
            "SELECT * FROM positions WHERE version_id = %s ORDER BY line_no",
            (version["id"],),
        ).fetchall()
        for row in rows:
            tags = {
                tag["tag_key"]: tag["tag_value"]
                for tag in conn.execute(
                    "SELECT tag_key, tag_value FROM position_tags WHERE position_id = %s",
                    (row["id"],),
                ).fetchall()
            }
            overlays = conn.execute(
                """
                SELECT tag_key, tag_value FROM holding_tag_overlays
                WHERE account_id = %s AND holding_key = %s
                """,
                (account["id"], row["holding_key"]),
            ).fetchall()
            for overlay in overlays:
                tags[overlay["tag_key"]] = overlay["tag_value"]
            weight = item["weight"]
            quantity = row["quantity"] * weight
            market_value = row["market_value"] * weight if row["market_value"] is not None else None
            positions.append(
                {
                    "holding_id": str(row["id"]),
                    "portfolio_id": portfolio_id,
                    "source_portfolio_id": item["leaf_id"],
                    "account_id": str(account["id"]),
                    "market_code": account["market_code"],
                    "version_id": str(version["id"]),
                    "version": version["version"],
                    "as_of_date": version["as_of_date"].isoformat(),
                    "loaded_at": version["loaded_at"].isoformat(),
                    "line_no": row["line_no"],
                    "identifiers": [
                        item
                        for item in [
                            {"type": "isin", "value": row["raw_isin"]} if row["raw_isin"] else None,
                            {"type": "cusip", "value": row["raw_cusip"]} if row["raw_cusip"] else None,
                            {"type": "sedol", "value": row["raw_sedol"]} if row["raw_sedol"] else None,
                            {"type": "ticker", "value": row["raw_symbol"], "mic": row["raw_exchange"]} if row["raw_symbol"] else None,
                        ]
                        if item
                    ],
                    "name": row["raw_name"],
                    "asset_class_hint": row["asset_class_hint"],
                    "sector_hint": row["sector_hint"],
                    "quantity": decimal_string(quantity),
                    "native_currency": row["native_currency"],
                    "price": decimal_string(row["price"]),
                    "market_value": decimal_string(market_value),
                    "average_cost": decimal_string(row["average_cost"]),
                    "member_weight": decimal_string(weight),
                    "resolution_status": row["resolution_status"],
                    "holding_key": row["holding_key"],
                    "tags": tags,
                    "source_ref": row["source_ref"],
                }
            )
    return {
        "portfolio_id": portfolio_id,
        "kind": portfolio["kind"],
        "base_currency": portfolio["base_currency"].strip(),
        "mixed_as_of": len(dates) > 1,
        "versions": versions,
        "positions": positions,
    }


@app.get("/v1/portfolios/{portfolio_id}/positions")
def positions(portfolio_id: str, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        return _positions_payload(conn, user["organisation_id"], portfolio_id)


@app.get("/v1/portfolios/{portfolio_id}/versions/{version_id}")
def version_detail(portfolio_id: str, version_id: str, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        portfolio_for(conn, user["organisation_id"], portfolio_id)
        version = conn.execute("SELECT * FROM position_versions WHERE id = %s", (version_id,)).fetchone()
        if not version:
            raise error(404, "not_found", "Version not found.")
        rows = conn.execute("SELECT * FROM positions WHERE version_id = %s ORDER BY line_no", (version_id,)).fetchall()
    return {
        "version_id": version_id,
        "version": version["version"],
        "as_of_date": version["as_of_date"].isoformat(),
        "loaded_at": version["loaded_at"].isoformat(),
        "is_latest": version["is_latest"],
        "positions": [
            {
                "name": row["raw_name"],
                "quantity": decimal_string(row["quantity"]),
                "market_value": decimal_string(row["market_value"]),
                "native_currency": row["native_currency"],
            }
            for row in rows
        ],
    }


@app.put("/v1/accounts/{account_id}/tags")
def set_tags(account_id: str, body: TagBody, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        account = conn.execute(
            """
            SELECT a.id FROM custody_accounts a
            JOIN portfolios p ON p.id = a.portfolio_id
            WHERE a.id = %s AND p.organisation_id = %s
            """,
            (account_id, user["organisation_id"]),
        ).fetchone()
        if not account:
            raise error(404, "not_found", "Account not found.")
        for key, value in body.tags.items():
            tag_key = key.strip().lower()
            if value is None:
                conn.execute(
                    "DELETE FROM holding_tag_overlays WHERE account_id = %s AND holding_key = %s AND tag_key = %s",
                    (account_id, body.holding_key, tag_key),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO holding_tag_overlays
                      (id, organisation_id, account_id, holding_key, tag_key, tag_value, updated_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (account_id, holding_key, tag_key)
                    DO UPDATE SET tag_value = EXCLUDED.tag_value, updated_at = now(), updated_by = EXCLUDED.updated_by
                    """,
                    (uuid.uuid4(), user["organisation_id"], account_id, body.holding_key, tag_key, value, user["user_id"]),
                )
        conn.commit()
    return {"account_id": account_id, "holding_key": body.holding_key}


@app.post("/v1/ingestions")
async def upload(
    portfolio_id: str = Form(),
    account_id: str | None = Form(default=None),
    file: UploadFile | None = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    user: dict = Depends(auth.current_user),
):
    uploads = [item for item in ([file] if file else []) + (files or []) if item is not None]
    if not uploads:
        raise error(422, "file_required", "Choose a holdings file.")
    job_id = uuid.uuid4()
    stored = []
    total = 0
    detected = None
    for index, item in enumerate(uploads, start=1):
        data = await item.read()
        total += len(data)
        if total > 25 * 1024 * 1024:
            raise error(413, "too_large", "Files are larger than 25 MB.")
        try:
            item_format = detect_format(item.filename or "upload", item.content_type or "")
        except ValueError:
            raise error(415, "unsupported", "Use CSV, XLSX, JSON, PDF, or an image.")
        if detected is None:
            detected = item_format
        elif item_format != "image" or detected != "image":
            raise error(415, "unsupported", "Upload one statement file, or several images of the same account.")
        storage_key = f"{job_id}_{index}_{item.filename}"
        (statement_dir() / storage_key).write_bytes(data)
        stored.append(storage_key)
    filename = uploads[0].filename if len(uploads) == 1 else f"{len(uploads)} images"
    storage_key = stored[0] if len(stored) == 1 else json.dumps(stored)
    with connect() as conn:
        portfolio = portfolio_for(conn, user["organisation_id"], portfolio_id)
        if portfolio["kind"] != "leaf":
            raise error(422, "not_leaf", "Upload holdings to a leaf portfolio.")
        conn.execute(
            """
            INSERT INTO ingestion_jobs
              (id, organisation_id, portfolio_id, account_id, status, filename, media_type, storage_key, detected_format)
            VALUES (%s, %s, %s, %s, 'uploaded', %s, %s, %s, %s)
            """,
            (
                job_id,
                user["organisation_id"],
                portfolio_id,
                account_id,
                filename,
                uploads[0].content_type or "",
                storage_key,
                detected,
            ),
        )
        conn.commit()
    return {"id": str(job_id), "status": "uploaded", "detected_format": detected}


@app.post("/v1/ingestions/{job_id}/images")
async def add_images(
    job_id: str,
    files: list[UploadFile] = File(),
    user: dict = Depends(auth.current_user),
):
    if not files:
        raise error(422, "file_required", "Choose another holdings image.")
    with connect() as conn:
        job = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE id = %s AND organisation_id = %s",
            (job_id, user["organisation_id"]),
        ).fetchone()
        if not job:
            raise error(404, "not_found", "Ingestion not found.")
        if job["detected_format"] != "image":
            raise error(422, "not_image", "Only an image load can take more pages.")
        if job["status"] not in {"needs_review", "ready", "failed"}:
            raise error(409, "not_ready", "Wait for the current images to finish reading.")
        stored = storage_keys(job["storage_key"])
        total = sum((statement_dir() / key).stat().st_size for key in stored)
        for item in files:
            data = await item.read()
            total += len(data)
            if total > 25 * 1024 * 1024:
                raise error(413, "too_large", "Files are larger than 25 MB.")
            try:
                item_format = detect_format(item.filename or "upload", item.content_type or "")
            except ValueError:
                raise error(415, "unsupported", "Use an image for another statement page.")
            if item_format != "image":
                raise error(415, "unsupported", "Use an image for another statement page.")
            storage_key = f"{job_id}_{len(stored) + 1}_{item.filename}"
            (statement_dir() / storage_key).write_bytes(data)
            stored.append(storage_key)
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = 'uploaded', filename = %s, storage_key = %s, error_code = NULL, error_detail = NULL, updated_at = now()
            WHERE id = %s
            """,
            (f"{len(stored)} images", json.dumps(stored), job_id),
        )
        conn.commit()
    return {"id": job_id, "status": "uploaded", "image_count": len(stored)}


@app.get("/v1/ingestions/{job_id}")
def job_status(job_id: str, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        job = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE id = %s AND organisation_id = %s",
            (job_id, user["organisation_id"]),
        ).fetchone()
    if not job:
        raise error(404, "not_found", "Ingestion not found.")
    return {
        "id": job_id,
        "status": job["status"],
        "detected_format": job["detected_format"],
        "as_of_date": job["as_of_date"].isoformat() if job["as_of_date"] else None,
        "account_id": str(job["account_id"]) if job["account_id"] else None,
        "error_code": job["error_code"],
        "error_detail": job["error_detail"],
    }


@app.get("/v1/ingestions/{job_id}/proposals")
def proposals(job_id: str, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        job = conn.execute(
            "SELECT id FROM ingestion_jobs WHERE id = %s AND organisation_id = %s",
            (job_id, user["organisation_id"]),
        ).fetchone()
        if not job:
            raise error(404, "not_found", "Ingestion not found.")
        rows = conn.execute(
            "SELECT * FROM proposed_positions WHERE job_id = %s ORDER BY line_no",
            (job_id,),
        ).fetchall()
        result = []
        for row in rows:
            tags = {
                tag["tag_key"]: tag["tag_value"]
                for tag in conn.execute(
                    "SELECT tag_key, tag_value FROM proposed_tags WHERE proposal_id = %s",
                    (row["id"],),
                ).fetchall()
            }
            result.append(
                {
                    "id": str(row["id"]),
                    "line_no": row["line_no"],
                    "symbol": row["symbol"],
                    "name": row["name"],
                    "quantity": decimal_string(row["quantity"]),
                    "native_currency": row["native_currency"],
                    "market_value": decimal_string(row["market_value"]),
                    "price": decimal_string(row["price"]),
                    "warnings": row["warnings"],
                    "tags": tags,
                }
            )
    return {"proposals": result}


class CommitBody(BaseModel):
    account_id: str | None = None
    as_of_date: str | None = None


@app.post("/v1/ingestions/{job_id}/commit")
def commit(job_id: str, body: CommitBody, user: dict = Depends(auth.current_user)):
    with connect() as conn:
        job = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE id = %s AND organisation_id = %s FOR UPDATE",
            (job_id, user["organisation_id"]),
        ).fetchone()
        if not job:
            raise error(404, "not_found", "Ingestion not found.")
        if job["status"] not in {"ready", "needs_review"}:
            raise error(409, "not_ready", "This file is not ready to commit.")
        account_id = body.account_id or (str(job["account_id"]) if job["account_id"] else None)
        if not account_id:
            raise error(422, "account_required", "Choose an account before commit.")
        as_of = job["as_of_date"]
        if body.as_of_date:
            as_of = date.fromisoformat(body.as_of_date)
        if not as_of:
            raise error(422, "as_of_required", "Set the statement date before commit.")
        proposals = conn.execute(
            "SELECT * FROM proposed_positions WHERE job_id = %s ORDER BY line_no",
            (job_id,),
        ).fetchall()
        if not proposals:
            raise error(422, "empty", "There are no holdings to commit.")
        for proposal in proposals:
            if proposal["quantity"] is None or proposal["native_currency"] is None:
                raise error(422, "needs_review", "A row is missing quantity or currency.")
            if proposal["market_value"] is None and proposal["price"] is None:
                raise error(422, "needs_review", "A row is missing market value and price.")
        previous = conn.execute(
            """
            SELECT COALESCE(MAX(version), 0) AS version
            FROM position_versions WHERE account_id = %s AND as_of_date = %s
            """,
            (account_id, as_of),
        ).fetchone()
        version_no = previous["version"] + 1
        conn.execute(
            """
            UPDATE position_versions SET is_latest = false
            WHERE account_id = %s AND as_of_date = %s AND is_latest
            """,
            (account_id, as_of),
        )
        version_id = uuid.uuid4()
        conn.execute(
            """
            INSERT INTO position_versions
              (id, account_id, as_of_date, version, ingestion_job_id, is_latest, created_by)
            VALUES (%s, %s, %s, %s, %s, true, %s)
            """,
            (version_id, account_id, as_of, version_no, job_id, user["user_id"]),
        )
        for proposal in proposals:
            position_id = uuid.uuid4()
            key = holding_key(proposal)
            conn.execute(
                """
                INSERT INTO positions (
                  id, version_id, line_no, raw_symbol, raw_exchange, raw_isin, raw_cusip, raw_sedol, raw_name,
                  quantity, native_currency, average_cost, price, market_value, asset_class_hint, sector_hint,
                  resolution_status, holding_key, source_ref
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    position_id,
                    version_id,
                    proposal["line_no"],
                    proposal["symbol"],
                    proposal["exchange"],
                    proposal["isin"],
                    proposal["cusip"],
                    proposal["sedol"],
                    proposal["name"],
                    proposal["quantity"],
                    proposal["native_currency"],
                    proposal["average_cost"],
                    proposal["price"],
                    proposal["market_value"],
                    proposal["asset_class_hint"],
                    proposal["sector_hint"],
                    "unresolved",
                    key,
                    Json(proposal["source_ref"] or {}),
                ),
            )
            tags = conn.execute("SELECT tag_key, tag_value FROM proposed_tags WHERE proposal_id = %s", (proposal["id"],)).fetchall()
            for tag in tags:
                conn.execute(
                    "INSERT INTO position_tags (position_id, tag_key, tag_value) VALUES (%s, %s, %s)",
                    (position_id, tag["tag_key"], tag["tag_value"]),
                )
        conn.execute(
            "UPDATE ingestion_jobs SET status = 'committed', account_id = %s, as_of_date = %s, updated_at = now() WHERE id = %s",
            (account_id, as_of, job_id),
        )
        loaded = conn.execute("SELECT loaded_at FROM position_versions WHERE id = %s", (version_id,)).fetchone()
        conn.commit()
    return {
        "version_id": str(version_id),
        "version": version_no,
        "loaded_at": loaded["loaded_at"].isoformat(),
        "as_of_date": as_of.isoformat(),
        "position_count": len(proposals),
    }
