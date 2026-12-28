# Cyberpunk TCG Market Data & Portfolio Tracker

Automated daily market price scraper and portfolio valuation CLI tool for the Cyberpunk Trading Card Game.

---

## ✨ Features

- **Automated Daily Price Sync**: GitHub Actions workflow (`.github/workflows/daily_sync.yml`) runs daily at 20:17 UTC (dispatched via an external Cloudflare Worker `workflow_dispatch` trigger, with `on.schedule` retained as a fallback and for repository forks) to update card metadata (`cards.json`) and record daily TCGplayer market prices under `prices/`.
- **Unified Portfolio Tracking & Direct Sync**: Ingests cards and sealed products (Booster Boxes, Starter Decks) via direct CardNexus Public API synchronization or offline CSV exports into a local SQLite database (`data/price_history.db`).
- **Tournament Stamp Variants**: Separates stamped tournament and Judge promos via native CardNexus line `tags` (`Brawl Champ`, `Showdown Champ`, `Top 4`, `Judge`, `Open Regional`, `Finalist`, and `Champion`), routes any `Judge`-tagged line to the `Judge Promos` catalog group, retains legacy parenthesized `notes` as a fallback on untagged lines, and aliases `Night City Showdown S1` to `Set 1 Promos`.
- **Purchase Cost Basis Tracking**: Ingests purchase receipts from `purchase_history/` and receiptless manual purchases (`add-manual` / `add-cash`) to calculate invested capital and net unrealized portfolio returns.
- **Historical Performance & ROI**: Calculates rolling 7-day price deltas and lifetime gain/loss against purchase prices or initial market baselines.
- **Rarity, Finish & Color Breakdowns**: Summarizes collection distribution across official rarity tiers (`▽ Common` through `▣ Nova Rare`), standard/foil finishes, and card colors.
- **Interactive Set Price Trajectory Dashboard (`track-sets`)**: Generates `set_price_trajectories.html` to compare Welcome to Night City Iconic and Box Topper cards (Beta vs. Retail), track Night City Brawl Season 1 Nova Rares with Charts and Table subtabs and separate `(Brawl Champ)` stamped tracking, and track Edgerunner Open Season 1 Nova Rares split across regular, stamped, and serialized sections with Variant and Serialized filters and TCGplayer low price display.
- **1-Click & Drag-and-Drop Launchers**: Provides cross-platform launchers (`update_portfolio`, `track_sets`, and `add_manual_purchase`) under `launchers/` (`.bat` for Windows and `.sh` for macOS/Linux), with automatic best-effort `git pull --ff-only` updates on `update_portfolio` and `track_sets`.

---

## 📁 Project Structure & Setup

The tracker supports two storage patterns: a zero-configuration local layout within the repository, and an optional external directory setup for separate cloud backup or multi-device synchronization.

### 1. Default In-Repo Layout (Zero-Config)
By default, the tracker runs entirely self-contained within the repository. Private user data resides inside the local `data/` directory, which is pre-configured in `.gitignore` to keep personal collections, valuation databases, and transaction ledgers uncommitted:

```
cyberpunk-tcg-market-data/
├── cards.json                 # Global card catalog metadata (tracked)
├── prices/                    # Daily scraped market price snapshots (tracked)
├── tracker/                   # Application code and valuation pipeline
├── scrape.py                  # Standalone daily market price scraper
├── run_tracker.py             # Main CLI entry point
├── launchers/                 # Cross-platform 1-click CLI launchers (.bat, .sh)
│   ├── update_portfolio.bat   # Windows 1-click execution launcher
│   ├── update_portfolio.sh    # Unix 1-click execution launcher
│   ├── track_sets.bat         # Windows WNC & NCB Set Tracker dashboard launcher
│   ├── track_sets.sh          # Unix WNC & NCB Set Tracker dashboard launcher
│   ├── add_manual_purchase.bat # Windows interactive receiptless purchase launcher
│   └── add_manual_purchase.sh # Unix interactive receiptless purchase launcher
└── data/                      # Local private data directory (gitignored)
    ├── price_history.db       # Historical portfolio valuation SQLite database
    ├── my_collection.csv      # CardNexus collection export (auto-discovered)
    ├── purchase_history/      # Dropped purchase receipts (.pdf, .csv, .txt, .json)
    ├── purchase_history.csv   # Auditable purchase ledger
    └── purchase_history_cache.json # Receipt SHA-256 fingerprint cache
```

### 2. External Directory Setup (Optional)
If you prefer to store your personal collection files, valuation database, and purchase receipts in a separate folder outside the repository tree (for example, inside a cloud-synchronized folder or dedicated private documents directory), create a local `config.json` to redirect storage:

1. Copy the example configuration:
   ```bash
   cp config.example.json config.json
   ```
2. Configure external relative or absolute paths:
   ```json
   {
     "collection_csv": "../my_collection",
     "database_path": "../my_collection/price_history.db",
     "price_cache_dir": "prices",
     "output_report": "portfolio_summary.md",
     "purchase_history_dir": "../my_collection/purchase_history"
   }
   ```
   `config.json` is listed in `.gitignore` so your personal directory paths remain private and untracked.

### 3. Launcher Workflow
The 1-click launchers under `launchers/` (`.bat` on Windows and `.sh` on macOS/Linux) automatically read active paths from `config.json` (or default to `data/`):
- `update_portfolio.bat` / `update_portfolio.sh`: Runs a best-effort `git pull --ff-only` when inside a git checkout, executes the portfolio valuation pipeline, and opens the generated `portfolio_summary.md` report upon completion.
- `track_sets.bat` / `track_sets.sh`: Runs a best-effort `git pull --ff-only` when inside a git checkout, generates `set_price_trajectories.html`, and opens the dashboard in your default browser.
- `add_manual_purchase.bat` / `add_manual_purchase.sh`: Launches interactive receiptless purchase entry (`python run_tracker.py add-manual`) to save a durable manual purchase record into `purchase_history/`.

---

## 🚀 Quick Start

### Prerequisites
- **Python 3.11+**: Core features (scraping, valuation, CardNexus sync, reporting, and plain text/CSV/JSON receipts) use the Python standard library with 0 external `pip` dependencies.
- **pypdf** *(Optional)*: Required only when parsing `.pdf` receipt documents in `purchase_history/` (`pip install pypdf`). Plain text, CSV, and JSON receipts require no external packages.
- **7-Zip** *(Optional)*: Required only when backfilling historical price archives via `--backfill`.

### 1. Daily Market Price Scraping (Standalone)
To scrape current market prices from TCGplayer:
```bash
python scrape.py
```
Output files are saved under `prices/YYYY-MM-DD.json` and `prices/latest.json`. If a price snapshot for today already exists, `scrape.py` automatically skips execution to preserve original timestamps. To force an overwrite, pass `--force`:
```bash
python scrape.py --force
```

---

### 2. Portfolio Valuation

#### Option A: Direct API Synchronization (Recommended)
Configure your CardNexus Public API Bearer token (`cnk_live_...` from CardNexus Settings > API Keys) via environment variable:
- **Windows (PowerShell)**:
  ```powershell
  [Environment]::SetEnvironmentVariable("CARDNEXUS_API_KEY", "<API_KEY>", "User")
  ```
- **macOS / Linux**:
  ```bash
  export CARDNEXUS_API_KEY="<API_KEY>"
  ```

Run the tracker:
```bash
python run_tracker.py
```
When `CARDNEXUS_API_KEY` is configured, the tracker automatically synchronizes your collection from the CardNexus Public API and caches the collection for 24 hours. Repeat runs within 24 hours (including 1-click launcher executions) reuse the cached collection directly. To bypass the 24-hour cache and force an immediate API refresh, pass `--sync-collection`. To run offline and skip API calls, pass `--no-sync-collection`. If `CARDNEXUS_API_KEY` is not configured, the tracker falls back cleanly to offline collection CSV ingestion.

#### Option B: Offline CSV Export
1. **Add your collection CSV**:
   Place a CardNexus CSV export directly into the `data/` directory (e.g. `data/my_collection.csv`). The pipeline ingests both cards and sealed products (e.g. Booster Boxes, Starter Decks) from a unified CardNexus export.
   - **Sealed Products**: Identified by product catalog matching and naming conventions; `printNumber` is optional for sealed items.
   - **Acquisition Dates & Multi-Lot Entries**: Extracted from the CardNexus `notes` field. Multiple purchase dates are recorded as semicolon-delimited lots (e.g. `2026-09-02: 1; 2026-09-18: 2`). In multi-lot lists, dates lacking an explicit `: <qty>` default to 1 unit (e.g. `2026-09-02; 2026-09-18: 2` assigns 1 unit to 2026-09-02). If only a single date appears without semicolons, the entire `totalQtyOwned` is attributed to that date. The sum of parsed lots must strictly equal `totalQtyOwned`; any mismatch raises a validation error displaying an aligned 6-column CLI table and exporting failing entries to `validation_errors.csv` (adjacent to the collection file) for single-pass resolution in CardNexus. If an acquisition date predates the earliest available price history, the baseline clamps to the oldest market price date. If the `notes` field omits an acquisition date entirely, the database defaults the item's acquisition date to the snapshot date when it first appears in an imported collection CSV.
   - **Tournament Stamp Variants** *(API Sync & Offline CSV)*: CardNexus does not maintain separate catalog entries for stamped tournament promos (`Night City Brawl Season 1` `(Brawl Champ)`, `Night City Showdown S1` `003`/`004`, and `Edgerunner Open Season 1` `#008`–`#011`/`#016`–`#027`) and maintains only a partial `Judge Promos` catalog. Keep stamped copies on separate CardNexus inventory lines and apply a native CardNexus line tag (`Brawl Champ`, `Showdown Champ`, `Top 4`, `Judge`, `Open Regional`, `Finalist`, or `Champion`). Parenthesized `notes` (e.g. `2026-10-15: 1 (Brawl Champ)`) remain supported as a fallback on untagged lines. Any `Judge`-tagged line routes to the `Judge Promos` catalog group, and tagging a previously untagged copy re-keys it under `Judge Promos` with a fresh baseline established from that entry's own price history. Validation fails closed on conflicting multi-stamp tags, tag-vs-note mismatches, or mixed stamped and unstamped lots on a tagged line, and emits one warning per run for unrecognized tags. `Night City Showdown S1` automatically aliases to `Set 1 Promos`.
   - **Auto-Discovery**: The pipeline validates required columns (`name`, `expansion`, `printNumber`, `finish`, `totalQtyOwned`) and automatically selects the newest CSV by modification timestamp.

2. **Run the tracker**:
   - **Windows 1-Click / Drag-and-Drop**: Double-click `launchers/update_portfolio.bat`, or drag-and-drop any CSV file onto it.
   - **macOS / Linux Launcher**: Run `./launchers/update_portfolio.sh` (or pass/drag a CSV file: `./launchers/update_portfolio.sh path/to/cards.csv`).
   - **CLI**:
     ```bash
     python run_tracker.py
     ```

3. **(Optional) Purchase History & Cost Basis**:
   Place purchase receipts (`.pdf`, `.csv`, `.txt`, and `.json`) directly into the scaffolded `data/purchase_history/` directory (or a sibling `purchase_history/` folder next to your collection CSV). Plain text, CSV, and JSON receipts are parsed natively with 0 external dependencies, while `.pdf` receipts use `pypdf`. The intake engine parses totals to calculate invested capital and net unrealized returns, prompts interactively for the year when web order receipts omit an explicit year, caches checksums in `data/purchase_history_cache.json`, and records entries to `data/purchase_history.csv`.

   For purchases without a receipt, run `python run_tracker.py add-manual` (alias `add-cash`) or launch `launchers/add_manual_purchase.bat` / `launchers/add_manual_purchase.sh` to write a durable JSON sentinel (`{date}_{vendor}_{item}_manual.json`) into `purchase_history/` that persists across `--reparse-purchases`.

   > **Note**: `data/purchase_history.csv` and `data/purchase_history_cache.json` remain local and untracked by Git to protect private financial transactions. If you customize merchant names or descriptions in `purchase_history.csv`, back up the file locally before migrating repository environments.

4. **(Optional) Custom Paths via `config.json`**:
   To customize locations outside the repository, copy `config.example.json` to `config.json` (gitignored):
   ```bash
   cp config.example.json config.json
   ```
   Set custom paths as needed:
   ```json
   {
     "collection_csv": "data",
     "database_path": "data/price_history.db",
     "price_cache_dir": "prices",
     "output_report": "portfolio_summary.md",
     "purchase_history_dir": "data/purchase_history"
   }
   ```
   The purchase ledger (`purchase_history.csv`) and document cache (`purchase_history_cache.json`) automatically place alongside `purchase_history_dir` unless explicitly overridden.

---

### 3. Running Tests
To run the test suite with standard library `unittest` (0 external dependencies):
```bash
python -m unittest discover tests -v
```
Alternatively, if `pytest` is installed (`pip install pytest`):
```bash
pytest
```

---

## ⚙️ CLI Options & Arguments

### Positional Arguments
- `collection_target`: Optional direct path to a CardNexus CSV export or directory containing collection files (supports drag-and-drop onto the terminal or launcher).

### Named Parameters & Flags
- `--config <path>`: Path to custom JSON configuration file (e.g. `config.json`).
- `--collection <path>`: Path to active collection CSV file containing cards and sealed products (overrides configuration file).
- `--sealed <path>`: Optional / legacy path to separate sealed inventory CSV file (overrides configuration file).
- `--db <path>`: Path to SQLite historical database (default: `data/price_history.db`).
- `--prices <path>`: Path to daily price cache directory (default: `prices`).
- `--output <path>`: Path to markdown summary report (default: `portfolio_summary.md`).
- `--import <path>`, `--import-file <path>`: Validate and promote a new CardNexus CSV export to the active collection.
- `--live`: Scrape live market prices directly from TCGCSV endpoints instead of using cached local files or remote GitHub snapshots. When omitted and today's remote snapshot has not yet been published (daily cloud sync runs at 20:17 UTC via external `workflow_dispatch`, with the built-in GitHub `schedule` fallback subject to multi-hour queue latency if used alone), the pipeline falls back cleanly to `prices/latest.json` with an informational notice.
- `--force`: Force a fresh price sync and recalculate/overwrite the portfolio valuation snapshot for the target date.
- `--backfill <YYYY-MM-DD>`: Backfill historical market prices from TCGCSV archive bundles (requires 7-Zip).
- `--report-only`: Render the markdown portfolio report from existing database records without syncing prices or running valuation calculations.
- `--date <YYYY-MM-DD>`: Generate the portfolio report for a specific historical snapshot date.
- `--sync-collection`, `--no-sync-collection`: Control CardNexus Public API collection synchronization. When `CARDNEXUS_API_KEY` is configured, API synchronization is automatic with a 24-hour collection cache. Pass `--sync-collection` to bypass the 24-hour cache and force a fresh API download, or pass `--no-sync-collection` to force offline CSV reads.
- `--refresh-catalog`: Force an immediate fresh download of the CardNexus Cyberpunk catalog feed (bypasses 24-hour local cache).
- `--include-marketplace`, `--no-include-marketplace`: Control whether active CardNexus Marketplace listings are included alongside collection cards (default: `--include-marketplace`).
- `--purchase-dir <path>`: Custom path to purchase receipt documents directory (default: sibling `purchase_history/` next to active collection CSV).
- `--purchase-ledger <path>`: Custom path to human-auditable CSV ledger (default: sibling `purchase_history.csv`).
- `--purchase-cache <path>`: Custom path to document SHA-256 fingerprint cache (default: sibling `purchase_history_cache.json`).
- `--reparse-purchases`: Force re-parsing of all purchase receipt documents, bypassing the SHA-256 cache and updating the CSV ledger while preserving custom ledger descriptions.

### Manual Purchase Entry (`add-manual`)
Run `python run_tracker.py add-manual` (aliases: `add-cash` and `add-cash-purchase`, or `launchers/add_manual_purchase.bat` on Windows and `launchers/add_manual_purchase.sh` on macOS/Linux) to record a receiptless purchase directly into `purchase_history/` as a durable `*_manual.json` sentinel file and exit. Omitted fields are prompted interactively with inline validation when running in a terminal.

- `--date <YYYY-MM-DD>`: Purchase date in ISO `YYYY-MM-DD` format (defaults to today).
- `--amount <USD>`: Positive purchase amount in USD (integer or 2 decimal places, e.g. `35.00`).
- `--merchant <name>`: Store or seller name (defaults to `Manual Purchase`, or `Cash Purchase` for `add-cash`).
- `--description <text>`: Description of items acquired (optional).

### Set Trajectory Tracker (`track-sets`)
Run `python run_tracker.py track-sets` (or `launchers/track_sets.bat` on Windows and `launchers/track_sets.sh` on macOS/Linux) to generate a self-contained interactive HTML dashboard (`set_price_trajectories.html`) tracking Welcome to Night City Iconic and Box Topper cards (Beta vs. Retail paired comparisons, 5-number distributions, and owned set totals), Night City Brawl Season 1 Nova Rare cards, and Edgerunner Open Season 1 Nova Rare cards. Both the NCB Season 1 and EOR Season 1 views include **Charts** and **Table** subtabs and latest-day TCGplayer low price hover tooltips and table values (including active `lowPrice` asks on cards without completed-sale `marketPrice`, with chart y-axes anchored to zero). NCB Season 1 separates `(Brawl Champ)` stamped cards from regular Nova Rare counts, and EOR Season 1 separates regular (`Nova Rares`), tournament-stamped (`Nova Rares – Stamped`), and serialized (`Nova Rares – Serialized`) cards with orthogonal **Variant** and **Serialized** filters.

- `--output <path>`, `-o <path>`: Override destination path for the HTML set tracker dashboard (defaults to `set_price_trajectories.html` next to `output_report` or under `data/`).
- `--collection <path>`: Read an explicit offline collection CSV file (cannot be combined with `--sync-collection`).
- `--sync-collection`: Force a fresh CardNexus API collection synchronization before generating the dashboard (when omitted and `CARDNEXUS_API_KEY` is configured, uses the standard 24-hour cached collection).

---

### Example Commands

```bash
# Standard run (auto-detects newest CSV in data/, falls back to latest prices if today is unpublished)
python run_tracker.py

# Live scrape current market prices from TCGCSV
python run_tracker.py --live

# Pass a specific collection file directly (supports drag-and-drop)
python run_tracker.py path/to/my_cards.csv

# Force re-sync of market prices and recalculate valuation
python run_tracker.py --force

# Display latest report without syncing prices or running calculations
python run_tracker.py --report-only

# Generate report for a specific snapshot date
python run_tracker.py --report-only --date 2026-09-13

# Import and promote a new CardNexus export directly
python run_tracker.py --import path/to/export.csv

# Backfill historical prices for an archive date
python run_tracker.py --backfill 2026-09-11

# Synchronize collection directly from CardNexus API
python run_tracker.py --sync-collection

# Synchronize collection and force fresh catalog feed download
python run_tracker.py --sync-collection --refresh-catalog

# Synchronize collection excluding cards actively listed on CardNexus Marketplace
python run_tracker.py --sync-collection --no-include-marketplace

# Force re-parsing of purchase receipts and recalculate valuation
python run_tracker.py --reparse-purchases

# Use custom configuration file
python run_tracker.py --config custom_config.json

# Record a receiptless manual purchase interactively
python run_tracker.py add-manual

# Record a manual purchase non-interactively via flags
python run_tracker.py add-manual --date 2026-10-04 --amount 35.00 --merchant "Local Game Store" --description "Starter Deck"

# Generate unified WNC & NCB Season 1 interactive HTML dashboard
python run_tracker.py track-sets

# Refresh collection from CardNexus API before generating Set Tracker dashboard
python run_tracker.py track-sets --sync-collection

# Generate Set Tracker dashboard against an explicit offline CSV export
python run_tracker.py track-sets --collection path/to/export.csv
```

---

## ⚖️ License & Disclaimer

This project is an unofficial tool and is not affiliated with, endorsed by, or sponsored by CD PROJEKT RED or Weird Co. *Cyberpunk* and *Cyberpunk 2077* are registered trademarks and copyright of CD PROJEKT S.A., the Cyberpunk Trading Card Game is produced by Weird Co. under license, and all card names, images, and game assets are the property of their respective owners.

The software and documentation in this repository are licensed under the [GNU General Public License v3.0](COPYING).
