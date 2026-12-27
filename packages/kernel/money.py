from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, InvalidOperation

QUANTITY_SCALE = Decimal("0.0000000001")
MONEY_SCALE = Decimal("0.00000001")


class KernelError(ValueError):
    pass


def parse_decimal(value: object, field: str) -> Decimal:
    if value is None or value == "":
        raise KernelError(f"{field} is missing")
    try:
        text = str(value).strip().replace(",", "")
        return Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise KernelError(f"{field} is not a decimal") from exc


def normalize_quantity(value: object) -> tuple[Decimal, str | None]:
    quantity = parse_decimal(value, "quantity")
    warning = None
    quantized = quantity.quantize(QUANTITY_SCALE, rounding=ROUND_HALF_EVEN)
    if quantized != quantity:
        warning = "quantity rounded to 10 decimal places"
    if quantized == 0:
        raise KernelError("quantity must not be zero")
    return quantized, warning


def decimal_string(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def require_currency(value: object) -> str:
    code = str(value or "").strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise KernelError("currency must be a 3-letter code")
    return code
