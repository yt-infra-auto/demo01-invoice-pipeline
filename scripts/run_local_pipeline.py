"""Local pipeline runner mirroring the n8n workflow 1:1.

Executes the end-to-end flow against extractor-api (Docker or local uvicorn):
  1. Reads PDFs from ./inbox (or paths passed via CLI) and computes SHA-256 hash
  2. Checks processed_ledger.json + ledger.csv to prevent double-booking on re-runs/restarts
  3. POSTs each PDF to /extract with exponential backoff retry (max 3 attempts)
  4. On unrecoverable timeout/5xx/connection failure -> appends JSONL to ./outbox/dead_letter.jsonl
  5. On status == "OK" -> idempotently appends 1 row to ./outbox/ledger.csv (UTF-8 BOM)
     and atomically updates ./outbox/processed_ledger.json
  6. On status == "NEEDS_REVIEW" -> copies original PDF to <outbox>/quarantine/,
     writes quarantine_manifest.json & quarantine_manifest.csv, and sends alert webhook
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from extractor.validator import InvoiceData, compute_normalized_doc_key

load_dotenv(PROJECT_ROOT / ".env", override=False)

CSV_HEADERS = [
    "processed_at",
    "filename",
    "file_sha256",
    "doc_key",
    "status",
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "invoice_reg_number",
    "subtotal",
    "tax",
    "total",
    "discrepancy",
    "extraction_method",
    "provider",
]

QUARANTINE_CSV_HEADERS = [
    "quarantined_at",
    "filename",
    "quarantined_path",
    "file_sha256",
    "status",
    "reasons",
    "discrepancy",
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "invoice_reg_number",
    "subtotal",
    "tax",
    "total",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(target: Path, content: str, *, encoding: str = "utf-8") -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(content)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def load_processed_ledger(outbox_dir: Path) -> dict[str, dict[str, Any]]:
    ledger_json = outbox_dir / "processed_ledger.json"
    if not ledger_json.exists():
        return {"by_sha256": {}, "by_doc_key": {}}
    try:
        raw = json.loads(ledger_json.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "by_sha256": dict(raw.get("by_sha256") or {}),
                "by_doc_key": dict(raw.get("by_doc_key") or {}),
            }
    except Exception:
        pass
    return {"by_sha256": {}, "by_doc_key": {}}


def save_processed_ledger(outbox_dir: Path, state: dict[str, dict[str, Any]]) -> Path:
    ledger_json = outbox_dir / "processed_ledger.json"
    _atomic_write_text(ledger_json, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return ledger_json


def _read_existing_csv_keys(ledger_path: Path) -> tuple[set[str], set[str]]:
    """Inspect existing ledger.csv for recorded file_sha256 and doc_key values."""
    sha_set: set[str] = set()
    doc_keys: set[str] = set()
    if not ledger_path.exists() or ledger_path.stat().st_size == 0:
        return sha_set, doc_keys
    with ledger_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            sha = (row.get("file_sha256") or "").strip()
            dk = (row.get("doc_key") or "").strip()
            if sha:
                sha_set.add(sha)
            if dk:
                doc_keys.add(dk)
            else:
                # Backward-compatible reconstruction if older CSV lacked doc_key
                rebuilt = compute_normalized_doc_key(
                    InvoiceData(
                        vendor_name=row.get("vendor_name") or None,
                        invoice_number=row.get("invoice_number") or None,
                        invoice_date=row.get("invoice_date") or None,
                        due_date=row.get("due_date") or None,
                        invoice_reg_number=row.get("invoice_reg_number") or None,
                        subtotal=int(row["subtotal"]) if (row.get("subtotal") or "").lstrip("-").isdigit() else None,
                        tax=int(row["tax"]) if (row.get("tax") or "").lstrip("-").isdigit() else None,
                        total=int(row["total"]) if (row.get("total") or "").lstrip("-").isdigit() else None,
                    )
                )
                if rebuilt:
                    doc_keys.add(rebuilt)
    return sha_set, doc_keys


def _resolve_doc_key(result: dict[str, Any]) -> str:
    existing = str(result.get("doc_key") or "").strip()
    if existing:
        return existing
    data = result.get("data") or {}
    return compute_normalized_doc_key(InvoiceData.model_validate(data))


def append_dead_letter(
    outbox_dir: Path,
    filename: str,
    error_msg: str,
    attempts: int,
    *,
    stage: str = "extract",
) -> None:
    outbox_dir.mkdir(parents=True, exist_ok=True)
    dlq_path = outbox_dir / "dead_letter.jsonl"
    record = {
        "timestamp": _now_iso(),
        "stage": stage,
        "filename": filename,
        "attempts": attempts,
        "error": error_msg,
    }
    with dlq_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_ledger_csv(
    outbox_dir: Path,
    result: dict[str, Any],
    *,
    file_sha256: str = "",
) -> tuple[Path, bool]:
    """Idempotently append a validated OK invoice to UTF-8 BOM CSV + processed_ledger.json.

    Returns (ledger_path, written):
      - written == True if a new row was written
      - written == False if skipped as duplicate (matching file_sha256 or normalized doc_key)
    """
    outbox_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = outbox_dir / "ledger.csv"
    sha = (file_sha256 or str(result.get("file_sha256") or "")).strip()
    doc_key = _resolve_doc_key(result)

    state = load_processed_ledger(outbox_dir)
    csv_shas, csv_doc_keys = _read_existing_csv_keys(ledger_path)

    is_dup_sha = bool(sha and (sha in state["by_sha256"] or sha in csv_shas))
    is_dup_key = bool(doc_key and (doc_key in state["by_doc_key"] or doc_key in csv_doc_keys))

    if is_dup_sha or is_dup_key:
        # Self-heal processed_ledger.json if CSV had the row after a mid-run crash
        entry = {
            "recorded_at": _now_iso(),
            "filename": result.get("filename", ""),
            "file_sha256": sha,
            "doc_key": doc_key,
        }
        changed = False
        if sha and sha not in state["by_sha256"]:
            state["by_sha256"][sha] = entry
            changed = True
        if doc_key and doc_key not in state["by_doc_key"]:
            state["by_doc_key"][doc_key] = entry
            changed = True
        if changed:
            save_processed_ledger(outbox_dir, state)
        return ledger_path, False

    is_new = not ledger_path.exists() or ledger_path.stat().st_size == 0
    now_str = _now_iso()
    data = result.get("data") or {}
    row = [
        now_str,
        result.get("filename", ""),
        sha,
        doc_key,
        result.get("status", ""),
        data.get("vendor_name") or "",
        data.get("invoice_number") or "",
        data.get("invoice_date") or "",
        data.get("due_date") or "",
        data.get("invoice_reg_number") or "",
        data.get("subtotal") if data.get("subtotal") is not None else "",
        data.get("tax") if data.get("tax") is not None else "",
        data.get("total") if data.get("total") is not None else "",
        result.get("discrepancy") if result.get("discrepancy") is not None else "",
        result.get("extraction_method", "text_layer"),
        result.get("provider", ""),
    ]

    encoding = "utf-8-sig" if is_new else "utf-8"
    with ledger_path.open("a", encoding=encoding, newline="") as fh:
        writer = csv.writer(fh)
        if is_new:
            writer.writerow(CSV_HEADERS)
        writer.writerow(row)

    entry = {
        "recorded_at": now_str,
        "filename": result.get("filename", ""),
        "file_sha256": sha,
        "doc_key": doc_key,
    }
    if sha:
        state["by_sha256"][sha] = entry
    if doc_key:
        state["by_doc_key"][doc_key] = entry
    save_processed_ledger(outbox_dir, state)

    return ledger_path, True


def quarantine_pdf(
    pdf_path: Path,
    result: dict[str, Any],
    *,
    quarantine_dir: Path,
    file_sha256: str = "",
) -> Path:
    """Copy a NEEDS_REVIEW PDF into quarantine/ and update JSON + CSV manifests."""
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    sha = (file_sha256 or str(result.get("file_sha256") or "")).strip()
    if not sha and pdf_path.exists():
        sha = compute_file_sha256(pdf_path)

    dest_path = quarantine_dir / pdf_path.name
    if pdf_path.resolve() != dest_path.resolve():
        shutil.copy2(pdf_path, dest_path)

    data = result.get("data") or {}
    reasons = result.get("reasons") or []
    entry = {
        "quarantined_at": _now_iso(),
        "filename": pdf_path.name,
        "quarantined_path": str(dest_path),
        "file_sha256": sha,
        "status": result.get("status", "NEEDS_REVIEW"),
        "reasons": reasons,
        "discrepancy": result.get("discrepancy"),
        "vendor_name": data.get("vendor_name"),
        "invoice_number": data.get("invoice_number"),
        "invoice_date": data.get("invoice_date"),
        "due_date": data.get("due_date"),
        "invoice_reg_number": data.get("invoice_reg_number"),
        "subtotal": data.get("subtotal"),
        "tax": data.get("tax"),
        "total": data.get("total"),
    }

    manifest_json_path = quarantine_dir / "quarantine_manifest.json"
    entries: list[dict[str, Any]] = []
    if manifest_json_path.exists():
        try:
            loaded = json.loads(manifest_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                entries = loaded
        except Exception:
            entries = []

    # Upsert by file_sha256 (or filename if sha unavailable) to keep manifest clean on retries
    key_match = False
    for idx, existing in enumerate(entries):
        if (sha and existing.get("file_sha256") == sha) or (
            not sha and existing.get("filename") == pdf_path.name
        ):
            entries[idx] = entry
            key_match = True
            break
    if not key_match:
        entries.append(entry)

    _atomic_write_text(manifest_json_path, json.dumps(entries, ensure_ascii=False, indent=2) + "\n")

    # Also write UTF-8 BOM CSV manifest for accounting staff opening in Excel
    manifest_csv_path = quarantine_dir / "quarantine_manifest.csv"
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(QUARANTINE_CSV_HEADERS)
    for item in entries:
        writer.writerow(
            [
                item.get("quarantined_at", ""),
                item.get("filename", ""),
                item.get("quarantined_path", ""),
                item.get("file_sha256", ""),
                item.get("status", "NEEDS_REVIEW"),
                "; ".join(item.get("reasons") or []),
                item.get("discrepancy") if item.get("discrepancy") is not None else "",
                item.get("vendor_name") or "",
                item.get("invoice_number") or "",
                item.get("invoice_date") or "",
                item.get("due_date") or "",
                item.get("invoice_reg_number") or "",
                item.get("subtotal") if item.get("subtotal") is not None else "",
                item.get("tax") if item.get("tax") is not None else "",
                item.get("total") if item.get("total") is not None else "",
            ]
        )
    _atomic_write_text(manifest_csv_path, buf.getvalue(), encoding="utf-8-sig")
    return dest_path


def build_slack_alert_payload(result: dict[str, Any], *, quarantined_path: Optional[Path] = None) -> dict[str, Any]:
    """Build Slack Incoming Webhook payload with red attachment for NEEDS_REVIEW."""
    data = result.get("data", {})
    filename = result.get("filename", "unknown.pdf")
    reasons = result.get("reasons", [])
    discrepancy = result.get("discrepancy")
    discrepancy_str = (
        f"{discrepancy:+,d} 円" if isinstance(discrepancy, int) and discrepancy != 0 else "該当なし / 0 円"
    )
    amounts_str = (
        f"税抜: {data.get('subtotal')} / 税: {data.get('tax')} / 税込合計: {data.get('total')}"
    )
    fields = [
        {"title": "異常理由コード", "value": ", ".join(reasons) or "UNKNOWN", "short": False},
        {"title": "取引先名", "value": str(data.get("vendor_name") or "未取得"), "short": True},
        {"title": "差異金額", "value": discrepancy_str, "short": True},
        {"title": "インボイス番号", "value": str(data.get("invoice_reg_number") or "未取得"), "short": True},
        {"title": "抽出金額", "value": amounts_str, "short": False},
    ]
    if quarantined_path is not None:
        fields.append({"title": "隔離先ファイル", "value": str(quarantined_path), "short": False})

    return {
        "text": f"🚨 請求書異常検知 (NEEDS_REVIEW): `{filename}`",
        "attachments": [
            {
                "color": "#D93025",
                "title": f"要確認ファイル: {filename}",
                "fields": fields,
                "footer": "demo01_invoice_pipeline | Deterministic Validator",
            }
        ],
    }


def post_extract_with_retry(
    client: httpx.Client,
    api_url: str,
    pdf_path: Path,
    *,
    max_retries: int = 3,
    base_backoff_sec: float = 1.0,
) -> tuple[dict[str, Any], int]:
    """POST PDF to /extract with exponential backoff retry on timeout or 5xx.

    Returns (json_response, attempts_used).
    """
    last_error = ""
    attempts_used = 0
    for attempt in range(1, max_retries + 1):
        attempts_used = attempt
        try:
            with pdf_path.open("rb") as fh:
                response = client.post(
                    f"{api_url.rstrip('/')}/extract",
                    files={"file": (pdf_path.name, fh, "application/pdf")},
                    timeout=30.0,
                )
            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            else:
                response.raise_for_status()
                return response.json(), attempts_used
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_error = str(exc)
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                raise RuntimeError(f"Non-retryable HTTP {exc.response.status_code}: {exc}") from exc

        if attempt < max_retries:
            delay = base_backoff_sec * (2 ** (attempt - 1))
            print(
                f"[WARN] Attempt {attempt}/{max_retries} failed for {pdf_path.name} ({last_error}). "
                f"Retrying in {delay:.1f}s..."
            )
            time.sleep(delay)

    raise RuntimeError(f"Exhausted {attempts_used} retries: {last_error}")


def process_files(
    pdf_paths: list[Path],
    *,
    api_url: str,
    slack_webhook_url: Optional[str],
    outbox_dir: Path,
    quarantine_dir: Optional[Path] = None,
    http_client: Optional[httpx.Client] = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    q_dir = quarantine_dir or (outbox_dir / "quarantine")
    owns_client = http_client is None
    client = http_client or httpx.Client()
    try:
        for pdf_path in sorted(pdf_paths):
            print(f"\n[PROCESS] {pdf_path.name}")
            file_sha256 = compute_file_sha256(pdf_path)

            # Fast-path idempotency check before calling API
            state = load_processed_ledger(outbox_dir)
            csv_shas, _ = _read_existing_csv_keys(outbox_dir / "ledger.csv")
            if file_sha256 in state["by_sha256"] and file_sha256 in csv_shas:
                print(f"[SKIP-DUP] Already recorded in ledger (sha256={file_sha256[:12]}...): {pdf_path.name}")
                results.append(
                    {
                        "filename": pdf_path.name,
                        "file_sha256": file_sha256,
                        "status": "SKIPPED_DUPLICATE",
                    }
                )
                continue

            attempts_used = 1
            try:
                res, attempts_used = post_extract_with_retry(client, api_url, pdf_path)
            except Exception as exc:
                print(f"[DLQ] Failed to process {pdf_path.name} (attempts={attempts_used}): {exc}")
                append_dead_letter(outbox_dir, pdf_path.name, str(exc), attempts=attempts_used, stage="extract")
                results.append({"filename": pdf_path.name, "status": "DLQ", "error": str(exc)})
                continue

            res.setdefault("file_sha256", file_sha256)
            status = res.get("status")
            if status == "OK":
                ledger_path, written = append_ledger_csv(outbox_dir, res, file_sha256=file_sha256)
                if written:
                    print(
                        f"[OK] Recorded to {ledger_path} | vendor={res['data'].get('vendor_name')} "
                        f"| total={res['data'].get('total'):,}円"
                    )
                else:
                    print(
                        f"[SKIP-DUP] Duplicate invoice suppressed (doc_key={_resolve_doc_key(res)}): {pdf_path.name}"
                    )
                    res = {**res, "status": "SKIPPED_DUPLICATE"}
            else:
                q_path = quarantine_pdf(pdf_path, res, quarantine_dir=q_dir, file_sha256=file_sha256)
                res = {**res, "quarantined_path": str(q_path)}
                print(
                    f"[NEEDS_REVIEW] Quarantined to {q_path} | "
                    f"reasons={res.get('reasons')} | discrepancy={res.get('discrepancy')}"
                )
                if slack_webhook_url:
                    payload = build_slack_alert_payload(res, quarantined_path=q_path)
                    try:
                        resp = client.post(slack_webhook_url, json=payload, timeout=15.0)
                        resp.raise_for_status()
                        print(f"[ALERT] Sent alert to {slack_webhook_url}")
                    except Exception as alert_exc:
                        print(f"[WARN] Alert delivery failed for {pdf_path.name}: {alert_exc}")
                        append_dead_letter(
                            outbox_dir, pdf_path.name, str(alert_exc), attempts=1, stage="alert"
                        )
            results.append(res)
    finally:
        if owns_client:
            client.close()
    return results


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Run invoice PDF pipeline against extractor-api.")
    parser.add_argument(
        "--inbox",
        type=Path,
        default=PROJECT_ROOT / "inbox",
        help="Directory containing input PDF files (default: ./inbox)",
    )
    parser.add_argument(
        "--outbox",
        type=Path,
        default=PROJECT_ROOT / "outbox",
        help="Output directory for ledger.csv / processed_ledger.json / quarantine/ (default: ./outbox)",
    )
    parser.add_argument(
        "--quarantine-dir",
        type=Path,
        default=None,
        help="Optional override for quarantine folder (default: <outbox>/quarantine)",
    )
    parser.add_argument(
        "--api-url",
        default=os.getenv("LOCAL_API_URL", "http://127.0.0.1:18080"),
        help="Extractor API base URL (default: http://127.0.0.1:18080)",
    )
    parser.add_argument(
        "--slack-url",
        default=os.getenv("LOCAL_SLACK_URL", "http://127.0.0.1:18080/mock-slack"),
        help="Slack / mock-slack webhook URL (default: http://127.0.0.1:18080/mock-slack)",
    )
    args = parser.parse_args()

    pdf_files = sorted(args.inbox.glob("*.pdf"))
    if not pdf_files:
        print(f"[INFO] No PDF files found in {args.inbox}")
        sys.exit(0)

    process_files(
        pdf_files,
        api_url=args.api_url,
        slack_webhook_url=args.slack_url,
        outbox_dir=args.outbox,
        quarantine_dir=args.quarantine_dir,
    )


if __name__ == "__main__":
    main()
