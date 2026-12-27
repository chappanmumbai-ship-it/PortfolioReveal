from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from packages.kernel.money import KernelError, normalize_quantity, parse_decimal, require_currency

ALIASES = {
    "symbol": {"symbol", "ticker", "code", "stock code"},
    "exchange": {"exchange", "market", "mic"},
    "isin": {"isin"},
    "cusip": {"cusip"},
    "sedol": {"sedol"},
    "name": {"name", "security", "description", "instrument"},
    "quantity": {"quantity", "qty", "units", "shares"},
    "currency": {"currency", "ccy", "curr"},
    "price": {"price", "market price", "last price"},
    "market_value": {"market value", "market_value", "value", "mkt value"},
    "average_cost": {"average cost", "avg cost", "cost", "average_cost"},
    "asset_class": {"asset class", "asset_class", "type"},
    "sector": {"sector"},
    "as_of_date": {"as of", "as of date", "as_of", "as_of_date", "date", "statement date"},
}


def storage_keys(storage_key: str) -> list[str]:
    if storage_key.startswith("["):
        return json.loads(storage_key)
    return [storage_key]


def statement_dir() -> Path:
    import os

    path = Path(os.environ.get("STATEMENT_DIR", "data/statements"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def detect_format(filename: str, media_type: str) -> str:
    lower = filename.lower()
    if lower.endswith(".csv") or media_type == "text/csv":
        return "csv"
    if lower.endswith(".xlsx"):
        return "xlsx"
    if lower.endswith(".json") or media_type == "application/json":
        return "json"
    if lower.endswith(".pdf") or media_type == "application/pdf":
        return "pdf"
    if lower.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")) or media_type.startswith("image/"):
        return "image"
    raise ValueError("unsupported")


def _header_map(headers: list[str]) -> dict[str, int]:
    mapped: dict[str, int] = {}
    for index, header in enumerate(headers):
        key = " ".join(str(header or "").strip().lower().replace("_", " ").split())
        if key.startswith("tag:"):
            mapped[key] = index
            continue
        for field, names in ALIASES.items():
            if key in names and field not in mapped:
                mapped[field] = index
    return mapped


def _cell(row: list, mapped: dict[str, int], field: str):
    index = mapped.get(field)
    if index is None or index >= len(row):
        return None
    value = row[index]
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except ValueError:
            continue
    return None


def rows_from_csv(data: bytes) -> tuple[list[str], list[list]]:
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return [], []
    return rows[0], rows[1:]


def rows_from_xlsx(data: bytes) -> tuple[list[str], list[list]]:
    workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    sheet = workbook[workbook.sheetnames[0]]
    rows = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
    rows = [row for row in rows if any(cell not in (None, "") for cell in row)]
    if not rows:
        return [], []
    return [str(cell or "") for cell in rows[0]], rows[1:]


def rows_from_json(data: bytes) -> tuple[list[str], list[list]]:
    payload = json.loads(data.decode("utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("holdings") or payload.get("positions") or []
    if not isinstance(payload, list) or not payload:
        return [], []
    headers = list(payload[0].keys())
    rows = [[item.get(header) for header in headers] for item in payload]
    return headers, rows


def propose_rows(headers: list[str], rows: list[list], source_kind: str) -> tuple[date | None, list[dict]]:
    mapped = _header_map(headers)
    required = {"quantity", "currency"}
    if not required.issubset(mapped):
        raise ValueError("unmapped_columns")
    proposals = []
    as_of = None
    for line_no, row in enumerate(rows, start=2):
        name = _cell(row, mapped, "name")
        symbol = _cell(row, mapped, "symbol")
        isin = _cell(row, mapped, "isin")
        if not any([name, symbol, isin]):
            continue
        warnings: list[str] = []
        quantity = None
        try:
            quantity, warning = normalize_quantity(_cell(row, mapped, "quantity"))
            if warning:
                warnings.append(warning)
        except KernelError as exc:
            warnings.append(str(exc))
        currency = None
        try:
            currency = require_currency(_cell(row, mapped, "currency"))
        except KernelError as exc:
            warnings.append(str(exc))
        price = market_value = average_cost = None
        for field, target in (("price", "price"), ("market_value", "market_value"), ("average_cost", "average_cost")):
            raw = _cell(row, mapped, field)
            if raw:
                try:
                    parsed = parse_decimal(raw, field)
                except KernelError as exc:
                    warnings.append(str(exc))
                    parsed = None
                if target == "price":
                    price = parsed
                elif target == "market_value":
                    market_value = parsed
                else:
                    average_cost = parsed
        if market_value is None and price is None:
            warnings.append("market value and price are both missing")
        row_date = _parse_date(_cell(row, mapped, "as_of_date"))
        if row_date and as_of is None:
            as_of = row_date
        tags = {}
        for key, index in mapped.items():
            if key.startswith("tag:") and index < len(row) and row[index]:
                tags[key[4:].strip().lower()] = str(row[index]).strip()
        confidence = Decimal("1.0") if not warnings else Decimal("0.6")
        proposals.append(
            {
                "id": uuid.uuid4(),
                "line_no": line_no,
                "symbol": symbol,
                "exchange": _cell(row, mapped, "exchange"),
                "isin": isin.upper() if isin else None,
                "cusip": _cell(row, mapped, "cusip"),
                "sedol": _cell(row, mapped, "sedol"),
                "name": name,
                "quantity": quantity,
                "native_currency": currency,
                "average_cost": average_cost,
                "price": price,
                "market_value": market_value,
                "asset_class_hint": (_cell(row, mapped, "asset_class") or "").lower() or None,
                "sector_hint": _cell(row, mapped, "sector"),
                "confidence": confidence,
                "warnings": warnings,
                "source_ref": {"sheet": source_kind, "row": line_no},
                "tags": tags,
            }
        )
    return as_of, proposals


def holding_key(row: dict) -> str:
    if row.get("isin"):
        return f"raw:{row['isin'].lower()}"
    symbol = (row.get("symbol") or "").lower()
    exchange = (row.get("exchange") or "").lower()
    name = (row.get("name") or "").lower()
    return f"raw:{symbol}|{exchange}|{name}"
