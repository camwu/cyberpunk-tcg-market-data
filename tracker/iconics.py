"""
Welcome to Night City Iconic card comparison engine.
Analyzes market price spreads and collection ownership between Beta and Retail
printings across alternate-art Iconic cards (#141 - #171).
"""

from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import statistics
import sys
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from tracker.constants import (
    REPO_ROOT,
    REPO_CARDS_FILE,
    REPO_PRICES_DIR,
    REPO_DATA_DIR,
    EOR_S1_GROUP,
)
from tracker.config import load_config
from tracker.iconics_common import (
    ValidatedCollectionRow,
    compute_quantiles,
    extract_finish_price,
    load_validated_collection_rows,
)
from tracker.iconics_html import generate_html_dashboard
from tracker.valuation import sanitize_card_name

WNC_BETA_GROUP = "Welcome to Night City - Beta"
WNC_RETAIL_GROUP = "Welcome to Night City - Retail"
WNC_BT_BETA_GROUP = "Box Toppers - Beta"
WNC_BT_RETAIL_GROUP = "Box Toppers - Retail"
NCB_S1_GROUP = "Night City Brawl Season 1"
NCB_BRAWL_CHAMP_VARIANT = "Brawl Champ"

EOR_SEC_BASE = "EOR"
EOR_SEC_STAMPED = "EOR-STAMPED"
EOR_SEC_SERIALIZED = "EOR-SERIALIZED"

_EOR_STAMP_SUFFIXES: Tuple[str, ...] = ("Open Regional", "Finalist", "Champion")
_EOR_STAMPED_OVERRIDE_MAP: Dict[str, str] = {"055": "Champion"}
_EOR_BASE_PRINT_NUMBERS: Set[str] = {
    "001", "002", "003", "004", "005", "006", "007",
    "012", "013", "014", "015",
}
_EOR_SERIALIZED_REPRINT_PRINT_NUMBERS: Set[str] = {
    "034", "038", "040", "041", "044", "047", "048", "049", "050", "053",
}
_EOR_METADATA_FALLBACKS: Dict[str, Dict[str, str]] = {
    "055": {"cardType": "Gear"},
}

TIER_MAP: Dict[str, str] = {
    "IL": "Legends",
    "IO": "Others",
    "IS": "Secrets",
    "BT": "Box Toppers",
}

_ICONIC_TIERS: Set[str] = {"IL", "IO", "IS"}
_NOVA_RARE_RAW_RARITIES: Set[str] = {"NR", "Nova Rare"}


@dataclass
class IconicCardPair:
    print_number: str
    card_name: str
    tier: str
    valid_finish: str
    beta_product_id: Optional[int]
    retail_product_id: Optional[int]
    beta_price: Optional[float]
    retail_price: Optional[float]
    spread: Optional[float]
    beta_premium_pct: Optional[float]
    beta_owned: int
    retail_owned: int
    color: Optional[str] = None
    card_type: Optional[str] = None
    beta_expansion: str = WNC_BETA_GROUP
    retail_expansion: str = WNC_RETAIL_GROUP

    @property
    def pair_complete(self) -> bool:
        """Indicates whether at least one copy is owned in both Beta and Retail printings."""
        return self.beta_owned > 0 and self.retail_owned > 0


@dataclass
class PromoSetCard:
    print_number: str
    card_name: str
    rarity: str
    valid_finish: str
    product_id: Optional[int]
    price: Optional[float]
    owned: int
    color: Optional[str] = None
    card_type: Optional[str] = None
    expansion: str = NCB_S1_GROUP
    variant: Optional[str] = None
    category: Optional[str] = None
    base_print_number: Optional[str] = None
    is_serialized: bool = False
    eor_variant: Optional[str] = None


@dataclass
class TierSummary:
    name: str
    total_cards: int
    priced_pairs_count: int
    beta_owned_count: int
    retail_owned_count: int
    beta_median: Optional[float]
    retail_median: Optional[float]
    spread: Optional[float]
    beta_min: Optional[float] = None
    beta_p25: Optional[float] = None
    beta_p75: Optional[float] = None
    beta_max: Optional[float] = None
    retail_min: Optional[float] = None
    retail_p25: Optional[float] = None
    retail_p75: Optional[float] = None
    retail_max: Optional[float] = None
    beta_set_total: Optional[float] = None
    retail_set_total: Optional[float] = None
    set_premium_dlr: Optional[float] = None
    set_premium_pct: Optional[float] = None
    beta_physical_owned: int = 0
    retail_physical_owned: int = 0


def resolve_latest_price_file(prices_dir: Path = REPO_PRICES_DIR) -> Optional[Path]:
    """Finds prices/latest.json or the newest dated price JSON file."""
    latest = prices_dir / "latest.json"
    if latest.is_file():
        return latest
    dated_files = sorted(prices_dir.glob("*.json"))
    if dated_files:
        return dated_files[-1]
    return None


def get_historical_price_files(prices_dir: Path = REPO_PRICES_DIR) -> List[Path]:
    """Returns dated price files (YYYY-MM-DD.json) sorted descending chronologically."""
    files = [
        f for f in prices_dir.glob("*.json")
        if f.name != "latest.json" and len(f.stem) == 10 and f.stem.replace("-", "").isdigit()
    ]
    files.sort(key=lambda p: p.stem, reverse=True)
    return files


def _resolve_product_finish_or_none(
    product_id: Optional[int],
    card_label: str,
    latest_prices: Dict[str, Any],
    historical_files: List[Path],
    snapshot_cache: Dict[Path, Dict[str, Any]],
) -> Optional[str]:
    """
    Derives the valid normalized finish for a product from price records.
    Returns None when no price records or finish keys exist across history,
    and raises ValueError on missing productId or multiple distinct finishes.
    """
    if not product_id:
        raise ValueError(f"Missing productId for {card_label}")

    pid_str = str(product_id)

    # Check latest prices
    p_data = latest_prices.get(pid_str)
    if isinstance(p_data, dict) and p_data:
        raw_keys = list(p_data.keys())
    else:
        raw_keys = []

    # If absent in latest, scan historical snapshots until found
    if not raw_keys:
        for fpath in historical_files:
            if fpath not in snapshot_cache:
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        snapshot_cache[fpath] = json.load(f).get("prices", {})
                except Exception:
                    snapshot_cache[fpath] = {}
            hist_pdata = snapshot_cache[fpath].get(pid_str)
            if isinstance(hist_pdata, dict) and hist_pdata:
                raw_keys = list(hist_pdata.keys())
                break

    if not raw_keys:
        return None

    normalized_finishes: Set[str] = set()
    for k in raw_keys:
        k_upper = str(k).strip().upper()
        if k_upper in ("NORMAL", "STANDARD"):
            normalized_finishes.add("Standard")
        elif k_upper == "FOIL":
            normalized_finishes.add("Foil")
        else:
            normalized_finishes.add(str(k).strip())

    if len(normalized_finishes) > 1:
        raise ValueError(
            f"Ambiguous multiple finishes for {card_label} (productId={product_id}): {sorted(normalized_finishes)}"
        )

    return next(iter(normalized_finishes))


def resolve_product_finish(
    product_id: Optional[int],
    card_label: str,
    latest_prices: Dict[str, Any],
    historical_files: List[Path],
    snapshot_cache: Dict[Path, Dict[str, Any]],
) -> str:
    """
    Derives the valid normalized finish for a product from price records.
    Normalizes 'Normal' -> 'Standard'.
    Raises ValueError if product has zero records across all history, or multiple distinct finishes.
    """
    finish = _resolve_product_finish_or_none(
        product_id,
        card_label,
        latest_prices,
        historical_files,
        snapshot_cache,
    )
    if finish is None:
        raise ValueError(
            f"No price records or finish keys found across catalog history for {card_label} (productId={product_id})"
        )
    return finish


def resolve_card_price_unbounded(
    product_id: Optional[int],
    preferred_finish: str,
    latest_prices: Dict[str, Any],
    historical_files: List[Path],
    snapshot_cache: Dict[Path, Dict[str, Any]],
) -> Optional[float]:
    """
    Resolves card market price for preferred_finish from latest prices or carries forward from historical snapshots.
    Lazily loads historical price files into snapshot_cache.
    Returns None (N/A) if unpriced across all history.
    """
    if not product_id:
        return None

    pid_str = str(product_id)
    latest_data = latest_prices.get(pid_str)
    price = extract_finish_price(latest_data, preferred_finish)
    if price is not None and price > 0.0:
        return price

    # Scan historical files descending
    for fpath in historical_files:
        if fpath not in snapshot_cache:
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    snapshot_cache[fpath] = json.load(f).get("prices", {})
            except Exception:
                snapshot_cache[fpath] = {}
        hist_prices = snapshot_cache[fpath]
        h_data = hist_prices.get(pid_str)
        hist_price = extract_finish_price(h_data, preferred_finish)
        if hist_price is not None and hist_price > 0.0:
            return hist_price

    return None


class CatalogContext(NamedTuple):
    card_items: List[dict]
    latest_prices: Dict[str, Any]
    historical_files: List[Path]
    snapshot_cache: Dict[Path, Dict[str, Any]]
    cards_path: Path
    prices_dir: Path


def _load_catalog_and_price_context(
    cards_path: Path,
    prices_dir: Path,
) -> CatalogContext:
    """Loads catalog items and initializes latest/historical price caches."""
    if not cards_path.is_file():
        raise FileNotFoundError(f"Missing cards catalog at {cards_path}")

    with open(cards_path, "r", encoding="utf-8") as f:
        catalog = json.load(f)

    card_items = [v for k, v in catalog.items() if k != "_groups"]
    latest_path = resolve_latest_price_file(prices_dir)
    latest_prices: Dict[str, Any] = {}
    if latest_path and latest_path.is_file():
        with open(latest_path, "r", encoding="utf-8") as f:
            latest_prices = json.load(f).get("prices", {})

    historical_files = get_historical_price_files(prices_dir)
    snapshot_cache: Dict[Path, Dict[str, Any]] = {}
    return CatalogContext(card_items, latest_prices, historical_files, snapshot_cache, cards_path, prices_dir)


def _resolve_catalog_context(
    catalog_context: Optional[CatalogContext],
    cards_path: Path,
    prices_dir: Path,
) -> CatalogContext:
    """Validates an injected CatalogContext against target paths or loads a fresh one."""
    if catalog_context is None:
        return _load_catalog_and_price_context(cards_path, prices_dir)
    if (catalog_context.cards_path.resolve(), catalog_context.prices_dir.resolve()) != (
        cards_path.resolve(),
        prices_dir.resolve(),
    ):
        raise ValueError(
            "CatalogContext path mismatch: "
            f"context=({catalog_context.cards_path}, {catalog_context.prices_dir}) "
            f"vs requested=({cards_path}, {prices_dir})"
        )
    return catalog_context


def _collect_owned_counts_by_variant(
    collection_path: Optional[str],
    validated_rows: Optional[List[ValidatedCollectionRow]],
    expected_finishes: Dict[Tuple[str, str], str],
    matched_expansions: Set[str],
    empty_match_warning: Optional[str] = None,
    target_variant: Optional[str] = None,
) -> Tuple[Dict[Tuple[str, str, str, str], int], Optional[str], Optional[str]]:
    """Aggregates validated collection quantities keyed by (expansion, printNumber, finish, variant)."""
    owned_counts: Dict[Tuple[str, str, str, str], int] = {}
    if not collection_path:
        return owned_counts, None, None

    if not os.path.isfile(collection_path):
        raise FileNotFoundError(
            f"Collection file not found: '{collection_path}'. "
            "Run with --sync-collection to download active collection, or provide --collection."
        )

    col_name = Path(collection_path).name
    mtime_ts = os.path.getmtime(collection_path)
    col_mtime_date = datetime.date.fromtimestamp(mtime_ts).isoformat()

    if validated_rows is None:
        validated_rows = load_validated_collection_rows(collection_path)

    total_rows = len(validated_rows)
    matched_rows = 0

    for vrow in validated_rows:
        exp = vrow.expansion
        pnum = vrow.print_number
        if exp in matched_expansions:
            matched_rows += 1

        row_variant_entries: List[Tuple[str, int]] = []
        if vrow.lot_variants is not None:
            for _, lot_qty, lot_variant in vrow.lot_variants:
                if lot_qty <= 0:
                    continue
                var_key = (lot_variant or "").strip()
                if target_variant is None or var_key == target_variant:
                    row_variant_entries.append((var_key, lot_qty))
        elif vrow.qty > 0 and (target_variant is None or target_variant == ""):
            row_variant_entries.append(("", vrow.qty))

        if not row_variant_entries:
            continue

        card_valid_finish = expected_finishes.get((exp, pnum))
        if card_valid_finish is not None and vrow.norm_finish != card_valid_finish:
            print(
                f"Warning: Collection row for {exp} #{pnum} has finish '{vrow.raw_finish}' but card is {card_valid_finish}-only. Excluding.",
                file=sys.stderr,
            )
            continue

        for var_key, lot_qty in row_variant_entries:
            key = (exp, pnum, vrow.norm_finish, var_key)
            owned_counts[key] = owned_counts.get(key, 0) + lot_qty

    if empty_match_warning and total_rows > 0 and matched_rows == 0:
        print(empty_match_warning, file=sys.stderr)

    return owned_counts, col_name, col_mtime_date


def _collect_owned_counts(
    collection_path: Optional[str],
    validated_rows: Optional[List[ValidatedCollectionRow]],
    expected_finishes: Dict[Tuple[str, str], str],
    matched_expansions: Set[str],
    empty_match_warning: Optional[str] = None,
) -> Tuple[Dict[Tuple[str, str, str], int], Optional[str], Optional[str]]:
    """Aggregates validated non-variant collection quantities and flags finish mismatches."""
    by_variant, col_name, col_mtime_date = _collect_owned_counts_by_variant(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions=matched_expansions,
        empty_match_warning=empty_match_warning,
        target_variant="",
    )
    regular_counts = {
        (exp, pnum, fin): qty
        for (exp, pnum, fin, variant), qty in by_variant.items()
        if not variant
    }
    return regular_counts, col_name, col_mtime_date


def _collect_variant_owned_counts(
    collection_path: Optional[str],
    validated_rows: Optional[List[ValidatedCollectionRow]],
    expected_finishes: Dict[Tuple[str, str], str],
    matched_expansions: Set[str],
    target_variant: str,
) -> Tuple[Dict[Tuple[str, str, str, str], int], Optional[str], Optional[str]]:
    """Aggregates validated collection quantities strictly for target_variant."""
    return _collect_owned_counts_by_variant(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions=matched_expansions,
        target_variant=target_variant,
    )


def _format_orphan_entries(keys: List[str], cards_by_key: Dict[str, dict], expansion: str) -> str:
    """Formats orphaned card keys alongside card name and expansion details."""
    details = []
    for k in keys:
        c = cards_by_key[k]
        raw_pnum = str(c.get("printNumber") or k).strip()
        cname = sanitize_card_name(c.get("name") or "")
        details.append(f"#{raw_pnum} '{cname}' in {expansion}")
    return f"{', '.join(keys)} ({'; '.join(details)})"


def _collect_validated_pair_group(
    card_items: List[dict],
    beta_group: str,
    retail_group: str,
    rarity_normalizer: Callable[[dict, str], Optional[str]],
    latest_prices: Dict[str, Any],
    historical_files: List[Path],
    snapshot_cache: Dict[Path, Dict[str, Any]],
    required: bool,
) -> List[Tuple[str, dict, dict, str, str]]:
    """
    Collects, pairs, and validates a Beta/Retail group pair independently.
    Returns tuples of (key, beta_card, retail_card, canonical_rarity, valid_finish).
    """
    beta_cards: Dict[str, dict] = {}
    retail_cards: Dict[str, dict] = {}
    beta_rarities: Dict[str, str] = {}
    retail_rarities: Dict[str, str] = {}

    for c in card_items:
        grp = c.get("groupName") or ""
        if grp not in (beta_group, retail_group):
            continue
        pnum = str(c.get("printNumber") or "").strip()
        if not pnum:
            continue

        norm_rarity = rarity_normalizer(c, grp)
        if norm_rarity is None:
            continue

        if grp == beta_group:
            clean_num = pnum.removeprefix("B")
            beta_cards[clean_num] = c
            beta_rarities[clean_num] = norm_rarity
        else:
            retail_cards[pnum] = c
            retail_rarities[pnum] = norm_rarity

    beta_keys = set(beta_cards.keys())
    retail_keys = set(retail_cards.keys())

    if not beta_keys and not retail_keys:
        if required:
            raise ValueError("No Welcome to Night City Iconic cards found in catalog.")
        return []

    orphaned_beta = sorted(beta_keys - retail_keys)
    orphaned_retail = sorted(retail_keys - beta_keys)
    if orphaned_beta or orphaned_retail:
        err_msg = []
        if orphaned_beta:
            err_msg.append(
                "Orphaned Beta print numbers without Retail pair: "
                + _format_orphan_entries(orphaned_beta, beta_cards, beta_group)
            )
        if orphaned_retail:
            err_msg.append(
                "Orphaned Retail print numbers without Beta pair: "
                + _format_orphan_entries(orphaned_retail, retail_cards, retail_group)
            )
        raise ValueError("Iconic card pairing mismatch: " + "; ".join(err_msg))

    matched_keys = sorted(beta_keys, key=lambda k: int(k) if k.isdigit() else k)
    validated_pairs: List[Tuple[str, dict, dict, str, str]] = []

    for k in matched_keys:
        b_card = beta_cards[k]
        r_card = retail_cards[k]
        b_rarity = beta_rarities[k]
        r_rarity = retail_rarities[k]
        card_name = sanitize_card_name(b_card.get("name") or r_card.get("name") or "")

        if b_rarity != r_rarity:
            raise ValueError(
                f"Rarity mismatch between Beta ({b_rarity}) and Retail ({r_rarity}) "
                f"for #{k} '{card_name}' ({beta_group} vs {retail_group})"
            )
        if b_rarity not in TIER_MAP:
            raise ValueError(f"Unrecognized Iconic rarity code '{b_rarity}' for #{k} '{card_name}'")

        b_pid = b_card.get("productId")
        r_pid = r_card.get("productId")
        b_finish = resolve_product_finish(
            b_pid,
            f"{beta_group} #{b_card.get('printNumber')} '{card_name}'",
            latest_prices,
            historical_files,
            snapshot_cache,
        )
        r_finish = resolve_product_finish(
            r_pid,
            f"{retail_group} #{r_card.get('printNumber')} '{card_name}'",
            latest_prices,
            historical_files,
            snapshot_cache,
        )
        if b_finish != r_finish:
            raise ValueError(
                f"Finish mismatch between Beta ({b_finish}) and Retail ({r_finish}) "
                f"for #{k} '{card_name}' ({beta_group} vs {retail_group})"
            )

        validated_pairs.append((k, b_card, r_card, b_rarity, b_finish))

    return validated_pairs


def _normalize_iconic_rarity(card: dict, _expansion: str) -> Optional[str]:
    raw_rarity = str(card.get("rarity") or "").strip()
    return raw_rarity if raw_rarity in _ICONIC_TIERS else None


def _normalize_box_topper_rarity(card: dict, expansion: str) -> str:
    raw_rarity = str(card.get("rarity") or "").strip()
    if raw_rarity not in _NOVA_RARE_RAW_RARITIES:
        pnum = str(card.get("printNumber") or "").strip()
        card_name = sanitize_card_name(card.get("name") or "")
        raise ValueError(
            f"Unrecognized Box Topper rarity '{raw_rarity}' in {expansion} for #{pnum} '{card_name}'"
        )
    return "BT"


def load_iconic_pairs(
    cards_path: Path = REPO_CARDS_FILE,
    prices_dir: Path = REPO_PRICES_DIR,
    collection_path: Optional[str] = None,
    validated_rows: Optional[List[ValidatedCollectionRow]] = None,
    catalog_context: Optional[CatalogContext] = None,
) -> Tuple[List[IconicCardPair], Optional[str], Optional[str]]:
    """
    Loads, dynamically validates, and pairs Welcome to Night City Iconic and Box Topper cards.
    Derives card finishes strictly from price records and enforces Beta/Retail consistency.
    Returns (pairs, collection_file_name, collection_mtime_date).
    """
    ctx = _resolve_catalog_context(catalog_context, cards_path, prices_dir)
    card_items = ctx.card_items
    latest_prices = ctx.latest_prices
    historical_files = ctx.historical_files
    snapshot_cache = ctx.snapshot_cache

    iconic_records = _collect_validated_pair_group(
        card_items=card_items,
        beta_group=WNC_BETA_GROUP,
        retail_group=WNC_RETAIL_GROUP,
        rarity_normalizer=_normalize_iconic_rarity,
        latest_prices=latest_prices,
        historical_files=historical_files,
        snapshot_cache=snapshot_cache,
        required=True,
    )
    box_topper_records = _collect_validated_pair_group(
        card_items=card_items,
        beta_group=WNC_BT_BETA_GROUP,
        retail_group=WNC_BT_RETAIL_GROUP,
        rarity_normalizer=_normalize_box_topper_rarity,
        latest_prices=latest_prices,
        historical_files=historical_files,
        snapshot_cache=snapshot_cache,
        required=False,
    )
    all_records = iconic_records + box_topper_records

    expected_finishes: Dict[Tuple[str, str], str] = {}
    for k, b_card, r_card, _rarity, valid_finish in all_records:
        beta_exp = str(b_card.get("groupName") or WNC_BETA_GROUP)
        retail_exp = str(r_card.get("groupName") or WNC_RETAIL_GROUP)
        b_pnum = str(b_card.get("printNumber") or f"B{k}").strip()
        r_pnum = str(r_card.get("printNumber") or k).strip()
        expected_finishes[(beta_exp, b_pnum)] = valid_finish
        expected_finishes[(retail_exp, r_pnum)] = valid_finish

    owned_counts, col_name, col_mtime_date = _collect_owned_counts(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions={WNC_BETA_GROUP, WNC_RETAIL_GROUP, WNC_BT_BETA_GROUP, WNC_BT_RETAIL_GROUP},
        empty_match_warning=(
            "Warning: Collection contains records but zero rows matched "
            "'Welcome to Night City - Beta', 'Welcome to Night City - Retail', "
            "'Box Toppers - Beta', or 'Box Toppers - Retail'."
        ),
    )

    pairs: List[IconicCardPair] = []
    for k, b_card, r_card, canonical_rarity, valid_finish in all_records:
        raw_name = b_card.get("name") or r_card.get("name") or ""
        card_name = sanitize_card_name(raw_name)
        tier = TIER_MAP[canonical_rarity]
        color = b_card.get("color") or r_card.get("color")
        card_type = b_card.get("cardType") or r_card.get("cardType")

        b_pid = b_card.get("productId")
        r_pid = r_card.get("productId")

        b_price = resolve_card_price_unbounded(b_pid, valid_finish, latest_prices, historical_files, snapshot_cache)
        r_price = resolve_card_price_unbounded(r_pid, valid_finish, latest_prices, historical_files, snapshot_cache)

        if b_price is not None and r_price is not None:
            spread = b_price - r_price
            beta_premium_pct = ((b_price - r_price) / r_price) * 100.0 if r_price > 0.0 else None
        else:
            spread = None
            beta_premium_pct = None

        beta_exp = str(b_card.get("groupName") or WNC_BETA_GROUP)
        retail_exp = str(r_card.get("groupName") or WNC_RETAIL_GROUP)
        b_pnum = str(b_card.get("printNumber") or f"B{k}").strip()
        r_pnum = str(r_card.get("printNumber") or k).strip()

        b_owned = owned_counts.get((beta_exp, b_pnum, valid_finish), 0)
        r_owned = owned_counts.get((retail_exp, r_pnum, valid_finish), 0)

        pairs.append(
            IconicCardPair(
                print_number=k,
                card_name=card_name,
                tier=tier,
                valid_finish=valid_finish,
                beta_product_id=b_pid,
                retail_product_id=r_pid,
                beta_price=b_price,
                retail_price=r_price,
                spread=spread,
                beta_premium_pct=beta_premium_pct,
                beta_owned=b_owned,
                retail_owned=r_owned,
                color=color,
                card_type=card_type,
                beta_expansion=beta_exp,
                retail_expansion=retail_exp,
            )
        )

    return pairs, col_name, col_mtime_date


def load_ncb_cards(
    cards_path: Path = REPO_CARDS_FILE,
    prices_dir: Path = REPO_PRICES_DIR,
    collection_path: Optional[str] = None,
    validated_rows: Optional[List[ValidatedCollectionRow]] = None,
    catalog_context: Optional[CatalogContext] = None,
) -> List[PromoSetCard]:
    """
    Dynamically loads single cards for Night City Brawl Season 1 ('Nova Rare').
    Returns [] when the catalog contains no cards for the set.
    """
    ctx = _resolve_catalog_context(catalog_context, cards_path, prices_dir)
    card_items = ctx.card_items
    latest_prices = ctx.latest_prices
    historical_files = ctx.historical_files
    snapshot_cache = ctx.snapshot_cache

    ncb_raw_cards: List[Tuple[str, dict]] = []
    for c in card_items:
        if c.get("groupName") != NCB_S1_GROUP:
            continue
        pnum = str(c.get("printNumber") or "").strip()
        if not pnum:
            continue
        raw_rarity = str(c.get("rarity") or "").strip()
        card_name = sanitize_card_name(c.get("name") or "")
        if raw_rarity not in _NOVA_RARE_RAW_RARITIES:
            raise ValueError(
                f"Unrecognized rarity '{raw_rarity}' in {NCB_S1_GROUP} for #{pnum} '{card_name}'"
            )
        ncb_raw_cards.append((pnum, c))

    if not ncb_raw_cards:
        return []

    ncb_raw_cards.sort(key=lambda item: (int(item[0]) if item[0].isdigit() else 9999, item[0]))

    expected_finishes: Dict[Tuple[str, str], str] = {}
    valid_finishes: Dict[str, str] = {}
    for pnum, c in ncb_raw_cards:
        card_name = sanitize_card_name(c.get("name") or "")
        pid = c.get("productId")
        valid_finish = resolve_product_finish(
            pid,
            f"{NCB_S1_GROUP} #{pnum} '{card_name}'",
            latest_prices,
            historical_files,
            snapshot_cache,
        )
        valid_finishes[pnum] = valid_finish
        expected_finishes[(NCB_S1_GROUP, pnum)] = valid_finish

    owned_counts, _col_name, _col_mtime = _collect_owned_counts(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions={NCB_S1_GROUP},
    )

    promo_cards: List[PromoSetCard] = []
    for pnum, c in ncb_raw_cards:
        card_name = sanitize_card_name(c.get("name") or "")
        valid_finish = valid_finishes[pnum]
        pid = c.get("productId")
        price = resolve_card_price_unbounded(pid, valid_finish, latest_prices, historical_files, snapshot_cache)
        owned = owned_counts.get((NCB_S1_GROUP, pnum, valid_finish), 0)
        promo_cards.append(
            PromoSetCard(
                print_number=pnum,
                card_name=card_name,
                rarity="Nova Rare",
                valid_finish=valid_finish,
                product_id=pid,
                price=price,
                owned=owned,
                color=c.get("color"),
                card_type=c.get("cardType"),
                expansion=NCB_S1_GROUP,
            )
        )

    return promo_cards


def load_ncb_champ_cards(
    cards_path: Path = REPO_CARDS_FILE,
    prices_dir: Path = REPO_PRICES_DIR,
    collection_path: Optional[str] = None,
    validated_rows: Optional[List[ValidatedCollectionRow]] = None,
    catalog_context: Optional[CatalogContext] = None,
) -> List[PromoSetCard]:
    """
    Loads Night City Brawl Season 1 '(Brawl Champ)' stamped cards paired to their base Nova Rares.
    Returns [] when the catalog contains no '(Brawl Champ)' entries.
    """
    ctx = _resolve_catalog_context(catalog_context, cards_path, prices_dir)
    card_items = ctx.card_items
    latest_prices = ctx.latest_prices
    historical_files = ctx.historical_files
    snapshot_cache = ctx.snapshot_cache

    variant_suffix = f" ({NCB_BRAWL_CHAMP_VARIANT})"
    suffix_lower = variant_suffix.lower()

    base_by_raw_name: Dict[str, List[Tuple[str, dict]]] = {}
    base_by_sanitized_name: Dict[str, List[Tuple[str, dict]]] = {}
    champ_raw_entries: List[dict] = []

    for c in card_items:
        if c.get("groupName") != NCB_S1_GROUP:
            continue
        pnum = str(c.get("printNumber") or "").strip()
        raw_name = (c.get("name") or "").strip()
        if pnum:
            if raw_name:
                base_by_raw_name.setdefault(raw_name.lower(), []).append((pnum, c))
            base_key = sanitize_card_name(raw_name).lower()
            if base_key:
                base_by_sanitized_name.setdefault(base_key, []).append((pnum, c))
        elif raw_name.lower().endswith(suffix_lower):
            champ_raw_entries.append(c)

    if not champ_raw_entries:
        return []

    paired_entries: List[Tuple[str, str, dict, dict]] = []
    for champ_c in champ_raw_entries:
        raw_champ_name = (champ_c.get("name") or "").strip()
        display_name = sanitize_card_name(raw_champ_name)
        raw_base_name = raw_champ_name[: -len(variant_suffix)].strip()
        matches = base_by_raw_name.get(raw_base_name.lower())
        if not matches:
            matches = base_by_sanitized_name.get(sanitize_card_name(raw_base_name).lower())
        if not matches:
            raise ValueError(
                f"Unmatched {NCB_BRAWL_CHAMP_VARIANT} entry in {NCB_S1_GROUP}: "
                f"'{display_name}' (productId={champ_c.get('productId')})"
            )
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous {NCB_BRAWL_CHAMP_VARIANT} base match in {NCB_S1_GROUP}: "
                f"'{display_name}' (productId={champ_c.get('productId')}) matched {len(matches)} base cards"
            )
        pnum, base_c = matches[0]
        raw_rarity = str(base_c.get("rarity") or "").strip()
        if raw_rarity not in _NOVA_RARE_RAW_RARITIES:
            base_name = sanitize_card_name(base_c.get("name") or "")
            raise ValueError(
                f"Unrecognized rarity '{raw_rarity}' in {NCB_S1_GROUP} for #{pnum} '{base_name}'"
            )
        paired_entries.append((pnum, display_name, champ_c, base_c))

    paired_entries.sort(key=lambda item: (int(item[0]) if item[0].isdigit() else 9999, item[0]))

    expected_finishes: Dict[Tuple[str, str], str] = {}
    valid_finishes: Dict[Tuple[str, Optional[int]], str] = {}
    for pnum, display_name, champ_c, base_c in paired_entries:
        pid = champ_c.get("productId")
        valid_finish = _resolve_product_finish_or_none(
            pid,
            f"{NCB_S1_GROUP} #{pnum} '{display_name}'",
            latest_prices,
            historical_files,
            snapshot_cache,
        )
        if valid_finish is None:
            base_pid = base_c.get("productId")
            base_finish = (
                _resolve_product_finish_or_none(
                    base_pid,
                    f"{NCB_S1_GROUP} #{pnum} '{sanitize_card_name(base_c.get('name') or '')}'",
                    latest_prices,
                    historical_files,
                    snapshot_cache,
                )
                if base_pid
                else None
            )
            valid_finish = base_finish or "Foil"
        valid_finishes[(pnum, pid)] = valid_finish
        expected_finishes[(NCB_S1_GROUP, pnum)] = valid_finish

    variant_counts, _col_name, _col_mtime = _collect_variant_owned_counts(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions={NCB_S1_GROUP},
        target_variant=NCB_BRAWL_CHAMP_VARIANT,
    )

    champ_cards: List[PromoSetCard] = []
    for pnum, display_name, champ_c, base_c in paired_entries:
        pid = champ_c.get("productId")
        valid_finish = valid_finishes[(pnum, pid)]
        price = resolve_card_price_unbounded(pid, valid_finish, latest_prices, historical_files, snapshot_cache)
        owned = variant_counts.get((NCB_S1_GROUP, pnum, valid_finish, NCB_BRAWL_CHAMP_VARIANT), 0)
        champ_cards.append(
            PromoSetCard(
                print_number=pnum,
                card_name=display_name,
                rarity="Nova Rare",
                valid_finish=valid_finish,
                product_id=pid,
                price=price,
                owned=owned,
                color=base_c.get("color"),
                card_type=base_c.get("cardType"),
                expansion=NCB_S1_GROUP,
                variant=NCB_BRAWL_CHAMP_VARIANT,
            )
        )

    return champ_cards


def _classify_eor_card(print_number: str, raw_name: str) -> Tuple[str, Optional[str], bool, str]:
    """
    Classifies an Edgerunner Open Season 1 card into (section, stamp_variant, is_serialized, eor_variant).
    Raises ValueError for unrecognized unstamped print numbers.
    """
    name_stripped = (raw_name or "").strip()
    name_lower = name_stripped.lower()
    for suffix in _EOR_STAMP_SUFFIXES:
        token = f" ({suffix.lower()})"
        if name_lower.endswith(token):
            return EOR_SEC_STAMPED, suffix, False, suffix.lower().replace(" ", "_")

    override_stamp = _EOR_STAMPED_OVERRIDE_MAP.get(print_number)
    if override_stamp:
        return EOR_SEC_STAMPED, override_stamp, False, override_stamp.lower().replace(" ", "_")

    if name_lower.endswith(" (serialized)"):
        return EOR_SEC_SERIALIZED, None, True, "unstamped"

    if print_number in _EOR_SERIALIZED_REPRINT_PRINT_NUMBERS:
        return EOR_SEC_SERIALIZED, None, True, "reprint"

    if print_number in _EOR_BASE_PRINT_NUMBERS:
        return EOR_SEC_BASE, None, False, "unstamped"

    raise ValueError(
        f"Unrecognized print number '{print_number}' in {EOR_S1_GROUP}: '{name_stripped}'"
    )


def _strip_eor_variant_suffix(raw_name: str, stamp_variant: Optional[str]) -> str:
    """Strips a trailing ' (<stamp_variant>)' suffix from an EOR card name."""
    name_stripped = (raw_name or "").strip()
    if not stamp_variant:
        return name_stripped
    suffix = f" ({stamp_variant})"
    if name_stripped.lower().endswith(suffix.lower()):
        return name_stripped[: -len(suffix)].strip()
    return name_stripped


def load_eor_cards(
    cards_path: Path = REPO_CARDS_FILE,
    prices_dir: Path = REPO_PRICES_DIR,
    collection_path: Optional[str] = None,
    validated_rows: Optional[List[ValidatedCollectionRow]] = None,
    catalog_context: Optional[CatalogContext] = None,
) -> List[PromoSetCard]:
    """
    Loads Edgerunner Open Season 1 Nova Rare cards split across EOR, EOR-STAMPED, and EOR-SERIALIZED.
    Inherits missing metadata for stamped variants, applies null-only fallbacks for #055,
    aggregates ownership across direct untagged, direct tagged, and tagged base rows,
    and warns on unmatched EOR stamp tags. Returns [] when no EOR cards exist in catalog.
    """
    ctx = _resolve_catalog_context(catalog_context, cards_path, prices_dir)
    card_items = ctx.card_items
    latest_prices = ctx.latest_prices
    historical_files = ctx.historical_files
    snapshot_cache = ctx.snapshot_cache

    eor_raw_cards: List[Tuple[str, dict]] = []
    base_by_raw_name: Dict[str, List[Tuple[str, dict]]] = {}
    base_by_sanitized_name: Dict[str, List[Tuple[str, dict]]] = {}

    for c in card_items:
        if c.get("groupName") != EOR_S1_GROUP:
            continue
        pnum = str(c.get("printNumber") or "").strip()
        if not pnum:
            continue
        raw_rarity = str(c.get("rarity") or "").strip()
        raw_name = (c.get("name") or "").strip()
        card_name = sanitize_card_name(raw_name)
        if raw_rarity not in _NOVA_RARE_RAW_RARITIES:
            raise ValueError(
                f"Unrecognized rarity '{raw_rarity}' in {EOR_S1_GROUP} for #{pnum} '{card_name}'"
            )
        eor_raw_cards.append((pnum, c))
        section_check, stamp_check, is_ser_check, _ = _classify_eor_card(pnum, raw_name)
        if section_check == EOR_SEC_BASE and not stamp_check and not is_ser_check:
            if raw_name:
                base_by_raw_name.setdefault(raw_name.lower(), []).append((pnum, c))
            san_key = card_name.lower()
            if san_key:
                base_by_sanitized_name.setdefault(san_key, []).append((pnum, c))

    if not eor_raw_cards:
        return []

    eor_raw_cards.sort(key=lambda item: (int(item[0]) if item[0].isdigit() else 9999, item[0]))

    classified_entries: List[Tuple[str, dict, str, Optional[str], bool, str, Optional[str], Optional[dict]]] = []
    for pnum, c in eor_raw_cards:
        raw_name = (c.get("name") or "").strip()
        section, stamp_variant, is_serialized, eor_variant = _classify_eor_card(pnum, raw_name)
        base_pnum: Optional[str] = None
        base_c: Optional[dict] = None
        if section == EOR_SEC_STAMPED and stamp_variant:
            base_name = _strip_eor_variant_suffix(raw_name, stamp_variant)
            if base_name.lower() != raw_name.lower():
                matches = base_by_raw_name.get(base_name.lower())
                if not matches:
                    matches = base_by_sanitized_name.get(sanitize_card_name(base_name).lower())
                if matches:
                    if len(matches) > 1:
                        raise ValueError(
                            f"Ambiguous base match in {EOR_S1_GROUP} for #{pnum} '{sanitize_card_name(raw_name)}'"
                        )
                    base_pnum, base_c = matches[0]
        classified_entries.append(
            (pnum, c, section, stamp_variant, is_serialized, eor_variant, base_pnum, base_c)
        )

    expected_finishes: Dict[Tuple[str, str], str] = {}
    valid_finishes: Dict[Tuple[str, Optional[int]], str] = {}
    for pnum, c, _section, _stamp, _is_ser, _eor_var, base_pnum, base_c in classified_entries:
        display_name = sanitize_card_name(c.get("name") or "")
        pid = c.get("productId")
        valid_finish = _resolve_product_finish_or_none(
            pid,
            f"{EOR_S1_GROUP} #{pnum} '{display_name}'",
            latest_prices,
            historical_files,
            snapshot_cache,
        )
        if valid_finish is None:
            base_finish = None
            if base_c is not None and base_c.get("productId"):
                base_display = sanitize_card_name(base_c.get("name") or "")
                base_finish = _resolve_product_finish_or_none(
                    base_c.get("productId"),
                    f"{EOR_S1_GROUP} #{base_pnum} '{base_display}'",
                    latest_prices,
                    historical_files,
                    snapshot_cache,
                )
            valid_finish = base_finish or "Foil"
        valid_finishes[(pnum, pid)] = valid_finish
        expected_finishes[(EOR_S1_GROUP, pnum)] = valid_finish

    all_eor_counts, _col_name, _col_mtime = _collect_owned_counts_by_variant(
        collection_path=collection_path,
        validated_rows=validated_rows,
        expected_finishes=expected_finishes,
        matched_expansions={EOR_S1_GROUP},
        target_variant=None,
    )

    consumed_variant_keys: Set[Tuple[str, str, str, str]] = set()
    eor_cards: List[PromoSetCard] = []
    for pnum, c, section, stamp_variant, is_serialized, eor_variant, base_pnum, base_c in classified_entries:
        display_name = sanitize_card_name(c.get("name") or "")
        pid = c.get("productId")
        valid_finish = valid_finishes[(pnum, pid)]
        price = resolve_card_price_unbounded(pid, valid_finish, latest_prices, historical_files, snapshot_cache)

        fallback_meta = _EOR_METADATA_FALLBACKS.get(pnum, {})
        color = c.get("color") or (base_c.get("color") if base_c else None) or fallback_meta.get("color")
        card_type = c.get("cardType") or (base_c.get("cardType") if base_c else None) or fallback_meta.get("cardType")

        owned = all_eor_counts.get((EOR_S1_GROUP, pnum, valid_finish, ""), 0)
        if section == EOR_SEC_STAMPED and stamp_variant:
            direct_tag_key = (EOR_S1_GROUP, pnum, valid_finish, stamp_variant)
            if direct_tag_key in all_eor_counts:
                owned += all_eor_counts[direct_tag_key]
                consumed_variant_keys.add(direct_tag_key)
            if base_pnum and base_pnum != pnum:
                base_tag_key = (EOR_S1_GROUP, base_pnum, valid_finish, stamp_variant)
                if base_tag_key in all_eor_counts:
                    owned += all_eor_counts[base_tag_key]
                    consumed_variant_keys.add(base_tag_key)

        eor_cards.append(
            PromoSetCard(
                print_number=pnum,
                card_name=display_name,
                rarity="Nova Rare",
                valid_finish=valid_finish,
                product_id=pid,
                price=price,
                owned=owned,
                color=color,
                card_type=card_type,
                expansion=EOR_S1_GROUP,
                variant=stamp_variant,
                category=section,
                base_print_number=base_pnum,
                is_serialized=is_serialized,
                eor_variant=eor_variant,
            )
        )

    for (exp, pnum, _fin, var_key), qty in sorted(all_eor_counts.items()):
        if exp == EOR_S1_GROUP and var_key and qty > 0 and (exp, pnum, _fin, var_key) not in consumed_variant_keys:
            print(
                f"Warning: {EOR_S1_GROUP} #{pnum} has stamp tag '{var_key}' ({qty} card(s)) "
                "with no matching stamped catalog card. Excluding from EOR counts.",
                file=sys.stderr,
            )

    return eor_cards


def build_tier_summary(name: str, pairs_subset: List[IconicCardPair]) -> TierSummary:
    """
    Builds paired-subset summary metrics for a tier.
    Medians, quantiles, and set values are strictly computed over pairs where both Beta and Retail prices exist.
    """
    total_cards = len(pairs_subset)
    b_owned_count = sum(1 for p in pairs_subset if p.beta_owned > 0)
    r_owned_count = sum(1 for p in pairs_subset if p.retail_owned > 0)
    b_physical_owned = sum(p.beta_owned for p in pairs_subset)
    r_physical_owned = sum(p.retail_owned for p in pairs_subset)

    # Paired subset: both prices exist
    priced_pairs = [p for p in pairs_subset if p.beta_price is not None and p.retail_price is not None]
    priced_count = len(priced_pairs)

    b_prices = [p.beta_price for p in priced_pairs if p.beta_price is not None]
    r_prices = [p.retail_price for p in priced_pairs if p.retail_price is not None]

    if priced_count > 0:
        b_med = statistics.median(b_prices)
        r_med = statistics.median(r_prices)
        reconciled_spread = b_med - r_med
        b_set_total = sum(b_prices)
        r_set_total = sum(r_prices)
        set_prem_dlr = b_set_total - r_set_total
        set_prem_pct = ((set_prem_dlr) / r_set_total) * 100.0 if r_set_total > 0 else None
    else:
        b_med = None
        r_med = None
        reconciled_spread = None
        b_set_total = None
        r_set_total = None
        set_prem_dlr = None
        set_prem_pct = None

    b_min, b_p25, _, b_p75, b_max = compute_quantiles(b_prices)
    r_min, r_p25, _, r_p75, r_max = compute_quantiles(r_prices)

    return TierSummary(
        name=name,
        total_cards=total_cards,
        priced_pairs_count=priced_count,
        beta_owned_count=b_owned_count,
        retail_owned_count=r_owned_count,
        beta_median=b_med,
        retail_median=r_med,
        spread=reconciled_spread,
        beta_min=b_min,
        beta_p25=b_p25,
        beta_p75=b_p75,
        beta_max=b_max,
        retail_min=r_min,
        retail_p25=r_p25,
        retail_p75=r_p75,
        retail_max=r_max,
        beta_set_total=b_set_total,
        retail_set_total=r_set_total,
        set_premium_dlr=set_prem_dlr,
        set_premium_pct=set_prem_pct,
        beta_physical_owned=b_physical_owned,
        retail_physical_owned=r_physical_owned,
    )


def format_currency_diff(val: Optional[float]) -> str:
    """Formats signed currency difference string. Returns N/A when None."""
    if val is None:
        return "N/A"
    sign = "+" if val >= 0 else "-"
    return f"{sign}${abs(val):,.2f}"


def _append_promo_summary_block(
    lines: List[str],
    header_title: str,
    cards: List[PromoSetCard],
) -> None:
    """Appends a formatted <=76-col summary block for a single-edition promo subset."""
    total = len(cards)
    owned_distinct = sum(1 for c in cards if c.owned > 0)
    physical = sum(c.owned for c in cards)
    priced = [c.price for c in cards if c.price is not None]
    med = statistics.median(priced) if priced else None
    set_total = sum(priced) if priced else None
    owned_val = sum((c.price or 0.0) * c.owned for c in cards if c.price is not None)
    unpriced_owned = sum(c.owned for c in cards if c.price is None and c.owned > 0)

    owned_str = f"{owned_distinct}/{total} ({physical} cards)"
    val_str = f"${owned_val:,.2f}"
    med_str = f"${med:,.2f}" if med is not None else "N/A"
    set_label = f"Set ({len(priced)}/{total} priced):"
    set_str = f"${set_total:,.2f}" if set_total is not None else "N/A"

    lines.append("")
    lines.append(f" {header_title} ".center(74, "-"))
    lines.append(f"  Owned:  {owned_str:<26}  Owned Value:      {val_str}")
    lines.append(f"  Median: {med_str:<26}  {set_label:<20}{set_str}")
    if unpriced_owned > 0:
        lines.append(f"  Note: Owned value excludes {unpriced_owned} unpriced card(s)")


def format_console_summary(
    tier_summaries: List[TierSummary],
    pairs: List[IconicCardPair],
    output_path: str,
    collection_name: Optional[str] = None,
    collection_mtime_date: Optional[str] = None,
    ncb_cards: Optional[List[PromoSetCard]] = None,
    ncb_champ_cards: Optional[List[PromoSetCard]] = None,
    eor_cards: Optional[List[PromoSetCard]] = None,
) -> str:
    """Renders the approved uncrowded 76-character console summary."""
    total_pairs_count = len(pairs)
    total_beta_owned_distinct = sum(1 for p in pairs if p.beta_owned > 0)
    total_retail_owned_distinct = sum(1 for p in pairs if p.retail_owned > 0)

    total_beta_cards = sum(p.beta_owned for p in pairs)
    total_retail_cards = sum(p.retail_owned for p in pairs)

    beta_owned_val = 0.0
    retail_owned_val = 0.0
    unpriced_owned_count = 0

    for p in pairs:
        if p.beta_owned > 0:
            if p.beta_price is not None:
                beta_owned_val += p.beta_price * p.beta_owned
            else:
                unpriced_owned_count += p.beta_owned
        if p.retail_owned > 0:
            if p.retail_price is not None:
                retail_owned_val += p.retail_price * p.retail_owned
            else:
                unpriced_owned_count += p.retail_owned

    total_owned_val = beta_owned_val + retail_owned_val
    out_name = Path(output_path).name

    lines = [
        "=============== Welcome to Night City: Iconics & Box Toppers ===============",
        "",
        "Category       Beta Owned  Retail Owned   Beta Med  Retail Med   Med Spread",
        "----------------------------------------------------------------------------",
    ]

    for ts in tier_summaries:
        b_ratio = f"{ts.beta_owned_count:>2}/{ts.total_cards}"
        r_ratio = f"{ts.retail_owned_count:>2}/{ts.total_cards}"
        b_med_str = f"${ts.beta_median:>6.2f}" if ts.beta_median is not None else f"{'N/A':>7}"
        r_med_str = f"${ts.retail_median:>6.2f}" if ts.retail_median is not None else f"{'N/A':>7}"
        spread_str = format_currency_diff(ts.spread)
        cat_label = f"{ts.name} ({ts.total_cards})"

        lines.append(
            f"{cat_label:<19}{b_ratio}         {r_ratio}    {b_med_str}     {r_med_str}     {spread_str:>8}"
        )

    lines.append("----------------------------------------------------------------------------")
    tot_b_str = f"{total_beta_owned_distinct:>2}/{total_pairs_count}"
    tot_r_str = f"{total_retail_owned_distinct:>2}/{total_pairs_count}"
    tot_label = f"Total ({total_pairs_count})"
    lines.append(f"{tot_label:<19}{tot_b_str}         {tot_r_str}")
    lines.append("")
    lines.append("Owned WNC Value:")
    b_val_str = f"${beta_owned_val:,.2f}"
    r_val_str = f"${retail_owned_val:,.2f}"
    tot_val_str = f"${total_owned_val:,.2f}"
    lines.append(f"{f'  Beta ({total_beta_cards} cards):':<22}{b_val_str:>11}")
    lines.append(f"{f'  Retail ({total_retail_cards} cards):':<22}{r_val_str:>11}")
    tot_line = f"{'  Total:':<22}{tot_val_str:>11}"
    if unpriced_owned_count > 0:
        tot_line += f" (excludes {unpriced_owned_count} unpriced card(s))"
    lines.append(tot_line)

    if ncb_cards:
        _append_promo_summary_block(lines, "Night City Brawl S1: Nova Rares", ncb_cards)

    if ncb_champ_cards:
        _append_promo_summary_block(lines, "Night City Brawl S1: Brawl Champ", ncb_champ_cards)

    if eor_cards:
        eor_base = [c for c in eor_cards if c.category == EOR_SEC_BASE]
        eor_stamped = [c for c in eor_cards if c.category == EOR_SEC_STAMPED]
        eor_serialized = [c for c in eor_cards if c.category == EOR_SEC_SERIALIZED]
        if eor_base:
            _append_promo_summary_block(lines, "Edgerunner Open S1: Nova Rares", eor_base)
        if eor_stamped:
            _append_promo_summary_block(lines, "Edgerunner Open S1: Stamped", eor_stamped)
        if eor_serialized:
            _append_promo_summary_block(lines, "Edgerunner Open S1: Serialized", eor_serialized)

    lines.append("")
    if collection_name and collection_mtime_date:
        lines.append(f"Collection: {collection_name} (modified {collection_mtime_date})")
    elif collection_name:
        lines.append(f"Collection: {collection_name}")
    lines.append(f"Report saved: {out_name}")
    lines.append("============================================================================")

    return "\n".join(lines)


def run_iconics_comparison(
    output_path: Optional[str] = None,
    collection_path: Optional[str] = None,
    cards_path: Path = REPO_CARDS_FILE,
    prices_dir: Path = REPO_PRICES_DIR,
    database_path: Optional[str] = None,
) -> Tuple[int, str]:
    """Executes the WNC Iconic and NCB Season 1 set trajectory pipeline end-to-end."""
    cfg = None
    if not collection_path or not output_path:
        cfg = load_config()

    if not collection_path:
        collection_path = cfg.collection_csv

    target_output = output_path
    if not target_output:
        if cfg and getattr(cfg, "output_report", None):
            parent = Path(cfg.output_report).parent
            target_output = str(parent / "set_price_trajectories.html")
        else:
            target_output = str(REPO_DATA_DIR / "set_price_trajectories.html")

    target_db = database_path if database_path is not None else (getattr(cfg, "database_path", None) if cfg else None)

    validated_rows: Optional[List[ValidatedCollectionRow]] = None
    if collection_path:
        if not os.path.isfile(collection_path):
            raise FileNotFoundError(
                f"Collection file not found: '{collection_path}'. "
                "Run with --sync-collection to download active collection, or provide --collection."
            )
        validated_rows = load_validated_collection_rows(collection_path)

    catalog_context = _load_catalog_and_price_context(cards_path, prices_dir)
    pairs, col_name, col_mtime = load_iconic_pairs(
        cards_path=cards_path,
        prices_dir=prices_dir,
        collection_path=collection_path,
        validated_rows=validated_rows,
        catalog_context=catalog_context,
    )
    ncb_cards = load_ncb_cards(
        cards_path=cards_path,
        prices_dir=prices_dir,
        collection_path=collection_path,
        validated_rows=validated_rows,
        catalog_context=catalog_context,
    )
    ncb_champ_cards = load_ncb_champ_cards(
        cards_path=cards_path,
        prices_dir=prices_dir,
        collection_path=collection_path,
        validated_rows=validated_rows,
        catalog_context=catalog_context,
    )
    eor_cards = load_eor_cards(
        cards_path=cards_path,
        prices_dir=prices_dir,
        collection_path=collection_path,
        validated_rows=validated_rows,
        catalog_context=catalog_context,
    )

    tier_order = ["Legends", "Others", "Secrets", "Box Toppers"]
    tier_summaries: List[TierSummary] = []
    for tname in tier_order:
        subset = [p for p in pairs if p.tier == tname]
        if subset:
            tier_summaries.append(build_tier_summary(tname, subset))

    generate_html_dashboard(
        pairs=pairs,
        prices_dir=prices_dir,
        collection_path=collection_path,
        output_path=target_output,
        database_path=target_db,
        validated_rows=validated_rows,
        ncb_cards=ncb_cards,
        ncb_champ_cards=ncb_champ_cards,
        eor_cards=eor_cards,
    )

    summary_text = format_console_summary(
        tier_summaries=tier_summaries,
        pairs=pairs,
        output_path=target_output,
        collection_name=col_name,
        collection_mtime_date=col_mtime,
        ncb_cards=ncb_cards,
        ncb_champ_cards=ncb_champ_cards,
        eor_cards=eor_cards,
    )

    pointer_file = os.path.join(str(REPO_ROOT), ".latest_sets_report")
    try:
        with open(pointer_file, "w", encoding="utf-8") as f:
            f.write(os.path.abspath(target_output))
    except OSError as e:
        print(f"Warning: Could not write latest sets report pointer to '{pointer_file}': {e}", file=sys.stderr)

    return 0, summary_text
