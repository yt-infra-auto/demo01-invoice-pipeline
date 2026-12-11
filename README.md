# 請求書PDF 自動読取・二重チェック・異常隔離パイプライン (`demo01_invoice_pipeline`)

![Demo Preview](docs/demo01_preview.gif)

> **▶ [70秒デモ動画を見る (`docs/demo01_70s.mp4`)](docs/demo01_70s.mp4)**（ローカル検証環境でのE2E動作イメージ）

**MITライセンス・二重チェック（検算＋税率範囲＋日付前後関係＋T番号書式）・異常PDF隔離・冪等（重複記帳防止）設計**を備えた、B2B経理業務向けデモMVPです。  
「AIに読ませるだけ」にせず、**Pythonの自動ルールチェックを通過した伝票のみ記帳し、要確認PDFは原本を隔離フォルダへ退避する設計**としています。

> **重要（適用範囲と経理免責）**  
> 本ツールは「合意したPDF様式からの項目抽出」「`税抜 + 税 == 税込` 検算」「日本の消費税率妥当性（8%・10%・軽減税率混在の許容範囲）」「日付前後関係（`発行日 <= 支払期日`）」「インボイス登録番号の **T+13桁書式検査**」を機械判定します。  
> **最終的な税率適用判断・国税庁公表サイトでの登録有効性確認（国税庁API有効性照会はオプション対応）・経理承認は、お客様側の確認事項**となります。

---

## 1. システム構成図（データフロー・異常隔離・重複防止）

```mermaid
flowchart LR
    subgraph Input["1. 入力"]
        Inbox["ローカル投入フォルダ<br/>(./inbox/*.pdf)"]
        GDrive["Google Drive監視<br/>(環境別オプション実装)"]
    end

    subgraph Orchestrator["2. 実行ランナー / n8n (127.0.0.1:15678)"]
        Dedup["重複チェック<br/>(SHA-256 + 正規化伝票キー)"]
        Retry["HTTP POST /extract<br/>(最大3回リトライ)"]
        Branch{"判定 status"}
        DLQ["Dead Letter Queue<br/>(./outbox/dead_letter.jsonl)"]
    end

    subgraph Extractor["3. extractor-api / FastAPI (127.0.0.1:18080 / 非root)"]
        PDF["pypdf テキスト層抽出<br/>(10MB / 20頁上限)"]
        OCR["文字層不足時: pypdfium2 画像化<br/>-> マルチモーダルLLM Vision OCR"]
        LLM["構造化JSON抽出<br/>(local / mock / 商用API)"]
        Validator["Python自動チェック<br/>・税抜+税==税込 (CALC_MISMATCH)<br/>・税率8〜10%範囲 (tax_rate_mismatch)<br/>・発行日<=支払期日 (DATE_ORDER_INVALID)<br/>・T+13桁書式 (INVALID_T_NUMBER)"]
    end

    subgraph Output["4. 出力・隔離・通知"]
        Ledger["記帳出力 (OK / 冪等1行保証)<br/>./outbox/ledger.csv (UTF-8 BOM)<br/>+ processed_ledger.json"]
        Quarantine["要確認隔離 (NEEDS_REVIEW)<br/>./outbox/quarantine/<PDFコピー><br/>+ quarantine_manifest.json / .csv<br/>+ Slack等アラート通知"]
    end

    Inbox --> Dedup
    GDrive -.-> Dedup
    Dedup --> Retry
    Retry --> PDF
    PDF -- "文字層あり" --> LLM --> Validator
    PDF -- "文字層不足(スキャンPDF)" --> OCR --> Validator
    Validator --> Branch
    Retry -- "5xx / Timeout 失敗" --> DLQ
    Branch -- "status == OK" --> Ledger
    Branch -- "status == NEEDS_REVIEW" --> Quarantine
```

---

## 2. 主な設計特徴（P0セキュリティ・信頼性対策済み）

1. **商用利用しやすいMIT/BSD/Apache依存構成（AGPL依存ゼロ）**
   - リポジトリ直下に **MIT `LICENSE`** を配置。
   - AGPLライセンス依存を完全に排除し、テキスト層抽出は **`pypdf`（BSD-3-Clause）**、スキャンPDFのページ画像化は **`pypdfium2`（BSD/Apache-2.0）**＋**マルチモーダルLLM Vision OCR** で構成しています。
2. **二重チェック＋異常PDFの実フォルダ隔離**
   - 単純な `subtotal + tax == total` に加え、以下の異常をすべて `NEEDS_REVIEW` として保留します。
     - **消費税率妥当性チェック（`tax_rate_mismatch`）**：8%・10%・軽減税率混在の許容範囲 `[floor(subtotal*0.08)-1, ceil(subtotal*0.10)+1]` 外（例：税抜10,000円＋税777円＝10,777円）を自動検出。
     - **日付前後関係チェック（`DATE_ORDER_INVALID`）**：`invoice_date <= due_date` に違反する逆転日付を自動検出。
     - **T番号書式チェック（`INVALID_T_NUMBER`）**：`^T\d{13}$` の書式を検査（※国税庁Web-APIによる登録有効性照会はオプション実装）。
   - `NEEDS_REVIEW` 判定されたPDFは **`./outbox/quarantine/` フォルダへ実際にコピー隔離**し、異常理由付きの **`quarantine_manifest.json` / `quarantine_manifest.csv`** を出力します。
3. **二重記帳を防ぐ冪等（Idempotent）処理**
   - **PDFバイト列のSHA-256ハッシュ** および **正規化伝票キー（登録番号＋請求書番号＋発行日＋合計金額）** を `processed_ledger.json`（原子的書換）と `ledger.csv` 本体の双方で照合します。
   - 同一PDFを2回連続投入した場合や、CSV書込直後に中断・再開した場合でも、出力CSVには **必ず1行しか記帳されません**。
4. **安全なセキュリティ既定値**
   - `docker-compose.yml` のポート公開は **`127.0.0.1:18080:8000`（extractor-api）**・**`127.0.0.1:15678:5678`（n8n）** のループバック限定（`0.0.0.0` 禁止・既存8000番との競合回避）。
   - PDFアップロードに **サイズ上限（10MB）・ページ数上限（20頁）** を強制。
   - 無認証のローカル確認用 `/mock-slack` および `/mock-slack/alerts` は **`DEMO_MODE=true` 明示時のみ有効**（既定は `DEMO_MODE=false` でHTTP 403拒否）。
   - `n8n` イメージ（`1.88.0`）およびPython依存パッケージはすべてバージョン固定。

---

## 3. データ送信経路の違い（2つの構成オプション）

導入先企業のセキュリティ要件に応じて、以下の2構成から選択できます。

| 構成パターン | 設定 (`LLM_PROVIDER`) | 社外へのデータ送信 | ランニング費用の目安 | 特徴 |
|---|---|---|---|---|
| **① ローカルAI構成（完全閉域）** | `local`（自社Ollama/vLLM等）または `mock` | **外部送信ゼロ**（自社サーバー／PC内で完結） | サーバー／PC運用実費のみ | 機密規程で外部AI通信が禁止されている環境向け。スキャンOCRにはローカルVLM（例：`qwen2.5vl`）を使用。 |
| **② 商用クラウドLLM API構成** | `openai` / `anthropic` / `gemini`（有料枠） | **TLS暗号化送信あり**（抽出テキストまたはスキャン画像のみ送信。商用API規約によりモデル学習オフ設定） | 自社VPS実費 ＋ **API従量実費**（月数百円〜） | 高精度な日本語抽出・スキャンOCRを低初期費用で利用可能。※Geminiは必ず有料枠またはVertex AIを利用（無料枠キー使用禁止）。 |

> **n8nのGoogle Drive監視・Google Sheets連携について**：  
> `n8n/workflows/invoice_pipeline.json` 内のGoogle Driveトリガーは **環境別オプション実装**（既定無効）です。本番導入時は顧客環境のGoogle OAuth設定およびDriveファイルIDからバイナリを取得するダウンロードノードを個別実装します。

---

## 4. 想定効果の試算例（前提条件を明記したモデル試算）

月間 **150件** の請求書処理（受領確認・金額検算・T番号確認・台帳転記で **1件あたり平均4分**、異常確認発生率 **10%** を仮定）の試算例です（※顧客実測値ではなく、導入前の費用対効果試算モデル）。

| 項目 | 導入前（手作業） | 導入後（本パイプライン） | 削減見込み |
|---|---|---|---|
| 月間処理件数 | 150件 | 150件（正常は自動記帳・異常10%のみ人が確認） | — |
| **月間工数** | **10.0時間**（150件 × 4分） | **約1.0時間**（異常15件の確認・承認） | **約9.0時間／月** |
| **年間削減工数** | 120時間／年 | 約12時間／年 | **約108時間／年** |
| **年間コスト換算（時給2,500円仮定）** | 300,000円／年 | 約30,000円／年 | **約270,000円／年** |

---

## 5. ローカル検証・テスト実行手順

### 依存パッケージ導入 ＆ 自動テスト（pytest）
```powershell
cd demo01-invoice-pipeline
pip install -r extractor/requirements.txt -r requirements-dev.txt
pytest -v
```

### ローカルAPI起動 ＆ サンプル3件E2E検証（ポート18080・デモモード明示）
```powershell
# 1. ローカル検証用に DEMO_MODE=true で起動（ループバック限定）
$env:DEMO_MODE = "true"
$env:LLM_PROVIDER = "mock"
uvicorn extractor.main:app --host 127.0.0.1 --port 18080

# 2. 別ターミナルでサンプルPDF生成 → inbox投入 → パイプライン実行
python scripts/generate_sample_pdfs.py
Copy-Item .\samples\*.pdf .\inbox\ -Force
python scripts/run_local_pipeline.py --api-url http://127.0.0.1:18080 --slack-url http://127.0.0.1:18080/mock-slack

# 3. 出力確認（正常CSV・隔離フォルダ・マニフェスト）
Get-Content .\outbox\ledger.csv -Encoding UTF8
Get-ChildItem .\outbox\quarantine\
Get-Content .\outbox\quarantine\quarantine_manifest.json -Encoding UTF8
```

### Docker Compose 起動（ループバック限定）
```powershell
Copy-Item .env.example .env
# ローカルデモ通知を使う場合のみ .env の DEMO_MODE=true を設定
docker compose up -d --build
docker compose ps
# extractor-api: http://127.0.0.1:18080/health
# n8n UI:        http://127.0.0.1:15678/
```

---

## 6. ディレクトリ構成

```text
demo01_invoice_pipeline/
├── LICENSE                         # MIT License
├── docker-compose.yml              # ループバック限定 (127.0.0.1:18080 / 127.0.0.1:15678)
├── .env.example                    # 安全既定値テンプレート (DEMO_MODE=false)
├── requirements-dev.txt            # 開発・テスト依存 (pytest, reportlab)
├── extractor/
│   ├── Dockerfile                  # Python 3.12.9-slim / 非root / Healthcheck
│   ├── requirements.txt            # バージョン固定済みMIT/BSD/Apache依存
│   ├── main.py                     # FastAPI (pypdf + pypdfium2 Vision OCR + 上限制御)
│   ├── validator.py                # 検算・税率範囲・日付順序・T+13桁書式検査
│   └── llm_client.py               # local / mock / OpenAI / Anthropic / Gemini (+ Vision)
├── n8n/
│   └── workflows/
│       └── invoice_pipeline.json   # 冪等CSV + 隔離対応 n8nワークフロー
├── scripts/
│   ├── generate_sample_pdfs.py     # ReportLab(BSD) + pypdf(BSD) サンプルPDF生成
│   └── run_local_pipeline.py       # 冪等台帳・quarantine隔離・リトライ・DLQランナー
└── tests/
    └── test_validator.py           # pytest 自動テスト一式
```
