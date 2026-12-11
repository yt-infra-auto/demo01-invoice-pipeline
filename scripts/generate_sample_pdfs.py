"""Generate 3 Japanese sample invoice PDFs into ./samples/ without AGPL dependencies.

Uses ReportLab (BSD license) to render clean Japanese PDFs and pypdf (BSD-3-Clause)
to verify extracted Japanese text layer without mojibake.

Generated files:
  1. sample_01_valid.pdf        - Valid invoice (subtotal 100,000 + tax 10,000 = total 110,000, valid T-number)
  2. sample_02_calc_error.pdf   - Calculation mismatch (subtotal 100,000 + tax 10,000 != total 115,000)
  3. sample_03_invalid_tnum.pdf - Invalid Japanese invoice registration number (short T-number: T12345678)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pypdf
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"

FONT_CANDIDATES: tuple[str, ...] = (
    # Windows standard Japanese TrueType fonts/collections
    r"C:\Windows\Fonts\BIZ-UDGothicR.ttc",
    r"C:\Windows\Fonts\meiryo.ttc",
    r"C:\Windows\Fonts\YuGothR.ttc",
    r"C:\Windows\Fonts\msgothic.ttc",
    # Linux / Docker Noto CJK fallbacks
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
)

SAMPLE_INVOICES: list[dict[str, Any]] = [
    {
        "filename": "sample_01_valid.pdf",
        "invoice_no": "INV-2026-1201",
        "vendor_name": "株式会社クラウドインフラ東京",
        "client_name": "株式会社テスト商事 御中",
        "invoice_date": "2026-12-01",
        "due_date": "2026-12-31",
        "invoice_reg_number": "T1234567890123",
        "items": [
            ("オンプレミス自動化基盤 設計・構築費用", "1式", "80,000円"),
            ("Docker / n8n 運用監視初期設定", "1式", "20,000円"),
        ],
        "subtotal": "100,000円",
        "tax": "10,000円",
        "total": "110,000円",
        "note": "正常ケース：税抜100,000円＋消費税10,000円＝税込合計110,000円（適格請求書）",
    },
    {
        "filename": "sample_02_calc_error.pdf",
        "invoice_no": "INV-2026-1202",
        "vendor_name": "株式会社サンプル商事",
        "client_name": "株式会社テスト商事 御中",
        "invoice_date": "2026-12-02",
        "due_date": "2026-12-31",
        "invoice_reg_number": "T9876543210987",
        "items": [
            ("サーバー保守サポート（12月分）", "1式", "60,000円"),
            ("ネットワーク機器点検費用", "1式", "40,000円"),
        ],
        "subtotal": "100,000円",
        "tax": "10,000円",
        "total": "115,000円",
        "note": "異常ケース：税込合計が5,000円過大計上（本来110,000円のところ115,000円）",
    },
    {
        "filename": "sample_03_invalid_tnum.pdf",
        "invoice_no": "INV-2026-1203",
        "vendor_name": "合同会社テストデザイン",
        "client_name": "株式会社テスト商事 御中",
        "invoice_date": "2026-12-03",
        "due_date": "2026-12-31",
        "invoice_reg_number": "T12345678",
        "items": [
            ("UIデザイン・LP制作サポート", "1式", "50,000円"),
        ],
        "subtotal": "50,000円",
        "tax": "5,000円",
        "total": "55,000円",
        "note": "異常ケース：インボイス登録番号が8桁で桁不足（正しくはT+13桁）",
    },
]


def find_japanese_font() -> Path:
    """Locate an installed Japanese-capable TrueType font."""
    env_font = os.getenv("JP_FONT_PATH", "").strip()
    if env_font and Path(env_font).is_file():
        return Path(env_font)

    for candidate in FONT_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            return path

    raise FileNotFoundError(
        "No Japanese font found. Set JP_FONT_PATH or install Noto Sans CJK / Windows Japanese fonts."
    )


def _register_jp_font(font_path: Path) -> str:
    font_name = "DemoJPFont"
    if font_name in pdfmetrics.getRegisteredFontNames():
        return font_name
    if font_path.suffix.lower() == ".ttc":
        pdfmetrics.registerFont(TTFont(font_name, str(font_path), subfontIndex=0))
    else:
        pdfmetrics.registerFont(TTFont(font_name, str(font_path)))
    return font_name


def render_invoice_pdf(spec: dict[str, Any], font_path: Path, output_path: Path) -> str:
    """Render a Japanese invoice PDF with ReportLab and verify extracted text via pypdf."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    font_name = _register_jp_font(font_path)
    width, height = A4  # 595.27 x 841.89 pt

    c = canvas.Canvas(str(output_path), pagesize=A4)
    c.setAuthor("")
    c.setCreator("demo01_invoice_pipeline")
    c.setTitle(f"Invoice {spec['invoice_no']}")

    def y_top(pt_from_top: float) -> float:
        return height - pt_from_top

    # Header bar
    c.setFillColorRGB(0.12, 0.23, 0.37)
    c.rect(40, y_top(86), 515, 46, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont(font_name, 20)
    c.drawString(56, y_top(70), "請 求 書  (INVOICE)")

    # Metadata block
    y = 118
    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.setFont(font_name, 11)
    meta_lines = [
        f"請求書番号: {spec['invoice_no']}",
        f"宛先: {spec['client_name']}",
        f"取引先名: {spec['vendor_name']}",
        f"請求日: {spec['invoice_date']}",
        f"支払期日: {spec['due_date']}",
        f"インボイス登録番号: {spec['invoice_reg_number']}",
    ]
    for line in meta_lines:
        c.drawString(48, y_top(y), line)
        y += 22

    # Divider
    y += 10
    c.setStrokeColorRGB(0.75, 0.78, 0.82)
    c.setLineWidth(1)
    c.line(40, y_top(y), 555, y_top(y))
    y += 26

    # Line items header
    c.setFillColorRGB(0.92, 0.94, 0.96)
    c.rect(40, y_top(y + 10), 515, 26, fill=1, stroke=0)
    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.setFont(font_name, 10)
    c.drawString(50, y_top(y), "品目・内容")
    c.drawString(360, y_top(y), "数量")
    c.drawString(450, y_top(y), "金額（税抜）")
    y += 28

    c.setFillColorRGB(0.15, 0.15, 0.15)
    for name, qty, amount in spec["items"]:
        c.drawString(50, y_top(y), name)
        c.drawString(360, y_top(y), qty)
        c.drawString(450, y_top(y), amount)
        y += 22

    # Totals summary box
    y += 18
    c.setStrokeColorRGB(0.2, 0.3, 0.45)
    c.setLineWidth(1.2)
    c.rect(280, y_top(y + 78), 275, 90, fill=0, stroke=1)
    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.setFont(font_name, 11)
    c.drawString(296, y_top(y + 10), f"税抜金額: {spec['subtotal']}")
    c.drawString(296, y_top(y + 34), f"消費税額: {spec['tax']}")
    c.setFillColorRGB(0.12, 0.23, 0.37)
    c.setFont(font_name, 13)
    c.drawString(296, y_top(y + 60), f"税込合計: {spec['total']}")

    # Footer / note
    c.setStrokeColorRGB(0.8, 0.8, 0.8)
    c.setLineWidth(0.8)
    c.line(40, y_top(740), 555, y_top(740))
    c.setFillColorRGB(0.35, 0.35, 0.35)
    c.setFont(font_name, 9)
    c.drawString(48, y_top(764), f"備考: {spec['note']}")

    c.showPage()
    c.save()

    # Self-verify Japanese text extraction via pypdf
    reader = pypdf.PdfReader(str(output_path))
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)

    required_tokens = [spec["vendor_name"], spec["invoice_reg_number"], "税抜金額", "税込合計"]
    for token in required_tokens:
        if token not in extracted:
            raise RuntimeError(
                f"Japanese text verification failed for {output_path.name}: missing '{token}'"
            )

    return extracted


def generate_all(output_dir: Path = SAMPLES_DIR) -> list[Path]:
    """Generate all 3 sample PDFs and return their file paths."""
    font_path = find_japanese_font()
    print(f"[INFO] Using Japanese font: {font_path}")
    generated: list[Path] = []
    for spec in SAMPLE_INVOICES:
        out_path = output_dir / spec["filename"]
        extracted = render_invoice_pdf(spec, font_path, out_path)
        generated.append(out_path)
        print(
            f"[OK] Generated {out_path.name} ({out_path.stat().st_size:,} bytes, "
            f"verified text={len(extracted)} chars)"
        )
    return generated


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    generate_all()
