"""Multi-provider LLM & Multimodal Vision OCR extraction client.

Data Transmission & Privacy Modes:
----------------------------------
1. Local-only modes (ZERO external network transmission):
   - `mock`: Deterministic local regex parser for offline tests and demos.
     Supports offline Vision OCR testing via `MOCK_VISION_OCR_TEXT` env var.
   - `local` (Ollama / vLLM / OpenAI-compatible local server via `LOCAL_LLM_BASE_URL`):
     Keeps all invoice text and rendered page images strictly inside customer infrastructure.
2. Commercial Cloud LLM API modes (TLS-encrypted outbound transmission, training opt-out,
   metered API usage cost billed by the provider):
   - `openai`: Commercial OpenAI API (training off by default; ZDR optional on enterprise).
   - `anthropic`: Commercial Claude API (training off by default).
   - `gemini`: Paid-tier Gemini API / Vertex AI (do NOT use free-tier keys for confidential data).
"""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Any, Optional

from extractor.validator import InvoiceData

SYSTEM_PROMPT = (
    "You are an accurate Japanese B2B accounting document extractor. "
    "Extract the invoice fields strictly according to the provided JSON Schema. "
    "Rules:\n"
    "- Return exact integer yen values (no commas or currency symbols) for subtotal, tax, and total.\n"
    "- NEVER fix or recalculate numbers; copy the exact numbers printed on the invoice so downstream "
    "deterministic validation can detect calculation or tax-rate mistakes.\n"
    "- Format invoice_date and due_date as YYYY-MM-DD.\n"
    "- Copy invoice_reg_number verbatim as printed (e.g., T1234567890123) without correcting digits.\n"
    "- Extract invoice_number if printed on the invoice; otherwise return null.\n"
    "- Use null if a field is genuinely absent from the document."
)

INVOICE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "vendor_name": {"type": ["string", "null"], "description": "取引先名（請求元会社名）"},
        "invoice_number": {"type": ["string", "null"], "description": "請求書番号（任意）"},
        "invoice_date": {"type": ["string", "null"], "description": "請求日 (YYYY-MM-DD)"},
        "due_date": {"type": ["string", "null"], "description": "支払期日 (YYYY-MM-DD)"},
        "invoice_reg_number": {
            "type": ["string", "null"],
            "description": "適格請求書発行事業者登録番号 (例: T1234567890123)",
        },
        "subtotal": {"type": ["integer", "null"], "description": "税抜金額（整数・円）"},
        "tax": {"type": ["integer", "null"], "description": "消費税額（整数・円）"},
        "total": {"type": ["integer", "null"], "description": "税込合計金額（整数・円）"},
    },
    "required": [
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "due_date",
        "invoice_reg_number",
        "subtotal",
        "tax",
        "total",
    ],
    "additionalProperties": False,
}


def _parse_int_yen(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None
    cleaned = re.sub(r"[¥￥,\s円]", "", raw)
    match = re.search(r"-?\d+", cleaned)
    return int(match.group(0)) if match else None


def _normalize_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    text = raw.strip()
    m_iso = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        return f"{year:04d}-{month:02d}-{day:02d}"
    return text


def _extract_mock(text: str) -> InvoiceData:
    """Deterministic local parser for mock/offline testing and demos."""
    vendor_match = re.search(r"(?:取引先名|請求元|発行元)\s*[：:]\s*([^\r\n]+)", text)
    inv_no_match = re.search(
        r"(?:請求書番号|伝票番号|Invoice\s*No\.?)\s*[：:]\s*([A-Za-z0-9\-_]+)",
        text,
        re.IGNORECASE,
    )
    invoice_date_match = re.search(
        r"(?:請求日|発行日)\s*[：:]\s*([0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}日?)", text
    )
    due_date_match = re.search(
        r"(?:支払期日|お支払期限|振込期限)\s*[：:]\s*([0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}日?)",
        text,
    )
    tnum_match = re.search(
        r"(?:インボイス登録番号|適格請求書発行事業者登録番号|登録番号)\s*[：:]\s*([A-Za-z0-9\-]+)",
        text,
    )
    subtotal_match = re.search(
        r"(?:税抜金額|小計(?:\(税抜\)|（税抜）)?)\s*[：:]\s*([¥￥]?\s*[0-9,]+(?:\s*円)?)",
        text,
    )
    tax_match = re.search(
        r"(?:消費税(?:額)?(?:\(10%\)|（10%）|\(8%\)|（8%）)?)\s*[：:]\s*([¥￥]?\s*[0-9,]+(?:\s*円)?)",
        text,
    )
    total_match = re.search(
        r"(?:税込合計(?:金額)?|ご請求金額|合計金額)\s*[：:]\s*([¥￥]?\s*[0-9,]+(?:\s*円)?)",
        text,
    )

    return InvoiceData(
        vendor_name=vendor_match.group(1).strip() if vendor_match else None,
        invoice_number=inv_no_match.group(1).strip() if inv_no_match else None,
        invoice_date=_normalize_date(invoice_date_match.group(1)) if invoice_date_match else None,
        due_date=_normalize_date(due_date_match.group(1)) if due_date_match else None,
        invoice_reg_number=tnum_match.group(1).strip() if tnum_match else None,
        subtotal=_parse_int_yen(subtotal_match.group(1)) if subtotal_match else None,
        tax=_parse_int_yen(tax_match.group(1)) if tax_match else None,
        total=_parse_int_yen(total_match.group(1)) if total_match else None,
    )


def _extract_openai_compatible(
    *,
    api_key: str,
    model: str,
    user_content: Any,
    base_url: Optional[str] = None,
) -> InvoiceData:
    from openai import OpenAI

    client_kwargs: dict[str, Any] = {"api_key": api_key, "timeout": 30.0}
    if base_url:
        client_kwargs["base_url"] = base_url
    client = OpenAI(**client_kwargs)
    response = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "invoice_extraction",
                "strict": True,
                "schema": INVOICE_JSON_SCHEMA,
            },
        },
    )
    content = response.choices[0].message.content or "{}"
    return InvoiceData.model_validate_json(content)


def _extract_openai(text: str) -> InvoiceData:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set.")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
    return _extract_openai_compatible(
        api_key=api_key,
        model=model,
        user_content=f"以下の請求書テキストから項目を抽出してください。\n\n{text}",
    )


def _extract_openai_vision(page_pngs: list[bytes]) -> InvoiceData:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set.")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
    parts: list[dict[str, Any]] = [
        {"type": "text", "text": "以下のスキャン請求書PDF画像から各項目を読み取り、JSON Schema通りに抽出してください。"}
    ]
    for png in page_pngs:
        b64 = base64.b64encode(png).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
    return _extract_openai_compatible(api_key=api_key, model=model, user_content=parts)


def _extract_local_llm(text: str) -> InvoiceData:
    """Call local OpenAI-compatible LLM (e.g. Ollama / vLLM) with zero external transfer."""
    base_url = os.getenv("LOCAL_LLM_BASE_URL", "http://127.0.0.1:11434/v1").strip()
    model = os.getenv("LOCAL_LLM_MODEL", "qwen2.5:7b").strip()
    api_key = os.getenv("LOCAL_LLM_API_KEY", "local-no-key").strip()
    return _extract_openai_compatible(
        api_key=api_key,
        model=model,
        base_url=base_url,
        user_content=f"以下の請求書テキストから項目を抽出してください。\n\n{text}",
    )


def _extract_local_vision(page_pngs: list[bytes]) -> InvoiceData:
    """Call local OpenAI-compatible Vision LLM (e.g. Ollama VLM) with zero external transfer."""
    base_url = os.getenv("LOCAL_LLM_BASE_URL", "http://127.0.0.1:11434/v1").strip()
    model = os.getenv("LOCAL_VISION_MODEL", os.getenv("LOCAL_LLM_MODEL", "qwen2.5vl:7b")).strip()
    api_key = os.getenv("LOCAL_LLM_API_KEY", "local-no-key").strip()
    parts: list[dict[str, Any]] = [
        {"type": "text", "text": "以下のスキャン請求書PDF画像から各項目を読み取り、JSON Schema通りに抽出してください。"}
    ]
    for png in page_pngs:
        b64 = base64.b64encode(png).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
    return _extract_openai_compatible(
        api_key=api_key, model=model, base_url=base_url, user_content=parts
    )


def _extract_anthropic(text: str) -> InvoiceData:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set.")

    from anthropic import Anthropic

    model = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest").strip()
    client = Anthropic(api_key=api_key, timeout=30.0)
    message = client.messages.create(
        model=model,
        max_tokens=512,
        temperature=0,
        system=SYSTEM_PROMPT,
        tools=[
            {
                "name": "record_invoice",
                "description": "Record extracted structured fields from an invoice.",
                "input_schema": INVOICE_JSON_SCHEMA,
            }
        ],
        tool_choice={"type": "tool", "name": "record_invoice"},
        messages=[
            {"role": "user", "content": f"以下の請求書テキストから項目を抽出してください。\n\n{text}"}
        ],
    )
    for block in message.content:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "record_invoice":
            return InvoiceData.model_validate(block.input)
    raise RuntimeError("Anthropic response did not include expected tool_use output.")


def _extract_anthropic_vision(page_pngs: list[bytes]) -> InvoiceData:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set.")

    from anthropic import Anthropic

    model = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest").strip()
    client = Anthropic(api_key=api_key, timeout=30.0)
    blocks: list[dict[str, Any]] = []
    for png in page_pngs:
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": base64.b64encode(png).decode("ascii"),
                },
            }
        )
    blocks.append(
        {"type": "text", "text": "以下のスキャン請求書PDF画像から各項目を読み取り、JSON Schema通りに抽出してください。"}
    )
    message = client.messages.create(
        model=model,
        max_tokens=512,
        temperature=0,
        system=SYSTEM_PROMPT,
        tools=[
            {
                "name": "record_invoice",
                "description": "Record extracted structured fields from an invoice.",
                "input_schema": INVOICE_JSON_SCHEMA,
            }
        ],
        tool_choice={"type": "tool", "name": "record_invoice"},
        messages=[{"role": "user", "content": blocks}],
    )
    for block in message.content:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "record_invoice":
            return InvoiceData.model_validate(block.input)
    raise RuntimeError("Anthropic vision response did not include expected tool_use output.")


def _extract_gemini(text: str) -> InvoiceData:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    from google import genai
    from google.genai import types

    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=f"以下の請求書テキストから項目を抽出してください。\n\n{text}",
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=InvoiceData,
        ),
    )
    raw_text = response.text or "{}"
    payload = json.loads(raw_text)
    return InvoiceData.model_validate(payload)


def _extract_gemini_vision(page_pngs: list[bytes]) -> InvoiceData:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    from google import genai
    from google.genai import types

    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    client = genai.Client(api_key=api_key)
    contents: list[Any] = [
        "以下のスキャン請求書PDF画像から各項目を読み取り、JSON Schema通りに抽出してください。"
    ]
    for png in page_pngs:
        contents.append(types.Part.from_bytes(data=png, mime_type="image/png"))

    response = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=InvoiceData,
        ),
    )
    raw_text = response.text or "{}"
    payload = json.loads(raw_text)
    return InvoiceData.model_validate(payload)


def _extract_mock_vision(page_pngs: list[bytes]) -> InvoiceData:
    """Offline mock Vision OCR handler for unit tests and zero-key demonstrations.

    When MOCK_VISION_OCR_TEXT is set in the environment (e.g., during automated tests
    verifying the pypdfium2 -> Vision OCR fallback route), parses that text deterministically.
    Otherwise returns an empty InvoiceData so blank/unreadable scans are routed to NEEDS_REVIEW.
    """
    if not page_pngs:
        return InvoiceData()
    mock_ocr_text = os.getenv("MOCK_VISION_OCR_TEXT", "").strip()
    if not mock_ocr_text:
        return InvoiceData()
    return _extract_mock(mock_ocr_text)


def get_llm_provider() -> str:
    """Return normalized active LLM provider name."""
    return os.getenv("LLM_PROVIDER", "mock").strip().lower() or "mock"


def extract_invoice_fields(text: str, provider: Optional[str] = None) -> tuple[InvoiceData, str]:
    """Extract InvoiceData from PDF text layer using the configured LLM provider."""
    active_provider = (provider or get_llm_provider()).strip().lower()
    if active_provider == "mock":
        return _extract_mock(text), "mock"
    if active_provider == "local":
        return _extract_local_llm(text), "local"
    if active_provider == "openai":
        return _extract_openai(text), "openai"
    if active_provider == "anthropic":
        return _extract_anthropic(text), "anthropic"
    if active_provider == "gemini":
        return _extract_gemini(text), "gemini"
    raise ValueError(
        f"Unsupported LLM_PROVIDER: '{active_provider}'. "
        "Expected one of: mock, local, openai, anthropic, gemini."
    )


def extract_invoice_from_images(
    page_pngs: list[bytes],
    provider: Optional[str] = None,
) -> tuple[InvoiceData, str]:
    """Extract InvoiceData from rendered PDF page PNGs (Vision OCR fallback)."""
    active_provider = (provider or get_llm_provider()).strip().lower()
    if active_provider == "mock":
        return _extract_mock_vision(page_pngs), "mock"
    if active_provider == "local":
        return _extract_local_vision(page_pngs), "local"
    if active_provider == "openai":
        return _extract_openai_vision(page_pngs), "openai"
    if active_provider == "anthropic":
        return _extract_anthropic_vision(page_pngs), "anthropic"
    if active_provider == "gemini":
        return _extract_gemini_vision(page_pngs), "gemini"
    raise ValueError(
        f"Unsupported LLM_PROVIDER for Vision OCR: '{active_provider}'. "
        "Expected one of: mock, local, openai, anthropic, gemini."
    )
