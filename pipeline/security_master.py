"""The stock master: every listed share's AMFI market cap and SEBI sector, kept in storage and grown over time.

One Parquet file, reference/security_master.parquet, one row per stock per date it applies from:

    isin, symbol, name, market_cap, industry, sector, as_of, source, added_on, note

source says where a row came from: "amfi" (an AMFI half-yearly list; as_of is the list's date, 30 June or
31 December), "supplementary" (the SIF parser's list of shares listed after the June 2026 list), or "manual"
(entered on the Stocks tab; as_of is the first day of the month it was entered for). Rows are only added, never
changed, so an old month keeps reading what applied then.

The parsers still read their own AMFI lists (parsers/*/market_cap_mapping). The master is applied on top of
their output (fill): it fills listed shares the parser left without a market cap or sector, and when it holds the
AMFI list of a disclosure's own half-year, that list's market cap wins (so OCT-DEC 2026, parsed with the June
2026 list until the December list comes out, are corrected once that list is loaded here).

Which list a month uses follows the parsers: Jan-Jun -> the list dated 30 June of that year, Jul-Dec -> 31
December (list_date).
"""
import io
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from pipeline import blob_store

MASTER = "reference/security_master.parquet"
AMFI_FILES = "reference/amfi"  # each uploaded AMFI list, kept as uploaded
COLUMNS = ["isin", "symbol", "name", "market_cap", "industry", "sector", "as_of", "source", "added_on", "note"]
CAPS = ("Large Cap", "Mid Cap", "Small Cap")
CAP_COLUMN = "Categorization as per SEBI Circular dated Oct 6, 2017"
ISIN_RX = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
SOURCE_RANK = {"manual": 3, "supplementary": 2, "amfi": 1}  # same as_of: the later kind of fix wins
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

HERE = Path(__file__).resolve().parents[1]
SEED_LISTS = HERE / "parsers" / "historical" / "excel" / "market_cap_mapping"
SEED_SUPPLEMENTARY = HERE / "parsers" / "sif" / "market_cap_mapping" / "supplementary"
SEED_NSE = SEED_LISTS / "nse_industry.csv"
SEBI_TABLE = HERE / "parsers" / "historical" / "excel" / "industry_sector_mapping" / "sebi_industry_classification.csv"

_lock = threading.Lock()
_cache: dict = {"version": None, "df": None, "tables": {}}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()


def list_date(year: int, month) -> date:
    """The AMFI list a disclosure month uses (the parsers' rule): Jan-Jun -> 30 June, Jul-Dec -> 31 December."""
    m = MONTHS.index(str(month).upper()[:3]) + 1 if not isinstance(month, int) else month
    return date(int(year), 6, 30) if m <= 6 else date(int(year), 12, 31)


# ---------------------------------------------------------------- storage

def _frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLUMNS)
    return df.astype({c: "string" for c in COLUMNS}).fillna("")


def _save(df: pd.DataFrame) -> None:
    buf = io.BytesIO()
    df[COLUMNS].astype({c: "string" for c in COLUMNS}).to_parquet(buf, index=False)
    blob_store.put_bytes(MASTER, buf.getvalue(), "application/vnd.apache.parquet")
    _cache.update(version=None, df=None, tables={})


def load(seed_if_missing: bool = False) -> pd.DataFrame | None:
    """The master (cached until its blob changes). None if it does not exist yet, unless seed_if_missing."""
    ver = blob_store.version(MASTER)
    if ver is None:
        if not seed_if_missing:
            return None
        with _lock:
            if blob_store.version(MASTER) is None:
                _save(seed())
        ver = blob_store.version(MASTER)
    if _cache["version"] != ver:
        data = blob_store.read_bytes(MASTER)
        df = pd.read_parquet(io.BytesIO(data)).astype({c: "string" for c in COLUMNS}).fillna("")
        _cache.update(version=ver, df=df, tables={})
    return _cache["df"]


# ---------------------------------------------------------------- reading AMFI lists

def _nse_sectors() -> dict[str, tuple[str, str]]:
    """symbol -> (industry, sector) as nseindia.com publishes them (nse_industry.csv)."""
    if not SEED_NSE.is_file():
        return {}
    d = pd.read_csv(SEED_NSE, dtype=str).fillna("")
    return {r.symbol.upper(): (r.industry, r.sector) for r in d.itertuples() if r.industry}


def amfi_rows(xlsx, as_of: date, nse: dict | None = None) -> list[dict]:
    """Rows of one AMFI half-yearly list (title row, then headers). A "New ISIN" (split, face value change) gets a
    row of its own with the same values."""
    df = pd.read_excel(xlsx, header=1, dtype=str)
    missing = [c for c in ("ISIN", "Company name", CAP_COLUMN) if c not in df.columns]
    if missing:
        raise ValueError(f"Not an AMFI market cap list: no column {', '.join(missing)}. "
                         "Upload the Excel as AMFI publishes it (title in row 1, headers in row 2).")
    nse = _nse_sectors() if nse is None else nse
    rows, seen = [], set()
    for r in df.to_dict("records"):
        isin = _s(r.get("ISIN")).upper()
        if not ISIN_RX.match(isin) or isin in seen:
            continue
        cap = _s(r.get(CAP_COLUMN))
        symbol = _s(r.get("NSE Symbol")) or _s(r.get("BSE Symbol"))
        industry, sector = _s(r.get("NSE Industry")), _s(r.get("NSE Sector"))
        if not sector and symbol.upper() in nse:
            industry, sector = nse[symbol.upper()]
        row = {"isin": isin, "symbol": symbol, "name": _s(r.get("Company name")),
               "market_cap": cap if cap in CAPS else "", "industry": industry, "sector": sector,
               "as_of": as_of.isoformat(), "source": "amfi", "added_on": _now(), "note": ""}
        rows.append(row)
        seen.add(isin)
        new = _s(r.get("New ISIN")).upper()
        if ISIN_RX.match(new) and new not in seen:
            rows.append({**row, "isin": new, "note": f"new ISIN of {isin}"})
            seen.add(new)
    return rows


def title_date(xlsx) -> date | None:
    """The date an AMFI list covers, from its title ("... six months ended 30 June 2026")."""
    title = _s(pd.read_excel(xlsx, header=None, nrows=1, dtype=str).iloc[0, 0])
    m = re.search(r"ended\s+(\d{1,2})(?:st|th)?\s+(June|December)[,\s]+(\d{4})", title, re.I)
    if not m:
        return None
    return date(int(m.group(3)), 6, 30) if m.group(2).lower() == "june" else date(int(m.group(3)), 12, 31)


def seed() -> pd.DataFrame:
    """The first master, from the lists the parsers carry: every AMFI half-yearly list, then the supplementary
    list's shares that no half-yearly list has."""
    nse = _nse_sectors()
    rows = []
    for f in sorted(SEED_LISTS.glob("20*/market_cap_*.xlsx")):
        m = re.fullmatch(r"market_cap_(June|December)_(\d{4})\.xlsx", f.name)
        if m:
            rows += amfi_rows(f, date(int(m.group(2)), 6, 30) if m.group(1) == "June" else date(int(m.group(2)), 12, 31), nse)
    known = {r["isin"] for r in rows}
    for f in sorted(SEED_SUPPLEMENTARY.glob("*.xlsx")):
        d = pd.read_excel(f, dtype=str)
        if not {"Company Name", "ISIN Code", "Market Cap"} <= set(d.columns):
            continue
        for r in d.to_dict("records"):
            isin = _s(r.get("ISIN Code")).upper()
            if not ISIN_RX.match(isin) or isin in known:
                continue
            symbol = _s(r.get("NSE Symbol")) or _s(r.get("BSE Symbol"))
            industry, sector = nse.get(symbol.upper(), ("", ""))
            cap = _s(r.get("Market Cap"))
            rows.append({"isin": isin, "symbol": symbol, "name": _s(r.get("Company Name")),
                         "market_cap": cap if cap in CAPS else "", "industry": industry, "sector": sector,
                         "as_of": "2026-07-31", "source": "supplementary", "added_on": _now(),
                         "note": f"{f.name}: listed after the June 2026 AMFI list"})
            known.add(isin)
    return _frame(rows)


# ---------------------------------------------------------------- lookup and fill

def _table(year: int, month) -> dict[str, dict]:
    """isin -> the row a disclosure month uses: the AMFI list of its own half-year first; else the newest row
    dated on or before that list; else the nearest later one. "exact" marks the first case."""
    df = load()
    if df is None:
        return {}
    want = list_date(year, month).isoformat()
    if want in _cache["tables"]:
        return _cache["tables"][want]
    out: dict[str, tuple] = {}
    for r in df.to_dict("records"):
        isin = r["isin"]
        exact = r["source"] == "amfi" and r["as_of"] == want
        before = r["as_of"] <= want
        # higher key wins: exact list, then on-or-before (newest, later kind of fix), then later (nearest)
        key = (exact, before, r["as_of"] if before else _neg(r["as_of"]), SOURCE_RANK.get(r["source"], 0))
        if isin not in out or key > out[isin][0]:
            out[isin] = (key, {**r, "exact": exact})
    table = {k: v[1] for k, v in out.items()}
    _cache["tables"][want] = table
    return table


def _neg(iso: str) -> str:
    """Sorts later dates first, so the nearest later row wins among later ones."""
    return "".join(chr(ord("9") - ord(c) + ord("0")) if c.isdigit() else c for c in iso)


def checked(row: dict) -> bool:
    """Listed Indian shares need a market cap and a sector; derivatives, foreign and unlisted shares have neither."""
    return row.get("subType") == "Listed Equity" and bool(row.get("isin"))


def fill(holdings: dict, year: int, month) -> dict | None:
    """Fill (in place) market cap, sector and symbol of a parsed file's listed shares from the master.
    Returns what changed, or None when there is no master yet."""
    table = _table(year, month)
    if not table:
        return None
    stats = {"filled_market_cap": 0, "updated_market_cap": 0, "filled_sector": 0,
             "list": list_date(year, month).isoformat(), "exact_list": False}
    for cats in holdings.values():
        for funds in cats.values():
            for f in funds:
                for rows in f.values():
                    if not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, dict) or not checked(row):
                            continue
                        hit = table.get(str(row["isin"]).upper())
                        if not hit:
                            continue
                        stats["exact_list"] |= hit["exact"]
                        if hit["market_cap"]:
                            if not row.get("market_cap"):
                                row["market_cap"] = hit["market_cap"]
                                stats["filled_market_cap"] += 1
                            elif hit["exact"] and row["market_cap"] != hit["market_cap"]:
                                row["market_cap"] = hit["market_cap"]
                                stats["updated_market_cap"] += 1
                        if not row.get("sector") and hit["sector"]:
                            row["sector"] = hit["sector"]
                            row["industry"] = row.get("industry") or hit["industry"]
                            stats["filled_sector"] += 1
                        if not row.get("symbol") and hit["symbol"]:
                            row["symbol"] = hit["symbol"]
    return stats


def changed(stats: dict | None) -> bool:
    return bool(stats) and any(stats[k] for k in ("filled_market_cap", "updated_market_cap", "filled_sector"))


# ---------------------------------------------------------------- months

def _done_files(fund: str, year: int, mon: str) -> list[str]:
    from pipeline import parse_jobs
    prefix = parse_jobs.month_prefix(parse_jobs.PORTFOLIO_TYPE[fund], year, mon)
    idx = blob_store.get_json(f"{blob_store.PARSED}/{prefix}/_index.json") or {}
    return sorted(s for s, e in idx.items() if (e or {}).get("status") == "done" and (e or {}).get("kind", "portfolio") == "portfolio")


def apply_month(fund: str, year: int, mon: str) -> dict:
    """Fill every parsed portfolio file of one month from the master, without parsing the Excel again."""
    from pipeline import parse_jobs
    load(seed_if_missing=True)
    files = _done_files(fund, year, mon)
    changed_files, totals = 0, {"filled_market_cap": 0, "updated_market_cap": 0, "filled_sector": 0}

    def one(source):
        r = blob_store.get_json(blob_store.parsed_path(source))
        if not r or r.get("status") != "done":
            return None
        stats = fill(r.get("holdings") or {}, r.get("year") or year, r.get("month") or mon)
        if not changed(stats):
            return None
        at = _now()
        prev = r.get("stock_fill") or {}
        r["stock_fill"] = {**stats, "at": at, "runs": int(prev.get("runs") or 0) + 1}
        r["stock_fill_at"] = at
        blob_store.put_json(blob_store.parsed_path(source), r)
        parse_jobs._update_index(source, parse_jobs._summary(r))
        return stats

    with ThreadPoolExecutor(8) as ex:
        for stats in ex.map(one, files):
            if stats:
                changed_files += 1
                for k in totals:
                    totals[k] += stats[k]
    return {"fund": fund, "year": year, "month": mon, "files": len(files), "changed_files": changed_files, **totals}


def missing(fund: str, year: int, mon: str) -> dict:
    """Listed shares in one month's parsed files that still have no market cap or no sector, one entry per ISIN."""
    files = _done_files(fund, year, mon)
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda s: blob_store.get_json(blob_store.parsed_path(s)), files))
    out: dict[str, dict] = {}
    for source, r in zip(files, results):
        for cats in ((r or {}).get("holdings") or {}).values():
            for funds in cats.values():
                for f in funds:
                    for rows in f.values():
                        if not isinstance(rows, list):
                            continue
                        for row in rows:
                            if not isinstance(row, dict) or not checked(row):
                                continue
                            gaps = [k for k in ("market_cap", "sector") if not row.get(k)]
                            if not gaps:
                                continue
                            isin = str(row["isin"]).upper()
                            e = out.setdefault(isin, {"isin": isin, "name": row.get("instrument") or "",
                                                      "symbol": row.get("symbol") or "", "industry": row.get("industry") or "",
                                                      "sector": row.get("sector") or "", "market_cap": row.get("market_cap") or "",
                                                      "missing": [], "funds": [], "max_pct": 0.0})
                            e["missing"] = sorted(set(e["missing"]) | set(gaps))
                            e["sector"] = e["sector"] or row.get("sector") or ""
                            fund_name = f.get("fund_name") or ""
                            if fund_name and fund_name not in e["funds"]:
                                e["funds"].append(fund_name)
                            try:
                                e["max_pct"] = max(e["max_pct"], float(row.get("holdings") or 0))
                            except (TypeError, ValueError):
                                pass
    items = sorted(out.values(), key=lambda e: (-len(e["funds"]), -e["max_pct"], e["name"]))
    return {"fund": fund, "year": year, "month": mon, "files": len(files), "stocks": items,
            "list": list_date(year, mon).isoformat()}


# ---------------------------------------------------------------- changes

def status() -> dict:
    df = load(seed_if_missing=True)
    amfi = df[df["source"] == "amfi"]
    lists = sorted(amfi["as_of"].dropna().unique().tolist())
    return {"path": MASTER, "rows": int(len(df)), "stocks": int(df["isin"].nunique()),
            "amfi_lists": [{"as_of": d, "stocks": int((amfi["as_of"] == d).sum())} for d in lists],
            "supplementary": int((df["source"] == "supplementary").sum()),
            "manual": df[df["source"] == "manual"].sort_values("added_on", ascending=False).head(200).fillna("").to_dict("records"),
            "updated": blob_store.version(MASTER), "sectors": sectors()}


def sectors() -> list[str]:
    """SEBI's sector names (the parser's spelling), for hand entry."""
    try:
        return sorted(pd.read_csv(SEBI_TABLE, dtype=str)["sector"].dropna().unique().tolist())
    except Exception:
        return []


def add_manual(entries: list[dict], year: int, mon: str) -> int:
    """Add hand-entered stocks (from the month they are entered for). A second entry for the same ISIN and month
    replaces the first."""
    as_of = date(int(year), MONTHS.index(mon.upper()[:3]) + 1, 1).isoformat()
    rows = []
    for e in entries:
        isin = _s(e.get("isin")).upper()
        cap, sector = _s(e.get("market_cap")), _s(e.get("sector"))
        if not ISIN_RX.match(isin):
            raise ValueError(f"Not an ISIN: {isin or '(blank)'}")
        if cap and cap not in CAPS:
            raise ValueError(f"{isin}: market cap must be one of {', '.join(CAPS)}")
        if not cap and not sector:
            continue
        rows.append({"isin": isin, "symbol": _s(e.get("symbol")), "name": _s(e.get("name")), "market_cap": cap,
                     "industry": _s(e.get("industry")), "sector": sector, "as_of": as_of, "source": "manual",
                     "added_on": _now(), "note": _s(e.get("note"))})
    if not rows:
        return 0
    with _lock:
        df = load(seed_if_missing=True)
        keys = {(r["isin"], as_of) for r in rows}
        keep = ~((df["source"] == "manual") & pd.Series([(i, a) in keys for i, a in zip(df["isin"], df["as_of"])], index=df.index))
        _save(pd.concat([df[keep], _frame(rows)], ignore_index=True))
    return len(rows)


def add_amfi_list(data: bytes, filename: str, as_of: date | None = None) -> dict:
    """Load a new AMFI half-yearly list. Its date comes from its title, or as_of when the title has none; a list
    already loaded for that date is replaced."""
    try:
        found = title_date(io.BytesIO(data))
    except Exception as e:
        raise ValueError(f"Could not read {Path(filename).name} as an Excel file ({type(e).__name__}). "
                         "Upload the AMFI list as AMFI publishes it (.xlsx).") from e
    if found and as_of and found != as_of:
        raise ValueError(f"The file's title says it covers the half-year ended {found:%d %B %Y}, not {as_of:%d %B %Y}.")
    as_of = found or as_of
    if not as_of:
        raise ValueError("The file's title does not say which half-year it covers: pick it.")
    rows = amfi_rows(io.BytesIO(data), as_of)
    if len(rows) < 1000:
        raise ValueError(f"Only {len(rows)} stocks with an ISIN: an AMFI list has about 5,000.")
    name = f"market_cap_{'June' if as_of.month == 6 else 'December'}_{as_of.year}{Path(filename).suffix.lower() or '.xlsx'}"
    blob_store.put_bytes(f"{AMFI_FILES}/{name}", data)
    with _lock:
        df = load(seed_if_missing=True)
        keep = ~((df["source"] == "amfi") & (df["as_of"] == as_of.isoformat()))
        replaced = int((~keep).sum())
        _save(pd.concat([df[keep], _frame(rows)], ignore_index=True))
    return {"as_of": as_of.isoformat(), "stocks": len(rows), "replaced": replaced, "stored_as": f"{AMFI_FILES}/{name}"}


def months_of_list(as_of: date) -> list[str]:
    """The disclosure months that use this list."""
    return MONTHS[:6] if as_of.month == 6 else MONTHS[6:]
