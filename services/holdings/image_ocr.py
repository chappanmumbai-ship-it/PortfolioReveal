from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OCR_SOURCE = ROOT / "scripts" / "ocr_image.swift"
OCR_BINARY = ROOT / ".local" / "ocr_image"
SWIFTC = Path("/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc")
SDKROOT = Path("/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk")

LOOKALIKES = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "Х": "X",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
    }
)

SKIP_LEFT = {
    "accounts",
    "symbol",
    "watchlists",
    "markets",
    "news",
    "discover",
    "trade",
    "crypto mv",
    "total cash",
    "normal",
}
NUMBER = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d+)?$|^-?\d+(?:\.\d+)?$")
TICKER = re.compile(r"^(?:\d{4,5}|[A-Z][A-Z0-9.\-]{0,9})$")
HEADERS = ["symbol", "name", "quantity", "currency", "price", "market_value", "average_cost", "asset_class", "exchange"]


def ensure_ocr_binary() -> Path:
    if OCR_BINARY.exists():
        return OCR_BINARY
    if not SWIFTC.exists() or not SDKROOT.exists() or not OCR_SOURCE.exists():
        raise RuntimeError("Local image reader is not available.")
    OCR_BINARY.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["SDKROOT"] = str(SDKROOT)
    subprocess.run(
        [str(SWIFTC), "-sdk", str(SDKROOT), "-O", "-o", str(OCR_BINARY), str(OCR_SOURCE)],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    return OCR_BINARY


def ocr_tokens(path: Path) -> list[dict]:
    binary = ensure_ocr_binary()
    result = subprocess.run([str(binary), str(path)], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def _clean(text: str) -> str:
    return " ".join(text.translate(LOOKALIKES).replace("…", "...").split())


def _numbers_in(text: str) -> list[str]:
    found = []
    for part in _clean(text).replace("+", " +").split():
        if part.startswith("+"):
            continue
        if NUMBER.match(part):
            found.append(part)
    return found


def _is_ticker(text: str) -> bool:
    value = _clean(text).upper()
    return bool(TICKER.match(value)) and value.lower() not in SKIP_LEFT


def _near(tokens: list[dict], y: float) -> list[dict]:
    return [token for token in tokens if abs(token["y"] - y) <= 0.018]


def _column_numbers(tokens: list[dict], y: float, left_max: float) -> tuple[list[str], list[str]]:
    left_values = []
    right_values = []
    for token in _near(tokens, y):
        if token["x"] < 0.30 or token["x"] > 0.80:
            continue
        for value in _numbers_in(token["text"]):
            if token["x"] < left_max:
                left_values.append(value)
            else:
                right_values.append(value)
    return left_values, right_values


def _recover_quantity(path: Path, symbol_token: dict) -> str | None:
    from PIL import Image

    image = Image.open(path)
    width, height = image.size
    top = max(0, int((1 - symbol_token["y"] - symbol_token.get("h", 0.03) - 0.01) * height))
    bottom = min(height, int((1 - symbol_token["y"] + 0.015) * height))
    crop = image.crop((int(width * 0.40), top, int(width * 0.60), bottom))
    if crop.width < 8 or crop.height < 8:
        return None
    crop = crop.resize((crop.width * 4, crop.height * 4), Image.Resampling.LANCZOS)
    crop_path = path.with_name(path.name + ".qty.png")
    crop.save(crop_path)
    try:
        for token in ocr_tokens(crop_path):
            values = _numbers_in(str(token.get("text") or ""))
            if values:
                return values[0]
    finally:
        crop_path.unlink(missing_ok=True)
    return None


def parse_tokens(tokens: list[dict], currency: str | None, path: Path | None = None) -> list[list]:
    cleaned = []
    for token in tokens:
        text = _clean(str(token.get("text") or ""))
        if not text:
            continue
        cleaned.append({**token, "text": text})

    crypto = any("crypto mv" in token["text"].lower() for token in cleaned) or any(
        token["text"].lower() in {"coin", "coin *"} and token["y"] > 0.60 for token in cleaned
    )
    left = [
        token
        for token in cleaned
        if token["x"] < 0.30
        and token["text"].lower() not in SKIP_LEFT
        and not token["text"].lower().startswith("symbol")
        and not (token["text"].lower() in {"coin", "coin *"} and token["y"] > 0.60)
    ]
    left.sort(key=lambda token: token["y"], reverse=True)

    rows = []
    index = 0
    while index < len(left) - 1:
        name_token = left[index]
        symbol_token = left[index + 1]
        gap = name_token["y"] - symbol_token["y"]
        if not _is_ticker(symbol_token["text"]) or gap < 0.015 or gap > 0.06:
            index += 1
            continue
        market_values, prices = _column_numbers(cleaned, name_token["y"], 0.55)
        quantities, costs = _column_numbers(cleaned, symbol_token["y"], 0.58)
        if not quantities and path is not None:
            recovered = _recover_quantity(path, symbol_token)
            if recovered:
                quantities = [recovered]
        if not market_values or not prices or not quantities:
            index += 1
            continue
        symbol = symbol_token["text"].upper()
        name = name_token["text"]
        market_value = market_values[0]
        price = prices[0]
        quantity = quantities[0]
        average_cost = costs[0] if costs else ""
        if crypto:
            asset_class = "crypto"
            exchange = ""
            native = currency or "USD"
        elif symbol.isdigit():
            asset_class = "etf" if "FUND" in name.upper() else "equity"
            exchange = "HK"
            native = currency or "HKD"
        else:
            asset_class = "equity"
            exchange = "US"
            native = currency or "USD"
        rows.append([symbol, name, quantity, native, price, market_value, average_cost, asset_class, exchange])
        index += 2
    return rows


def rows_from_image(path: Path, currency: str | None = None) -> tuple[list[str], list[list]]:
    return HEADERS, parse_tokens(ocr_tokens(path), currency, path)


def merge_image_rows(groups: list[list[list]]) -> list[list]:
    seen: set[str] = set()
    merged = []
    for rows in groups:
        for row in rows:
            symbol = str(row[0]).upper()
            if symbol in seen:
                continue
            seen.add(symbol)
            merged.append(row)
    return merged
