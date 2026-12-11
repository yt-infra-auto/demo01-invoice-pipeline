"""FastAPI service for invoice PDF text extraction, Vision OCR fallback, and validation.

Libraries used (all MIT/BSD/Apache permissive licenses; zero AGPL):
  - pypdf (BSD-3-Clause): text-layer extraction & page count inspection
  - pypdfium2 (BSD-3-Clause / Apache-2.0) + Pillow (MIT-CMU): page rasterization for scanned PDFs
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pypdf
import pypdfium2 as pdfium
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from extractor.llm_client import (
    extract_invoice_fields,
    extract_invoice_from_images,
    get_llm_provider,
)
from extractor.validator import HealthResponse, InvoiceData, ValidationResponse, validate_invoice

load_dotenv(override=False)

app = FastAPI(
    title="Invoice PDF Extractor & Validator API",
    version="2.0.0",
    description=(
        "Self-hosted B2B invoice processing API: pypdf text extraction, "
        "pypdfium2 + Multimodal Vision OCR fallback for scanned PDFs, "
        "deterministic Python validation (sum, tax rate, date order, T+13 format), "
        "and DEMO_MODE-gated local mock Slack receiver."
    ),
)


def _get_int_env(name: str, default: int) -> int:
    try:
        val = int(os.getenv(name, str(default)))
        return val if val > 0 else default
    except ValueError:
        return default


def _get_min_text_chars() -> int:
    return _get_int_env("SCAN_TEXT_MIN_CHARS", 40)


def _get_max_pdf_bytes() -> int:
    return _get_int_env("MAX_PDF_BYTES", 10 * 1024 * 1024)  # 10 MB


def _get_max_pdf_pages() -> int:
    return _get_int_env("MAX_PDF_PAGES", 20)


def _get_max_ocr_pages() -> int:
    return _get_int_env("MAX_OCR_PAGES", 5)


def _is_demo_mode() -> bool:
    return os.getenv("DEMO_MODE", "false").strip().lower() == "true"


def _get_outbox_dir() -> Path:
    outbox = Path(os.getenv("OUTBOX_DIR", "./outbox"))
    outbox.mkdir(parents=True, exist_ok=True)
    return outbox


def extract_pdf_text_and_pages(pdf_bytes: bytes) -> tuple[str, int]:
    """Extract concatenated text layer and page count using pypdf (BSD-3-Clause)."""
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    max_bytes = _get_max_pdf_bytes()
    if len(pdf_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Uploaded PDF exceeds maximum allowed size ({max_bytes} bytes).",
        )
    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        page_count = len(reader.pages)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid or corrupted PDF: {exc}") from exc

    max_pages = _get_max_pdf_pages()
    if page_count > max_pages:
        raise HTTPException(
            status_code=400,
            detail=f"Uploaded PDF has {page_count} pages, exceeding limit ({max_pages} pages).",
        )

    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    return "\n".join(pages).strip(), page_count


def render_pdf_pages_to_png(pdf_bytes: bytes, *, max_pages: int = 5, scale: float = 2.0) -> list[bytes]:
    """Rasterize scanned PDF pages to PNG bytes using pypdfium2 (BSD/Apache-2.0)."""
    png_pages: list[bytes] = []
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        limit = min(len(doc), max_pages)
        for idx in range(limit):
            page = doc[idx]
            try:
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                png_pages.append(buf.getvalue())
            finally:
                page.close()
    finally:
        doc.close()
    return png_pages


def _has_any_extracted_field(data: InvoiceData) -> bool:
    return any(
        getattr(data, f) is not None
        for f in (
            "vendor_name",
            "invoice_number",
            "invoice_date",
            "due_date",
            "invoice_reg_number",
            "subtotal",
            "tax",
            "total",
        )
    )


def _process_pdf_sync(pdf_bytes: bytes, filename: str) -> ValidationResponse:
    extracted_text, page_count = extract_pdf_text_and_pages(pdf_bytes)
    file_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    text_length = len(extracted_text)
    min_chars = _get_min_text_chars()
    provider = get_llm_provider()

    if text_length < min_chars:
        # Image-only / scanned PDF: rasterize via pypdfium2 and run Vision OCR fallback
        try:
            page_pngs = render_pdf_pages_to_png(pdf_bytes, max_pages=_get_max_ocr_pages())
            invoice_data, active_provider = extract_invoice_from_images(page_pngs, provider=provider)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Vision OCR extraction failed: {exc}") from exc

        if not _has_any_extracted_field(invoice_data):
            return validate_invoice(
                InvoiceData(),
                text_length=text_length,
                min_text_chars=min_chars,
                filename=filename,
                provider=active_provider,
                page_count=page_count,
                extraction_method="none",
                file_sha256=file_sha256,
            )

        return validate_invoice(
            invoice_data,
            text_length=text_length,
            min_text_chars=min_chars,
            filename=filename,
            provider=active_provider,
            page_count=page_count,
            extraction_method="vision_ocr",
            file_sha256=file_sha256,
        )

    try:
        invoice_data, active_provider = extract_invoice_fields(extracted_text, provider=provider)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM extraction failed: {exc}") from exc

    return validate_invoice(
        invoice_data,
        text_length=text_length,
        min_text_chars=min_chars,
        filename=filename,
        provider=active_provider,
        page_count=page_count,
        extraction_method="text_layer",
        file_sha256=file_sha256,
    )


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Container and uptime healthcheck endpoint."""
    return HealthResponse(
        status="ok",
        provider=get_llm_provider(),
        demo_mode=_is_demo_mode(),
    )


@app.post("/extract", response_model=ValidationResponse)
async def extract_invoice(file: UploadFile = File(...)) -> ValidationResponse:
    """Extract fields from an uploaded invoice PDF and run deterministic checks."""
    filename = file.filename or "unknown.pdf"
    max_bytes = _get_max_pdf_bytes()
    # Read at most max_bytes + 1 so oversized uploads fail fast without exhausting RAM
    pdf_bytes = await file.read(max_bytes + 1)
    if len(pdf_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Uploaded PDF exceeds maximum allowed size ({max_bytes} bytes).",
        )
    return await run_in_threadpool(_process_pdf_sync, pdf_bytes, filename)


@app.post("/mock-slack")
async def receive_mock_slack(request: Request) -> dict[str, Any]:
    """Local demo receiver mimicking a Slack Incoming Webhook (enabled ONLY when DEMO_MODE=true)."""
    if not _is_demo_mode():
        raise HTTPException(
            status_code=403,
            detail="Mock Slack endpoint is disabled unless DEMO_MODE=true.",
        )

    try:
        payload: dict[str, Any] = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    outbox_dir = _get_outbox_dir()
    alerts_log = outbox_dir / "alerts.log"

    attachments = payload.get("attachments") or []
    summary_lines = [
        f"[{timestamp}] [MOCK-SLACK ALERT] {payload.get('text', 'Invoice Alert')}",
    ]
    for att in attachments:
        color = att.get("color", "")
        title = att.get("title", "")
        summary_lines.append(f"  color={color} | title={title}")
        for field in att.get("fields", []):
            summary_lines.append(f"    - {field.get('title')}: {field.get('value')}")
        if att.get("text"):
            summary_lines.append(f"    detail: {att.get('text')}")
    summary_lines.append(f"  raw_json={json.dumps(payload, ensure_ascii=False)}")
    summary_lines.append("-" * 72)

    with alerts_log.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(summary_lines) + "\n")

    return {
        "ok": True,
        "timestamp": timestamp,
        "logged_to": str(alerts_log),
    }


@app.get("/mock-slack/alerts")
def list_mock_slack_alerts() -> dict[str, Any]:
    """Return recorded local mock Slack alerts (enabled ONLY when DEMO_MODE=true)."""
    if not _is_demo_mode():
        raise HTTPException(
            status_code=403,
            detail="Mock Slack alerts endpoint is disabled unless DEMO_MODE=true.",
        )

    alerts_log = _get_outbox_dir() / "alerts.log"
    if not alerts_log.exists():
        return {"count": 0, "content": ""}
    content = alerts_log.read_text(encoding="utf-8")
    count = content.count("[MOCK-SLACK ALERT]")
    return {"count": count, "content": content}
