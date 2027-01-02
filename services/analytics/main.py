from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from decimal import Decimal

import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from packages.kernel.money import decimal_string
from services.analytics.db import connect, init_db

app = FastAPI(title="Aavishkar Analytics")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:3000", "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

HOLDINGS = os.environ.get("HOLDINGS_BASE_URL", "http://127.0.0.1:8001")


@app.on_event("startup")
def startup() -> None:
    init_db()


def current_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "Sign in first."})
    token = authorization.removeprefix("Bearer ").strip()
    try:
        claims = jwt.decode(token, os.environ["SESSION_SECRET"], algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "Sign in again."}) from exc
    return {"user_id": claims["sub"], "organisation_id": claims["org"], "token": token}


def fx_rate(base: str, quote: str, on: date) -> tuple[Decimal | None, str | None]:
    if base == quote:
        return Decimal("1"), on.isoformat()
    with connect() as conn:
        row = conn.execute(
            """
            SELECT rate, rate_date FROM fx_rates
            WHERE base = %s AND quote = %s AND rate_date <= %s AND rate_date >= %s
            ORDER BY rate_date DESC LIMIT 1
            """,
            (base, quote, on, on - timedelta(days=5)),
        ).fetchone()
        if row:
            return row["rate"], row["rate_date"].isoformat()
    try:
        response = httpx.get(
            f"https://api.frankfurter.dev/v2/rate/{base}/{quote}",
            params={"date": on.isoformat()},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        rate = Decimal(str(payload["rate"]))
        rate_date = payload.get("date") or on.isoformat()
    except Exception:
        return None, None
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO fx_rates (rate_date, base, quote, rate, source)
            VALUES (%s, %s, %s, %s, 'frankfurter')
            ON CONFLICT DO NOTHING
            """,
            (rate_date, base, quote, rate),
        )
        conn.commit()
    return rate, rate_date


def load_book(portfolio_id: str, token: str) -> dict:
    response = httpx.get(
        f"{HOLDINGS}/v1/portfolios/{portfolio_id}/positions",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Portfolio not found."})
    response.raise_for_status()
    return response.json()


def native_value(position: dict) -> Decimal | None:
    if position.get("market_value") not in (None, ""):
        return Decimal(position["market_value"])
    if position.get("quantity") and position.get("price"):
        return Decimal(position["quantity"]) * Decimal(position["price"])
    return None


def expand(position: dict, look_through: bool) -> list[dict]:
    asset = (position.get("asset_class_hint") or "").lower()
    key = position.get("holding_key") or ""
    if not look_through or asset not in {"etf", "mutual_fund"}:
        return [position]
    with connect() as conn:
        latest = conn.execute(
            "SELECT MAX(as_of_date) AS as_of FROM fund_constituents WHERE fund_key = %s AND as_of_date <= %s",
            (key, position["as_of_date"]),
        ).fetchone()
        if not latest or not latest["as_of"]:
            marked = dict(position)
            marked["look_through_status"] = "unavailable"
            return [marked]
        rows = conn.execute(
            """
            SELECT * FROM fund_constituents
            WHERE fund_key = %s AND as_of_date = %s
            """,
            (key, latest["as_of"]),
        ).fetchall()
    value = native_value(position)
    slices = []
    covered = Decimal("0")
    for row in rows:
        covered += row["weight"]
        slice_row = dict(position)
        slice_row["name"] = row["constituent_name"]
        slice_row["sector_hint"] = row["sector"]
        slice_row["country"] = row["country"] or position.get("country")
        slice_row["native_currency"] = row["currency"] or position["native_currency"]
        slice_row["market_value"] = decimal_string(value * row["weight"]) if value is not None else None
        slice_row["quantity"] = decimal_string(Decimal(position["quantity"]) * row["weight"])
        slice_row["look_through_status"] = "expanded"
        slices.append(slice_row)
    if covered < 1 and value is not None:
        residual = dict(position)
        residual["market_value"] = decimal_string(value * (1 - covered))
        residual["look_through_status"] = "partial"
        slices.append(residual)
    return slices


def bucket_add(dimensions: dict, name: str, key: str, value: Decimal) -> None:
    bucket = dimensions.setdefault(name, {})
    bucket[key] = bucket.get(key, Decimal("0")) + value


@app.get("/v1/portfolios/{portfolio_id}/exposures")
def exposures(
    portfolio_id: str,
    look_through: bool = False,
    tag_key: str | None = None,
    user: dict = Depends(current_user),
):
    book = load_book(portfolio_id, user["token"])
    base = book["base_currency"]
    dimensions: dict[str, dict[str, Decimal]] = {}
    valued = Decimal("0")
    unvalued = 0
    unconverted = 0
    unavailable = 0
    lines = []
    for position in book["positions"]:
        for line in expand(position, look_through):
            lines.append(line)
            if line.get("look_through_status") == "unavailable":
                unavailable += 1
            native = native_value(line)
            if native is None:
                unvalued += 1
                continue
            rate, _rate_date = fx_rate(line["native_currency"], base, date.fromisoformat(line["as_of_date"]))
            if rate is None:
                unconverted += 1
                continue
            value = native * rate
            valued += value
            bucket_add(dimensions, "asset_class", line.get("asset_class_hint") or "unknown", value)
            bucket_add(dimensions, "sector", line.get("sector_hint") or "Unclassified", value)
            bucket_add(dimensions, "market", line.get("market_code") or "unknown", value)
            bucket_add(dimensions, "currency", line["native_currency"], value)
            if tag_key:
                bucket_add(dimensions, "tag", (line.get("tags") or {}).get(tag_key) or "Untagged", value)
    payload_dimensions = {}
    for name, buckets in dimensions.items():
        payload_dimensions[name] = [
            {
                "key": key,
                "value_base": decimal_string(amount),
                "weight": decimal_string((amount / valued) if valued else Decimal("0")),
            }
            for key, amount in sorted(buckets.items(), key=lambda item: item[1], reverse=True)
        ]
    return {
        "portfolio_id": portfolio_id,
        "kind": book["kind"],
        "base_currency": base,
        "look_through": look_through,
        "mixed_as_of": book["mixed_as_of"],
        "versions": book["versions"],
        "valued_total_base": decimal_string(valued),
        "unvalued_count": unvalued,
        "unconverted_count": unconverted,
        "look_through_unavailable_count": unavailable,
        "weight_basis": "valued_and_converted_only",
        "dimensions": payload_dimensions,
        "positions": lines,
    }


@app.get("/v1/portfolios/{portfolio_id}/concentration")
def concentration(portfolio_id: str, look_through: bool = False, user: dict = Depends(current_user)):
    exposure = exposures(portfolio_id, look_through, None, user)
    result = {}
    for name, rows in exposure["dimensions"].items():
        weights = [Decimal(row["weight"]) for row in rows]
        if not weights:
            continue
        ordered = sorted(weights, reverse=True)
        hhi = sum(weight * weight for weight in weights)
        result[name] = {
            "top1": decimal_string(ordered[0]),
            "top5": decimal_string(sum(ordered[:5])),
            "hhi": decimal_string(hhi),
            "effective_n": decimal_string((Decimal("1") / hhi) if hhi else Decimal("0")),
        }
    breaches = []
    with connect() as conn:
        limits = conn.execute(
            """
            SELECT * FROM analytics_limits
            WHERE organisation_id = %s AND portfolio_id = %s AND enabled
            """,
            (user["organisation_id"], portfolio_id),
        ).fetchall()
    for limit in limits:
        metric = result.get(limit["dimension"], {}).get(limit["metric"])
        if metric is None:
            continue
        value = Decimal(metric)
        threshold = limit["threshold"]
        breached = value > threshold if limit["operator"] == "gt" else value >= threshold
        if breached:
            breaches.append(
                {
                    "dimension": limit["dimension"],
                    "metric": limit["metric"],
                    "value": metric,
                    "threshold": decimal_string(threshold),
                }
            )
    return {"portfolio_id": portfolio_id, "concentration": result, "breaches": breaches}


class LimitBody(BaseModel):
    metric: str
    dimension: str
    threshold: str
    operator: str = "gt"
    tag_key: str | None = None
    bucket_key: str | None = None


@app.post("/v1/portfolios/{portfolio_id}/limits")
def create_limit(portfolio_id: str, body: LimitBody, user: dict = Depends(current_user)):
    limit_id = uuid.uuid4()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO analytics_limits
              (id, organisation_id, portfolio_id, metric, dimension, tag_key, bucket_key, operator, threshold)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                limit_id,
                user["organisation_id"],
                portfolio_id,
                body.metric,
                body.dimension,
                body.tag_key,
                body.bucket_key,
                body.operator,
                Decimal(body.threshold),
            ),
        )
        conn.commit()
    return {"id": str(limit_id)}


class ConstituentBody(BaseModel):
    as_of_date: str
    constituents: list[dict]


@app.put("/v1/funds/{fund_key}/constituents")
def put_constituents(fund_key: str, body: ConstituentBody, user: dict = Depends(current_user)):
    total = sum(Decimal(str(item["weight"])) for item in body.constituents)
    if total <= 0 or total > 1:
        raise HTTPException(status_code=422, detail={"code": "bad_weights", "message": "Constituent weights must sum to at most 1."})
    with connect() as conn:
        conn.execute(
            "DELETE FROM fund_constituents WHERE fund_key = %s AND as_of_date = %s",
            (fund_key, body.as_of_date),
        )
        for item in body.constituents:
            conn.execute(
                """
                INSERT INTO fund_constituents
                  (fund_key, as_of_date, constituent_key, constituent_name, weight, sector, industry, country, currency)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    fund_key,
                    body.as_of_date,
                    item["constituent_key"],
                    item.get("name") or item["constituent_key"],
                    Decimal(str(item["weight"])),
                    item.get("sector"),
                    item.get("industry"),
                    item.get("country"),
                    item.get("currency"),
                ),
            )
        conn.commit()
    return {"fund_key": fund_key, "count": len(body.constituents)}
