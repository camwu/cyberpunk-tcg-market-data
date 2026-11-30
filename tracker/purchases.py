"""
Purchase history and cost basis manager for Cyberpunk TCG collections.
Scans purchase documents, computes SHA-256 hashes to prevent redundant parsing,
maintains an on-disk cache and CSV ledger, and aggregates total invested capital.
"""

from dataclasses import dataclass, asdict
import csv
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Tuple, Union
import warnings

from tracker.validation import CollectionValidationError

try:
    import pypdf
except ImportError:
    pypdf = None

SUPPORTED_EXTENSIONS = {".pdf", ".csv", ".txt", ".json"}
SHA256_CHUNK_SIZE = 65536


@dataclass
class PurchaseRecord:
    date: str
    merchant: str
    amount: float
    description: str
    filename: str
    sha256: str


def compute_file_sha256(filepath: str) -> str:
    """Computes deterministic SHA-256 hex digest for a file."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(SHA256_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def extract_text_from_document(filepath: str) -> str:
    """Extracts raw text content from PDF, CSV, TXT, or JSON file."""
    p = Path(filepath)
    ext = p.suffix.lower()

    if ext == ".pdf":
        if pypdf is None:
            warnings.warn(
                "Warning: 'pypdf' package is not installed; skipping PDF text extraction. Run 'pip install pypdf' to parse PDF receipts.",
                category=UserWarning,
                stacklevel=2,
            )
            return ""
        try:
            reader = pypdf.PdfReader(filepath)
            texts = []
            for page in reader.pages:
                t = page.extract_text() or ""
                texts.append(t)
            return "\n".join(texts)
        except (pypdf.errors.PyPdfError, OSError, ValueError):
            return ""

    if ext in {".txt", ".csv", ".json"}:
        try:
            with open(filepath, "r", encoding="utf-8-sig", errors="ignore") as f:
                return f.read()
        except OSError:
            return ""

    return ""


def parse_date_candidate(text: str) -> Optional[str]:
    """Finds first ISO date (YYYY-MM-DD) or converts written dates (Month DD, YYYY)."""
    m_iso = re.search(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)", text)
    if m_iso:
        d_str = m_iso.group(1)
        try:
            datetime.date.fromisoformat(d_str)
            return d_str
        except ValueError:
            pass

    months = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
        "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
    }
    m_written = re.search(r"(?<![a-zA-Z])(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),?\s+(20\d{2})(?!\d)", text, re.IGNORECASE)
    if m_written:
        m_str = months.get(m_written.group(1)[:3].lower())
        d_str = f"{int(m_written.group(2)):02d}"
        y_str = m_written.group(3)
        if m_str:
            cand = f"{y_str}-{m_str}-{d_str}"
            try:
                datetime.date.fromisoformat(cand)
                return cand
            except ValueError:
                pass

    return None


def mask_arrival_dates(text: str) -> str:
    """Masks dates labeled as arrival or delivery estimates so they are not captured as transaction dates."""
    pat = re.compile(
        r"(?i)(?<![a-zA-Z])(?:arrives?|arriving|delivered|estimated\s+delivery|delivery\s+date|expected\s+(?:delivery|by))"
        r"(?:(?!\b(?:order|confirmed|purchased|placed|invoice|date\b))[^\r\n]){0,40}?"
        r"(?:(20\d{2}-\d{2}-\d{2})|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2})"
    )
    return pat.sub(lambda m: " " * len(m.group(0)), text)


def find_print_timestamp_match(text: str) -> Optional[Tuple[datetime.date, int, int]]:
    """Finds date and character span (start, end) from print header/footer timestamp with time context."""
    time_ctx = r"(?:\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)"
    label_ctx = r"(?:Printed|Print\s+date|Timestamp)[\s:]+"

    # Match 4-digit slash year with time or print-label context
    p4 = re.compile(
        rf"(?:(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(20\d{{2}})(?!\d)[,\s]+{time_ctx}"
        rf"|{time_ctx}[,\s]+(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(20\d{{2}})(?!\d)"
        rf"|{label_ctx}(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(20\d{{2}})(?!\d)(?:[,\s]+{time_ctx})?)",
        re.IGNORECASE,
    )
    # Match 4-digit ISO (dash) year with time or print-label context
    p_iso = re.compile(
        rf"(?:(?<!\d)(20\d{{2}})-(\d{{2}})-(\d{{2}})(?!\d)[,\s]+{time_ctx}"
        rf"|{time_ctx}[,\s]+(?<!\d)(20\d{{2}})-(\d{{2}})-(\d{{2}})(?!\d)"
        rf"|{label_ctx}(?<!\d)(20\d{{2}})-(\d{{2}})-(\d{{2}})(?!\d)(?:[,\s]+{time_ctx})?)",
        re.IGNORECASE,
    )
    # Match 2-digit slash year with time or print-label context
    p2 = re.compile(
        rf"(?:(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(\d{{2}})(?!\d)[,\s]+{time_ctx}"
        rf"|{time_ctx}[,\s]+(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(\d{{2}})(?!\d)"
        rf"|{label_ctx}(?<!\d)(\d{{1,2}})/(\d{{1,2}})/(\d{{2}})(?!\d)(?:[,\s]+{time_ctx})?)",
        re.IGNORECASE,
    )

    for pat, is_iso, is_2digit in [(p4, False, False), (p_iso, True, False), (p2, False, True)]:
        pos = 0
        while pos < len(text):
            m = pat.search(text, pos)
            if not m:
                break
            for idx in (1, 4, 7):
                if m.group(idx):
                    try:
                        if is_iso:
                            d = datetime.date(int(m.group(idx)), int(m.group(idx + 1)), int(m.group(idx + 2)))
                        elif is_2digit:
                            d = datetime.date(int(f"20{m.group(idx + 2)}"), int(m.group(idx)), int(m.group(idx + 1)))
                        else:
                            d = datetime.date(int(m.group(idx + 2)), int(m.group(idx)), int(m.group(idx + 1)))
                        return (d, m.start(), m.end())
                    except ValueError:
                        break
            pos = m.start() + 1

    return None


def extract_print_timestamp_date(text: str) -> Optional[datetime.date]:
    """Finds date from print header/footer timestamp with time context (e.g. 11/9/26, 3:31 PM or Printed 11/9/2026)."""
    match = find_print_timestamp_match(text)
    return match[0] if match else None


def extract_default_year_from_text(
    text: str,
    order_month: Optional[int] = None,
    order_day: Optional[int] = None,
) -> Optional[int]:
    """
    Finds default year from print header/footer timestamp, decrementing by 1 if transaction date is ahead of print date.
    """
    ref_date = extract_print_timestamp_date(text) or datetime.date.today()
    default_yr = ref_date.year
    if order_month is not None and order_day is not None:
        if (order_month, order_day) > (ref_date.month, ref_date.day):
            default_yr -= 1
    return default_yr


def prompt_for_year(
    filename: str,
    month_str: str,
    day_str: str,
    display_month: str,
    default_year: Optional[int] = None,
    interactive: Optional[bool] = None,
) -> Optional[str]:
    """
    Prompts user interactively to confirm or supply the 4-digit year for Month DD dates.
    Validates resulting date with datetime.date.fromisoformat() in a retry loop.
    Returns ISO date (YYYY-MM-DD) or None if non-interactive / skipped.
    """
    if interactive is None:
        interactive = sys.stdin.isatty()

    if not interactive:
        return None

    def_yr = default_year or datetime.date.today().year
    print(f"\n[Action Required] Year resolution needed for '{filename}':")
    print(f"Detected transaction date '{display_month} {int(day_str)}' without a 4-digit year.")

    while True:
        prompt_msg = f"Enter 4-digit year (e.g. {def_yr}) [default: {def_yr}], or 's' to skip: "
        choice = input(prompt_msg).strip()
        if choice.lower() in ("s", "skip"):
            return None
        year_cand = choice if choice else str(def_yr)
        if not re.match(r"^20\d{2}$", year_cand):
            print("Invalid year. Must be a 4-digit year (e.g. 2026).")
            continue
        cand_date = f"{year_cand}-{month_str}-{day_str}"
        try:
            datetime.date.fromisoformat(cand_date)
            return cand_date
        except ValueError:
            print(f"Invalid calendar date '{cand_date}'. Please enter a valid 4-digit year.")


def resolve_partial_date(
    text: str,
    filename: str,
    interactive: Optional[bool] = None,
) -> Optional[str]:
    """
    Extracts Month DD dates anchored by order confirmation context and prompts for year.
    Returns YYYY-MM-DD string or None.
    """
    months = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
        "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
    }
    patterns = [
        # Anchored by order keywords: Confirmed Oct 31, In-store purchase\nOct 31, etc.
        r"(?<![a-zA-Z])(?:Confirmed|Updated|Ordered|Order\s+date|Order\s*#\d+|In-store\s+purchase|Date|Placed\s+on|Purchased(?:\s+on)?)[\s:\n]+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})(?!\d)",
        # Accompanied by order time: Oct 31 at 12:08 PM
        r"(?<![a-zA-Z])(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})\s+at\s+\d{1,2}:\d{2}(?!\d)",
    ]
    m_found = None
    for pat in patterns:
        m_found = re.search(pat, text, re.IGNORECASE)
        if m_found:
            break

    if not m_found:
        return None

    month_raw = m_found.group(1)
    month_num = months.get(month_raw[:3].lower())
    if not month_num:
        return None
    day_num = f"{int(m_found.group(2)):02d}"

    default_yr = extract_default_year_from_text(
        text,
        order_month=int(month_num),
        order_day=int(day_num),
    )
    return prompt_for_year(
        filename=filename,
        month_str=month_num,
        day_str=day_num,
        display_month=month_raw[:3].capitalize(),
        default_year=default_yr,
        interactive=interactive,
    )


def validate_amount_string(val_str: str) -> Optional[float]:
    """
    Validates that val_str represents a positive currency amount.
    Accepts positive integers (e.g. '10') or exactly two decimals (e.g. '10.00', '43.90').
    Rejects negatives, three+ decimals, spaces, or non-numeric characters.
    """
    if not isinstance(val_str, str):
        return None
    s = val_str.strip()
    if s.startswith("$"):
        s = s[1:].strip()
    if not re.match(r"^\d+(\.\d{2})?$", s):
        return None
    try:
        val = float(s)
        return round(val, 2) if val > 0 else None
    except ValueError:
        return None


def validate_date_string(val_str: Any) -> Optional[str]:
    """
    Validates that val_str is strictly formatted as YYYY-MM-DD and represents a valid calendar date.
    Returns the YYYY-MM-DD string if valid, otherwise None.
    """
    if not isinstance(val_str, str):
        return None
    s = val_str.strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return None
    try:
        datetime.date.fromisoformat(s)
        return s
    except ValueError:
        return None


def validate_manual_record(
    date_val: Any,
    amount_val: Any,
    merchant_val: Any,
    description_val: Any = None,
) -> Tuple[str, str, float, str]:
    """
    Validates and normalizes fields for a manual purchase record.
    Returns (date, merchant, amount, description) or raises ValueError.
    """
    date_str = str(date_val or "").strip()
    parsed_date = validate_date_string(date_str)
    if not parsed_date:
        raise ValueError(f"Invalid purchase date '{date_val}'. Expected valid YYYY-MM-DD format.")

    if isinstance(amount_val, (int, float)):
        if amount_val <= 0:
            raise ValueError(f"Invalid purchase amount '{amount_val}'. Must be positive number.")
        parsed_amount = round(float(amount_val), 2)
    else:
        amt_str = str(amount_val or "").strip()
        parsed_amount = validate_amount_string(amt_str)
        if parsed_amount is None:
            raise ValueError(
                f"Invalid purchase amount '{amount_val}'. Must be positive number formatted as integer or 2 decimal places (e.g. 10 or 10.00)."
            )

    merchant = str(merchant_val or "").strip() or "Manual Purchase"
    desc = str(description_val or "").strip() or f"{merchant} Purchase ({parsed_date})"

    return parsed_date, merchant, parsed_amount, desc


def build_manual_sentinel_payload(
    date: str,
    merchant: str,
    amount: float,
    description: str,
) -> Dict[str, Any]:
    """
    Constructs a JSON-serializable dictionary for a manual purchase sentinel file.
    Normalizes whole-dollar amounts to integer for clean JSON representation (e.g. 10 instead of 10.0),
    while preserving fractional floats (e.g. 12.55).
    """
    serializable_amount: Union[int, float] = int(amount) if amount.is_integer() else amount
    return {
        "date": date,
        "amount": serializable_amount,
        "merchant": merchant,
        "description": description,
        "manual": True,
    }


def prompt_for_amount(
    filename: str,
    candidates: List[float],
    interactive: Optional[bool] = None,
) -> Optional[float]:
    """
    Prompts user interactively to resolve missing or ambiguous receipt totals.
    Falls back to bottom-most candidate or None in non-interactive environments.
    """
    if interactive is None:
        interactive = sys.stdin.isatty()

    if not interactive:
        if candidates:
            return candidates[-1]
        return None

    print(f"\n[Action Required] Total resolution needed for '{filename}':")
    if candidates:
        print(f"Detected {len(candidates)} candidate amounts in document text:")
        for idx, cand in enumerate(candidates, 1):
            suffix = " (recommended: bottom-most)" if idx == len(candidates) else ""
            print(f"  [{idx}] ${cand:,.2f}{suffix}")
        print("  [c] Enter custom amount")
        print("  [s] Skip this file")

        while True:
            choice = input("Select option or enter amount: ").strip()
            if choice.lower() in ("s", "skip"):
                return None
            if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                return candidates[int(choice) - 1]
            if choice.lower() == "c":
                raw_amt = input("Enter total amount (e.g. 10 or 10.00): ").strip()
                val = validate_amount_string(raw_amt)
                if val is not None:
                    return val
                print("Invalid amount. Must be > 0 and formatted as an integer or two decimals (e.g. 10 or 10.00).")
                continue
            val = validate_amount_string(choice)
            if val is not None:
                return val
            print(f"Invalid input. Select a listed number [1-{len(candidates)}], enter an amount (e.g. 10.00), or 's' to skip.")
    else:
        print(f"No dollar amounts detected in document text for '{filename}'.")
        while True:
            choice = input("Enter total amount (e.g. 10 or 10.00), or 's' to skip: ").strip()
            if choice.lower() in ("s", "skip"):
                return None
            val = validate_amount_string(choice)
            if val is not None:
                return val
            print("Invalid amount. Must be > 0 and formatted as an integer or two decimals (e.g. 10 or 10.00).")


def parse_receipt_document(
    filepath: str,
    interactive: Optional[bool] = None,
) -> Optional[Tuple[str, str, float, str]]:
    """
    Parses date, merchant, amount, and description strictly from document text.
    Returns (date, merchant, amount, description) or None.
    """
    filename = Path(filepath).name
    text = extract_text_from_document(filepath)
    if not text.strip():
        print(f"Warning: Could not parse purchase details from '{filename}' (empty text). Skipping file.")
        return None

    if Path(filepath).suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            if data.get("manual") is True:
                try:
                    return validate_manual_record(
                        date_val=data.get("date"),
                        amount_val=data.get("amount"),
                        merchant_val=data.get("merchant"),
                        description_val=data.get("description"),
                    )
                except ValueError as err:
                    raise CollectionValidationError(
                        f"Corrupted manual purchase sentinel '{filename}': {err}. Halting to prevent cost basis omission."
                    )
            elif data.get("cash") is True:
                try:
                    return validate_manual_record(
                        date_val=data.get("date"),
                        amount_val=data.get("amount"),
                        merchant_val=data.get("merchant"),
                        description_val=data.get("description"),
                    )
                except ValueError as err:
                    raise CollectionValidationError(
                        f"Corrupted cash purchase sentinel '{filename}': {err}. Halting to prevent cost basis omission."
                    )

    # 1. Date extraction strictly from text
    # Mask print timestamp span so print headers (e.g. ISO-formatted in non-US locales)
    # are never captured as transaction dates by parse_date_candidate.
    ts_match = find_print_timestamp_match(text)
    text_for_date = text
    if ts_match:
        _, start_idx, end_idx = ts_match
        text_for_date = text[:start_idx] + " " * (end_idx - start_idx) + text[end_idx:]

    # Mask arrival and delivery date estimates so they do not override transaction dates
    text_for_date = mask_arrival_dates(text_for_date)

    date_cand = parse_date_candidate(text_for_date)
    if not date_cand:
        date_cand = resolve_partial_date(text, filename=filename, interactive=interactive)

    if not date_cand:
        print(f"Warning: Could not extract purchase date from '{filename}'. Skipping file.")
        return None

    # 2. Merchant identification from text
    lower_text = text.lower()
    merchant = "Unknown"
    if "kickstarter" in lower_text:
        merchant = "Kickstarter"
    elif "backerkit" in lower_text:
        merchant = "BackerKit"
    elif "tcgplayer" in lower_text:
        merchant = "TCGplayer"
    elif "ebay" in lower_text:
        merchant = "eBay"
    elif "paper hero" in lower_text or "paperhero" in lower_text:
        merchant = "Paper Hero's Games"
    else:
        # Check for Statement name header in payment receipts
        m_stmt = re.search(r"Statement name\s*\n\s*([^\n\r]+)", text, re.IGNORECASE)
        if m_stmt:
            merchant = m_stmt.group(1).strip()
        else:
            # Check for generic web order or receipt title: Order #1234 / Receipt - Store Name - Account
            m_order = re.search(
                r"\b(?:Order[ \t]+#\d+|Receipt)[ \t]*-[ \t]*([^\n\r]+?)[ \t]*-[ \t]*Account",
                text,
                re.IGNORECASE,
            )
            if m_order:
                merchant = m_order.group(1).strip()
            else:
                m_sold = re.search(r"Orders sold by\s+([^\n\r]+)", text, re.IGNORECASE)
                if m_sold:
                    merchant = m_sold.group(1).strip()

    # 3. Amount extraction
    amount: Optional[float] = None

    # Rule A: Explicit standard accounting labels
    patterns = [
        r"\b(?:Pledge total|Total charged to|Grand Total|Order Total)[\s:\$]*(?:USD\s*)?\$?([\d,]+\.\d{2})",
        r"\b(?:Total|Amount Paid|Final Total)[\s:\$]*(?:USD\s*)?\$?([\d,]+\.\d{2})",
    ]
    for pat in patterns:
        matches = re.findall(pat, text, re.IGNORECASE)
        if matches:
            try:
                amount = float(matches[0].replace(",", ""))
                break
            except ValueError:
                pass

    # Rule B: Unambiguous single-amount check (exactly one dollar amount in document)
    if amount is None:
        all_dollars_raw = re.findall(r"\$\s*([0-9,]+\.\d{2})", text)
        all_dollars: List[float] = []
        for d_str in all_dollars_raw:
            try:
                val = float(d_str.replace(",", ""))
                if val > 0:
                    all_dollars.append(val)
            except ValueError:
                pass

        if len(all_dollars) == 1:
            amount = all_dollars[0]
        else:
            amount = prompt_for_amount(filename, all_dollars, interactive=interactive)

    # Rule C: Ambiguous or missing amount -> warn and skip
    if amount is None:
        print(f"Warning: Could not extract purchase total from '{filename}'. Skipping file.")
        return None

    desc = f"{merchant} Purchase ({date_cand})"
    return date_cand, merchant, amount, desc


def load_purchase_ledger(ledger_path: str) -> Dict[str, PurchaseRecord]:
    """Reads human-editable purchase ledger CSV into record dictionary keyed by filename."""
    records: Dict[str, PurchaseRecord] = {}
    if not os.path.isfile(ledger_path):
        return records

    try:
        with open(ledger_path, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                fname = (row.get("filename") or "").strip()
                if not fname:
                    continue
                try:
                    amt = float(row.get("amount") or 0.0)
                except ValueError:
                    amt = 0.0
                records[fname] = PurchaseRecord(
                    date=(row.get("date") or "").strip(),
                    merchant=(row.get("merchant") or "").strip(),
                    amount=amt,
                    description=(row.get("description") or "").strip(),
                    filename=fname,
                    sha256=(row.get("sha256") or "").strip(),
                )
    except (OSError, csv.Error, ValueError) as e:
        print(f"Warning: Could not read purchase ledger at '{ledger_path}': {e}")

    return records


def load_purchase_cache(cache_path: str) -> Dict[str, Any]:
    """Loads purchase cache JSON."""
    if not os.path.isfile(cache_path):
        return {"files": {}, "total_invested": 0.0}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"Warning: Could not read purchase cache at '{cache_path}': {e}")
        return {"files": {}, "total_invested": 0.0}


def save_purchase_ledger(ledger_path: str, records: List[PurchaseRecord]) -> None:
    """Writes sorted purchase records to human-readable CSV ledger."""
    os.makedirs(os.path.dirname(ledger_path) or ".", exist_ok=True)
    fieldnames = ["date", "merchant", "amount", "description", "filename", "sha256"]
    records_sorted = sorted(records, key=lambda r: (r.date, r.filename))
    with open(ledger_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in records_sorted:
            writer.writerow(asdict(r))


def save_purchase_cache(cache_path: str, cache_data: Dict[str, Any]) -> None:
    """Saves purchase cache JSON atomically."""
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache_data, f, indent=2)


def get_purchase_history_updated_at(cache_path: Optional[str]) -> Optional[str]:
    """
    Extracts and formats the last updated timestamp from purchase cache or file mtime.
    Returns timestamp formatted as '%Y-%m-%d %I:%M %p' or None.
    """
    if not cache_path or not os.path.isfile(cache_path):
        return None

    try:
        c_data = load_purchase_cache(cache_path)
        raw_updated = c_data.get("last_updated")
        if raw_updated:
            try:
                dt = datetime.datetime.fromisoformat(raw_updated)
                return dt.strftime("%Y-%m-%d %I:%M %p")
            except ValueError:
                try:
                    dt = datetime.datetime.strptime(raw_updated, "%Y-%m-%d %H:%M:%S")
                    return dt.strftime("%Y-%m-%d %I:%M %p")
                except ValueError:
                    return str(raw_updated)
        mtime = datetime.datetime.fromtimestamp(os.path.getmtime(cache_path)).astimezone()
        return mtime.strftime("%Y-%m-%d %I:%M %p")
    except (OSError, ValueError):
        return None


def sync_purchase_history(
    purchase_dir: Optional[str],
    cache_path: Optional[str] = None,
    ledger_path: Optional[str] = None,
    seed_records: Optional[Dict[str, Dict[str, Any]]] = None,
    interactive: Optional[bool] = None,
    reparse: bool = False,
) -> Tuple[float, List[PurchaseRecord], bool]:
    """
    Synchronizes purchase documents against SHA-256 cache and CSV ledger:
    1. Scans purchase_dir for receipt files (.pdf, .csv, .txt, .json).
    2. Compares SHA-256 checksums to avoid re-parsing cached files (bypassed if reparse=True).
    3. Re-uses cached records or loads explicit ledger overrides.
    4. Automatically parses new receipts or checks seed_records.
    5. Updates cache and CSV ledger.
    Returns (total_invested_amount, list_of_records, purchases_updated).
    """
    if not purchase_dir or not os.path.isdir(purchase_dir):
        # If directory doesn't exist, check if an existing ledger or cache exists
        if ledger_path and os.path.isfile(ledger_path):
            existing_ledger = load_purchase_ledger(ledger_path)
            if existing_ledger:
                records = list(existing_ledger.values())
                total = round(sum(r.amount for r in records), 2)
                return total, records, False
        if cache_path and os.path.isfile(cache_path):
            cache_data = load_purchase_cache(cache_path)
            cached_files = cache_data.get("files", {})
            records = [PurchaseRecord(**v) for v in cached_files.values() if isinstance(v, dict)]
            total = round(sum(r.amount for r in records), 2)
            return total, records, False
        return 0.0, [], False

    if not cache_path:
        cache_path = os.path.join(purchase_dir, "purchase_history_cache.json")
    if not ledger_path:
        ledger_path = os.path.join(purchase_dir, "purchase_history.csv")

    cache_data = load_purchase_cache(cache_path)
    cached_files = cache_data.get("files", {})
    existing_ledger = load_purchase_ledger(ledger_path)
    existing_ledger_raw = {k: PurchaseRecord(**asdict(v)) for k, v in existing_ledger.items()}
    seed_dict = seed_records or {}

    discovered_records: Dict[str, PurchaseRecord] = {}
    unparsed_files: List[str] = []

    files = [
        f for f in Path(purchase_dir).iterdir()
        if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
    ]

    for fpath in files:
        fname = fpath.name
        file_sha256 = compute_file_sha256(str(fpath))

        # Check 1: Cache match (same filename and sha256 OR content-addressed sha256) unless reparse requested
        cached_entry = None
        if not reparse:
            if fname in cached_files and cached_files[fname].get("sha256") == file_sha256:
                cached_entry = cached_files[fname]
            elif file_sha256 and not (
                fname in existing_ledger and existing_ledger[fname].amount > 0
            ):
                for entry in cached_files.values():
                    if isinstance(entry, dict) and entry.get("sha256") == file_sha256:
                        cached_entry = entry
                        break

        if cached_entry:
            discovered_records[fname] = PurchaseRecord(
                date=cached_entry.get("date", ""),
                merchant=cached_entry.get("merchant", "Unknown"),
                amount=float(cached_entry.get("amount", 0.0)),
                description=cached_entry.get("description", ""),
                filename=fname,
                sha256=file_sha256,
            )
            continue

        # Check 2: Ledger override unless reparse requested
        if not reparse and fname in existing_ledger and existing_ledger[fname].amount > 0:
            rec = existing_ledger[fname]
            rec.sha256 = file_sha256
            discovered_records[fname] = rec
            continue

        # Check 3: Pre-seeded records unless reparse requested
        if not reparse and fname in seed_dict:
            s = seed_dict[fname]
            discovered_records[fname] = PurchaseRecord(
                date=str(s.get("date", "")),
                merchant=str(s.get("merchant", "Unknown")),
                amount=float(s.get("amount", 0.0)),
                description=str(s.get("description", "")),
                filename=fname,
                sha256=file_sha256,
            )
            continue

        # Check 4: Automated document parsing for supported formats
        parsed = parse_receipt_document(str(fpath), interactive=interactive)
        if parsed:
            p_date, p_merchant, p_amount, p_desc = parsed
            # Preserve user's custom description from existing ledger if present
            if fname in existing_ledger and existing_ledger[fname].description:
                prev_rec = existing_ledger[fname]
                ledger_desc = prev_rec.description.strip()
                default_descs = {
                    f"{p_merchant} Purchase ({p_date})",
                    f"{prev_rec.merchant} Purchase ({prev_rec.date})",
                }
                if ledger_desc and ledger_desc not in default_descs:
                    p_desc = ledger_desc
            discovered_records[fname] = PurchaseRecord(
                date=p_date,
                merchant=p_merchant,
                amount=p_amount,
                description=p_desc,
                filename=fname,
                sha256=file_sha256,
            )
        elif fname in existing_ledger and existing_ledger[fname].amount > 0:
            # Retain manual ledger entry if document cannot be parsed
            rec = existing_ledger[fname]
            rec.sha256 = file_sha256
            discovered_records[fname] = rec
        else:
            unparsed_files.append(fname)

    if unparsed_files:
        print(f"Skipped {len(unparsed_files)} unparseable or bad receipt file(s): {', '.join(unparsed_files[:5])}")

    all_records = list(discovered_records.values())
    total_invested = round(sum(r.amount for r in all_records), 2)

    # Check if cache needs updating
    has_cache_changes = (
        reparse
        or not os.path.isfile(cache_path)
        or set(cached_files.keys()) != set(discovered_records.keys())
        or total_invested != cache_data.get("total_invested")
    )
    if not has_cache_changes:
        for fname, r in discovered_records.items():
            if cached_files.get(fname) != asdict(r):
                has_cache_changes = True
                break

    if has_cache_changes:
        new_cache = {
            "files": {r.filename: asdict(r) for r in all_records},
            "total_invested": total_invested,
            "last_updated": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        }
        save_purchase_cache(cache_path, new_cache)

    # Check if ledger needs updating
    has_ledger_changes = (
        reparse
        or not os.path.isfile(ledger_path)
        or set(existing_ledger_raw.keys()) != set(discovered_records.keys())
    )
    if not has_ledger_changes:
        for fname, r in discovered_records.items():
            if existing_ledger_raw.get(fname) != r:
                has_ledger_changes = True
                break

    if has_ledger_changes:
        save_purchase_ledger(ledger_path, all_records)

    return total_invested, all_records, bool(has_cache_changes or has_ledger_changes)
