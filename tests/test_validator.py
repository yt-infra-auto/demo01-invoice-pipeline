"""Automated pytest suite for validation, Vision OCR fallback, idempotency, quarantine, and API security."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import httpx
import pypdf
import pytest
from fastapi.testclient import TestClient

from extractor.llm_client import extract_invoice_fields
from extractor.main import app
from extractor.validator import InvoiceData, validate_invoice
from scripts.run_local_pipeline import process_files

client = TestClient(app)


def _make_blank_pdf_bytes(num_pages: int = 1) -> bytes:
    """Create a valid blank PDF with no text layer using pypdf (BSD-3-Clause)."""
    writer = pypdf.PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _valid_invoice_data(**overrides) -> InvoiceData:
    base = {
        "vendor_name": "株式会社クラウドインフラ東京",
        "invoice_number": "INV-2026-1201",
        "invoice_date": "2026-12-01",
        "due_date": "2026-12-31",
        "invoice_reg_number": "T1234567890123",
        "subtotal": 100000,
        "tax": 10000,
        "total": 110000,
    }
    base.update(overrides)
    return InvoiceData(**base)


class TestDeterministicValidator:
    def test_valid_invoice_passes(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(),
            text_length=250,
            filename="sample_01_valid.pdf",
            provider="mock",
        )
        assert result.status == "OK"
        assert result.reasons == []
        assert result.discrepancy == 0
        assert result.data.total == 110000

    def test_valid_reduced_and_mixed_tax_rates_pass(self) -> None:
        # 8% reduced rate
        res_8 = validate_invoice(
            _valid_invoice_data(subtotal=100000, tax=8000, total=108000),
            text_length=250,
        )
        assert res_8.status == "OK"
        # Mixed 8%/10% rate
        res_mix = validate_invoice(
            _valid_invoice_data(subtotal=100000, tax=9000, total=109000),
            text_length=250,
        )
        assert res_mix.status == "OK"

    def test_tax_rate_mismatch_10000_plus_777_held_for_review(self) -> None:
        """Subtotal 10,000 + Tax 777 = Total 10,777 passes sum check but MUST fail tax_rate_mismatch."""
        result = validate_invoice(
            _valid_invoice_data(subtotal=10000, tax=777, total=10777),
            text_length=250,
            filename="bad_tax_rate.pdf",
        )
        assert result.status == "NEEDS_REVIEW"
        assert result.discrepancy == 0
        assert "tax_rate_mismatch" in result.reasons

    def test_tax_rate_above_10_percent_held_for_review(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(subtotal=10000, tax=1200, total=11200),
            text_length=250,
        )
        assert result.status == "NEEDS_REVIEW"
        assert "tax_rate_mismatch" in result.reasons

    def test_date_order_reversed_held_for_review(self) -> None:
        """issue_date > due_date MUST be flagged as NEEDS_REVIEW."""
        result = validate_invoice(
            _valid_invoice_data(invoice_date="2026-12-31", due_date="2026-12-01"),
            text_length=250,
            filename="reversed_dates.pdf",
        )
        assert result.status == "NEEDS_REVIEW"
        assert "DATE_ORDER_INVALID" in result.reasons

    def test_same_issue_and_due_date_allowed(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(invoice_date="2026-12-31", due_date="2026-12-31"),
            text_length=250,
        )
        assert result.status == "OK"

    def test_calc_mismatch_detected(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(subtotal=100000, tax=10000, total=115000),
            text_length=250,
            filename="sample_02_calc_error.pdf",
        )
        assert result.status == "NEEDS_REVIEW"
        assert "CALC_MISMATCH" in result.reasons
        assert result.discrepancy == 5000

    @pytest.mark.parametrize(
        "bad_tnum",
        [
            "T12345678",
            "T12345678901234",
            "1234567890123",
            "t1234567890123",
            "T1234-5678-90123",
            "T123456789012A",
        ],
    )
    def test_invalid_t_number_detected(self, bad_tnum: str) -> None:
        result = validate_invoice(
            _valid_invoice_data(invoice_reg_number=bad_tnum),
            text_length=250,
            filename="sample_03_invalid_tnum.pdf",
        )
        assert result.status == "NEEDS_REVIEW"
        assert "INVALID_T_NUMBER" in result.reasons

    def test_scan_pdf_detected_when_text_too_short(self) -> None:
        result = validate_invoice(
            InvoiceData(),
            text_length=5,
            min_text_chars=40,
            filename="scanned_receipt.pdf",
            extraction_method="none",
        )
        assert result.status == "NEEDS_REVIEW"
        assert result.reasons == ["SCAN_PDF_DETECTED"]
        assert result.discrepancy is None

    @pytest.mark.parametrize(
        "missing_field",
        [
            "vendor_name",
            "invoice_date",
            "due_date",
            "invoice_reg_number",
            "subtotal",
            "tax",
            "total",
        ],
    )
    def test_missing_required_field_detected(self, missing_field: str) -> None:
        result = validate_invoice(
            _valid_invoice_data(**{missing_field: None}),
            text_length=250,
            filename="missing_field.pdf",
        )
        assert result.status == "NEEDS_REVIEW"
        assert f"MISSING_REQUIRED_FIELD:{missing_field}" in result.reasons

    def test_invalid_date_format_detected(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(invoice_date="2026-02-30", due_date="2026/12/31"),
            text_length=250,
        )
        assert result.status == "NEEDS_REVIEW"
        assert "INVALID_DATE_FORMAT:invoice_date" in result.reasons
        assert "INVALID_DATE_FORMAT:due_date" in result.reasons

    def test_multiple_errors_accumulated(self) -> None:
        result = validate_invoice(
            _valid_invoice_data(invoice_reg_number="T999", total=120000),
            text_length=250,
        )
        assert result.status == "NEEDS_REVIEW"
        assert "INVALID_T_NUMBER" in result.reasons
        assert "CALC_MISMATCH" in result.reasons
        assert result.discrepancy == 10000


class TestMockLLMAndAPI:
    def test_mock_parser_extracts_japanese_text(self) -> None:
        sample_text = (
            "請求書\n"
            "請求書番号: INV-2026-1201\n"
            "取引先名: 株式会社クラウドインフラ東京\n"
            "請求日: 2026-12-01\n"
            "支払期日: 2026-12-31\n"
            "インボイス登録番号: T1234567890123\n"
            "税抜金額: 100,000円\n"
            "消費税額: 10,000円\n"
            "税込合計: 110,000円\n"
        )
        parsed, provider = extract_invoice_fields(sample_text, provider="mock")
        assert provider == "mock"
        assert parsed.vendor_name == "株式会社クラウドインフラ東京"
        assert parsed.invoice_number == "INV-2026-1201"
        assert parsed.invoice_reg_number == "T1234567890123"
        assert parsed.subtotal == 100000
        assert parsed.tax == 10000
        assert parsed.total == 110000

    def test_health_endpoint(self) -> None:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert "provider" in body
        assert isinstance(body["demo_mode"], bool)

    def test_extract_endpoint_detects_blank_scan_pdf(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MOCK_VISION_OCR_TEXT", raising=False)
        pdf_bytes = _make_blank_pdf_bytes(1)

        resp = client.post(
            "/extract",
            files={"file": ("scan_only.pdf", pdf_bytes, "application/pdf")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "NEEDS_REVIEW"
        assert body["reasons"] == ["SCAN_PDF_DETECTED"]
        assert body["extraction_method"] == "none"

    def test_extract_endpoint_vision_ocr_fallback_via_pypdfium2(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Blank-text PDF triggers pypdfium2 rasterization -> Vision OCR fallback."""
        monkeypatch.setenv("LLM_PROVIDER", "mock")
        monkeypatch.setenv(
            "MOCK_VISION_OCR_TEXT",
            (
                "請求書番号: INV-SCAN-001\n"
                "取引先名: 株式会社スキャン商事\n"
                "請求日: 2026-12-05\n"
                "支払期日: 2026-12-31\n"
                "インボイス登録番号: T1111222233334\n"
                "税抜金額: 50,000円\n"
                "消費税額: 5,000円\n"
                "税込合計: 55,000円\n"
            ),
        )
        pdf_bytes = _make_blank_pdf_bytes(1)

        resp = client.post(
            "/extract",
            files={"file": ("scanned_invoice.pdf", pdf_bytes, "application/pdf")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "OK"
        assert body["extraction_method"] == "vision_ocr"
        assert body["data"]["vendor_name"] == "株式会社スキャン商事"
        assert body["data"]["total"] == 55000

    def test_extract_rejects_oversized_pdf_and_too_many_pages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAX_PDF_BYTES", "100")
        resp_big = client.post(
            "/extract",
            files={"file": ("huge.pdf", b"%PDF-1.4 " + b"0" * 200, "application/pdf")},
        )
        assert resp_big.status_code == 413

        monkeypatch.setenv("MAX_PDF_BYTES", str(10 * 1024 * 1024))
        monkeypatch.setenv("MAX_PDF_PAGES", "2")
        pdf_3pages = _make_blank_pdf_bytes(3)
        resp_pages = client.post(
            "/extract",
            files={"file": ("three_pages.pdf", pdf_3pages, "application/pdf")},
        )
        assert resp_pages.status_code == 400

    def test_mock_slack_disabled_by_default_and_enabled_in_demo_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OUTBOX_DIR", str(tmp_path))
        payload = {
            "text": "Test Alert",
            "attachments": [
                {
                    "color": "#D93025",
                    "title": "sample_02_calc_error.pdf",
                    "fields": [{"title": "異常理由コード", "value": "CALC_MISMATCH"}],
                }
            ],
        }

        monkeypatch.setenv("DEMO_MODE", "false")
        assert client.post("/mock-slack", json=payload).status_code == 403
        assert client.get("/mock-slack/alerts").status_code == 403

        monkeypatch.setenv("DEMO_MODE", "true")
        resp = client.post("/mock-slack", json=payload)
        assert resp.status_code == 200
        alerts_resp = client.get("/mock-slack/alerts")
        assert alerts_resp.status_code == 200
        assert alerts_resp.json()["count"] == 1
        alerts_log = tmp_path / "alerts.log"
        assert alerts_log.exists()
        assert "CALC_MISMATCH" in alerts_log.read_text(encoding="utf-8")


class TestIdempotencyAndQuarantine:
    def _inprocess_client(self) -> TestClient:
        return TestClient(app)

    def test_duplicate_valid_pdf_records_only_one_csv_row_even_after_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Submitting the same valid PDF twice (and after deleting processed_ledger.json) writes 1 row."""
        monkeypatch.setenv("LLM_PROVIDER", "mock")
        monkeypatch.setenv("DEMO_MODE", "true")
        monkeypatch.setenv("OUTBOX_DIR", str(tmp_path))

        sample_valid = Path(__file__).resolve().parent.parent / "samples" / "sample_01_valid.pdf"
        assert sample_valid.exists(), "Run generate_sample_pdfs.py first"

        # Also create a byte-modified copy (appended PDF comment -> different SHA-256, same doc_key)
        resaved_copy = tmp_path / "sample_01_resaved.pdf"
        resaved_copy.write_bytes(sample_valid.read_bytes() + b"\n%resaved\n")

        with self._inprocess_client() as inproc:
            # 1st submission -> OK, 1 row written
            res1 = process_files(
                [sample_valid],
                api_url="http://testserver",
                slack_webhook_url="http://testserver/mock-slack",
                outbox_dir=tmp_path,
                http_client=inproc,
            )
            assert res1[0]["status"] == "OK"

            # 2nd consecutive submission -> SKIPPED_DUPLICATE
            res2 = process_files(
                [sample_valid],
                api_url="http://testserver",
                slack_webhook_url="http://testserver/mock-slack",
                outbox_dir=tmp_path,
                http_client=inproc,
            )
            assert res2[0]["status"] == "SKIPPED_DUPLICATE"

            # Simulate interruption/restart where processed_ledger.json was lost
            (tmp_path / "processed_ledger.json").unlink()
            res3 = process_files(
                [sample_valid],
                api_url="http://testserver",
                slack_webhook_url="http://testserver/mock-slack",
                outbox_dir=tmp_path,
                http_client=inproc,
            )
            assert res3[0]["status"] == "SKIPPED_DUPLICATE"

            # Different bytes (different SHA-256) but identical normalized doc_key -> SKIPPED_DUPLICATE
            res4 = process_files(
                [resaved_copy],
                api_url="http://testserver",
                slack_webhook_url="http://testserver/mock-slack",
                outbox_dir=tmp_path,
                http_client=inproc,
            )
            assert res4[0]["status"] == "SKIPPED_DUPLICATE"

        ledger_csv = tmp_path / "ledger.csv"
        assert ledger_csv.exists()
        with ledger_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 1
        assert rows[0]["vendor_name"] == "株式会社クラウドインフラ東京"
        assert rows[0]["total"] == "110000"

    def test_abnormal_pdf_copied_to_quarantine_with_manifests(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """NEEDS_REVIEW PDFs are physically copied to quarantine/ with JSON + CSV manifests."""
        monkeypatch.setenv("LLM_PROVIDER", "mock")
        monkeypatch.setenv("DEMO_MODE", "true")
        monkeypatch.setenv("OUTBOX_DIR", str(tmp_path))

        samples_dir = Path(__file__).resolve().parent.parent / "samples"
        bad_calc = samples_dir / "sample_02_calc_error.pdf"
        bad_tnum = samples_dir / "sample_03_invalid_tnum.pdf"
        assert bad_calc.exists() and bad_tnum.exists()

        with self._inprocess_client() as inproc:
            results = process_files(
                [bad_calc, bad_tnum],
                api_url="http://testserver",
                slack_webhook_url="http://testserver/mock-slack",
                outbox_dir=tmp_path,
                http_client=inproc,
            )

        assert all(r["status"] == "NEEDS_REVIEW" for r in results)
        q_dir = tmp_path / "quarantine"
        assert (q_dir / "sample_02_calc_error.pdf").exists()
        assert (q_dir / "sample_03_invalid_tnum.pdf").exists()

        manifest_json = q_dir / "quarantine_manifest.json"
        manifest_csv = q_dir / "quarantine_manifest.csv"
        assert manifest_json.exists()
        assert manifest_csv.exists()

        entries = json.loads(manifest_json.read_text(encoding="utf-8"))
        assert len(entries) == 2
        by_name = {e["filename"]: e for e in entries}
        assert "CALC_MISMATCH" in by_name["sample_02_calc_error.pdf"]["reasons"]
        assert "INVALID_T_NUMBER" in by_name["sample_03_invalid_tnum.pdf"]["reasons"]

        with manifest_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            csv_rows = list(csv.DictReader(fh))
        assert len(csv_rows) == 2
        assert not (tmp_path / "ledger.csv").exists()
