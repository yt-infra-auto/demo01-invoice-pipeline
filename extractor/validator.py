"""Deterministic invoice validation models and rules (Pydantic v2).

Validation scope:
  - Required 7 fields completeness check
  - Japanese Qualified Invoice registration number format check:
    T + 13 digits (^T\\d{13}$). Note: NTA Web-API registration validity lookup is optional.
  - ISO date format (YYYY-MM-DD) and chronological order check (invoice_date <= due_date)
  - Arithmetic consistency check (subtotal + tax == total)
  - Japanese consumption tax rate plausibility check (8% / 10% / mixed reduced-rate range):
    [max(0, floor(subtotal * 0.08) - 1), ceil(subtotal * 0.10) + 1]
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

T_NUMBER_PATTERN = re.compile(r"^T\d{13}$")
ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REQUIRED_FIELDS: tuple[str, ...] = (
    "vendor_name",
    "invoice_date",
    "due_date",
    "invoice_reg_number",
    "subtotal",
    "tax",
    "total",
)


class InvoiceData(BaseModel):
    """Structured fields extracted from an invoice PDF."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    vendor_name: Optional[str] = Field(default=None, description="取引先名 / 請求元名称")
    invoice_number: Optional[str] = Field(default=None, description="請求書番号（任意・重複防止キー用）")
    invoice_date: Optional[str] = Field(default=None, description="請求日 / 発行日 (YYYY-MM-DD)")
    due_date: Optional[str] = Field(default=None, description="支払期日 (YYYY-MM-DD)")
    invoice_reg_number: Optional[str] = Field(
        default=None,
        description="適格請求書発行事業者登録番号 (T+13桁書式検査、国税庁API有効性照会はオプション)",
    )
    subtotal: Optional[int] = Field(default=None, description="税抜金額 (円)")
    tax: Optional[int] = Field(default=None, description="消費税額 (円)")
    total: Optional[int] = Field(default=None, description="税込合計金額 (円)")

    @field_validator(
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "due_date",
        "invoice_reg_number",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text if text else None


class ValidationResponse(BaseModel):
    """Deterministic validation result returned by POST /extract."""

    status: Literal["OK", "NEEDS_REVIEW"]
    reasons: list[str] = Field(default_factory=list)
    discrepancy: Optional[int] = Field(
        default=None,
        description="税込合計 - (税抜金額 + 消費税額)。一致時は 0、計算不可時は null",
    )
    filename: str = ""
    provider: str = "mock"
    text_length: int = 0
    page_count: int = 0
    extraction_method: Literal["text_layer", "vision_ocr", "none"] = "text_layer"
    file_sha256: str = ""
    doc_key: str = ""
    data: InvoiceData


class HealthResponse(BaseModel):
    """Health check response for container orchestrators and monitoring."""

    status: Literal["ok"] = "ok"
    provider: str
    demo_mode: bool


def _parse_iso_date(value: str) -> Optional[datetime]:
    if not ISO_DATE_PATTERN.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def compute_normalized_doc_key(data: InvoiceData) -> str:
    """Build normalized idempotency key from (reg_number + invoice_number + issue_date + total).

    When invoice_number is absent on a document, vendor_name is included as fallback
    to avoid false collisions across different vendors on the same date/amount.
    """
    reg = re.sub(r"\s+", "", (data.invoice_reg_number or "")).upper()
    inv_no = re.sub(r"\s+", "", (data.invoice_number or "")).upper()
    inv_date = (data.invoice_date or "").strip()
    total = "" if data.total is None else str(data.total)
    if not any((reg, inv_no, inv_date, total)):
        return ""
    if inv_no:
        return f"{reg}|{inv_no}|{inv_date}|{total}"
    vendor = re.sub(r"\s+", "", (data.vendor_name or "")).upper()
    return f"{reg}|VENDOR:{vendor}|{inv_date}|{total}"


def is_tax_rate_plausible(subtotal: int, tax: int) -> bool:
    """Check whether tax falls within Japan's 8%/10%/mixed consumption tax bounds.

    Allowed interval for subtotal > 0:
      [max(0, floor(subtotal * 0.08) - 1), ceil(subtotal * 0.10) + 1]
    """
    if subtotal < 0 or tax < 0:
        return False
    if subtotal == 0:
        return tax == 0
    min_tax = max(0, math.floor(subtotal * 0.08) - 1)
    max_tax = math.ceil(subtotal * 0.10) + 1
    return min_tax <= tax <= max_tax


def validate_invoice(
    data: InvoiceData,
    *,
    text_length: int,
    min_text_chars: int = 40,
    filename: str = "",
    provider: str = "mock",
    page_count: int = 0,
    extraction_method: Literal["text_layer", "vision_ocr", "none"] = "text_layer",
    file_sha256: str = "",
) -> ValidationResponse:
    """Apply deterministic accounting & format checks to extracted invoice fields.

    LLM outputs are never trusted blindly; all arithmetic, tax-rate plausibility,
    date order, T-number format, and completeness checks run deterministically in Python.
    Note: T-number verification checks T+13 digit format only; NTA API active-status
    lookup is an optional extension.
    """
    reasons: list[str] = []
    discrepancy: Optional[int] = None
    doc_key = compute_normalized_doc_key(data)

    # 1. Image-only / scanned PDF where neither text layer nor Vision OCR yielded usable fields
    if extraction_method == "none" or (
        extraction_method == "text_layer" and text_length < min_text_chars
    ):
        reasons.append("SCAN_PDF_DETECTED")
        return ValidationResponse(
            status="NEEDS_REVIEW",
            reasons=reasons,
            discrepancy=None,
            filename=filename,
            provider=provider,
            text_length=text_length,
            page_count=page_count,
            extraction_method=extraction_method,
            file_sha256=file_sha256,
            doc_key=doc_key,
            data=data,
        )

    # 2. Required fields presence check (7 core fields)
    for field_name in REQUIRED_FIELDS:
        val = getattr(data, field_name)
        if val is None or (isinstance(val, str) and not val.strip()):
            reasons.append(f"MISSING_REQUIRED_FIELD:{field_name}")

    # 3. Japanese Qualified Invoice System format check (T + 13 digits; NTA API lookup is optional)
    if data.invoice_reg_number is not None:
        if not T_NUMBER_PATTERN.match(data.invoice_reg_number):
            reasons.append("INVALID_T_NUMBER")

    # 4. Date format (YYYY-MM-DD) & chronological order check (issue_date <= due_date)
    parsed_dates: dict[str, Optional[datetime]] = {}
    for date_field in ("invoice_date", "due_date"):
        date_val = getattr(data, date_field)
        if date_val is not None:
            parsed = _parse_iso_date(date_val)
            parsed_dates[date_field] = parsed
            if parsed is None:
                reasons.append(f"INVALID_DATE_FORMAT:{date_field}")
        else:
            parsed_dates[date_field] = None

    issue_dt = parsed_dates.get("invoice_date")
    due_dt = parsed_dates.get("due_date")
    if issue_dt is not None and due_dt is not None and issue_dt > due_dt:
        reasons.append("DATE_ORDER_INVALID")

    # 5. Deterministic arithmetic verification: subtotal + tax == total
    if data.subtotal is not None and data.tax is not None and data.total is not None:
        expected_total = data.subtotal + data.tax
        discrepancy = data.total - expected_total
        if discrepancy != 0:
            reasons.append("CALC_MISMATCH")

    # 6. Japanese consumption tax rate plausibility check (8% / 10% / mixed reduced-rate range)
    if data.subtotal is not None and data.tax is not None:
        if not is_tax_rate_plausible(data.subtotal, data.tax):
            reasons.append("tax_rate_mismatch")

    status: Literal["OK", "NEEDS_REVIEW"] = "OK" if not reasons else "NEEDS_REVIEW"
    return ValidationResponse(
        status=status,
        reasons=reasons,
        discrepancy=discrepancy,
        filename=filename,
        provider=provider,
        text_length=text_length,
        page_count=page_count,
        extraction_method=extraction_method,
        file_sha256=file_sha256,
        doc_key=doc_key,
        data=data,
    )
