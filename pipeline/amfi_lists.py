"""The AMFI market-cap lists the portfolio parsers read: the lists each parser ships with, plus the half-years loaded
in Stock data ("Load AMFI list", kept in storage under reference/amfi/) that the parser does not ship.

Each parser finds its lists in a market_cap_mapping/ folder (<YEAR>/market_cap_<June|December>_<YEAR>.xlsx, plus the
ISIN-change, override and NSE industry tables). parser_dir() makes a copy of that folder once per process, adds the
stored lists it lacks, and returns it; parse_jobs gives it to the parser as MARKET_CAP_DIR. So a list loaded in the
app reaches the parsers without a push, and older years (2020-2023) can be parsed once their lists are loaded.

Kept as before:
  - a half-year the parser ships is read from the parser's own file, never from storage;
  - a stored list is used as uploaded, with the four NSE sector columns the shipped lists carry added to this copy
    (add_nse_industry.py's rule: by NSE symbol, else by an ISIN a shipped list has the sector for). The stored file
    and the stock master are not changed;
  - if storage can't be read, parser_dir() returns None and the parser reads its own folder.
Storage is listed again at most every CHECK_S seconds, so a list loaded in the running app is picked up.
"""
import csv
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

from pipeline import blob_store

HERE = Path(__file__).resolve().parents[1]
PARSER_LISTS = {"MF": HERE / "parsers" / "historical" / "excel" / "market_cap_mapping",
                "SIF": HERE / "parsers" / "sif" / "market_cap_mapping"}
STORED = "reference/amfi"  # security_master.AMFI_FILES
NAME_RX = re.compile(r"market_cap_(June|December)_(\d{4})\.xlsx")
NSE_COLUMNS = [("NSE Macro Sector", "macro_economic_sector"), ("NSE Sector", "sector"),
               ("NSE Industry", "industry"), ("NSE Basic Industry", "basic_industry")]
HEADER_ROW = 2  # title in row 1, column names in row 2 (as AMFI publishes it)
CHECK_S = 60

_lock = threading.Lock()
_state: dict[str, dict] = {}  # fund -> {"dir": Path, "lists": {name: (size, modified)}, "checked": monotonic}


def _s(v) -> str:
    return str(v).strip() if v is not None else ""


def _new_dir(fund: str) -> Path:
    d = Path(tempfile.mkdtemp(prefix=f"amfi-{fund.lower()}-"))
    shutil.copytree(PARSER_LISTS[fund], d, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "~$*"))
    return d


def _shipped(fund: str) -> set[str]:
    return {f.name for f in PARSER_LISTS[fund].glob("20*/market_cap_*.xlsx")}


def _sectors_by_isin(fund: str) -> dict[str, dict]:
    """ISIN -> NSE sector columns, from the shipped lists (they carry them: add_nse_industry.py)."""
    import openpyxl
    out = {}
    for f in sorted(PARSER_LISTS[fund].glob("20*/market_cap_*.xlsx")):
        ws = openpyxl.load_workbook(f, read_only=True).worksheets[0]
        rows = ws.iter_rows(min_row=HEADER_ROW, values_only=True)
        hdr = {_s(v): i for i, v in enumerate(next(rows, ())) if v is not None}
        if "ISIN" not in hdr or "NSE Industry" not in hdr:
            continue
        for r in rows:
            isin = _s(r[hdr["ISIN"]]).upper() if hdr["ISIN"] < len(r) else ""
            if isin and isin not in out and _s(r[hdr["NSE Industry"]]):
                out[isin] = {name: r[hdr[name]] for name, _ in NSE_COLUMNS if name in hdr}
    return out


def add_nse_columns(path: Path, nse_csv: Path, by_isin: dict[str, dict]) -> int:
    """Add (or fill) the four NSE sector columns of one AMFI list in place; rows that got a sector."""
    import openpyxl
    by_sym = {}
    if nse_csv.is_file():
        with open(nse_csv, encoding="utf-8") as fh:
            by_sym = {r["symbol"].upper(): r for r in csv.DictReader(fh) if r.get("industry")}
    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    hdr = {_s(c.value): c.column for c in ws[HEADER_ROW] if c.value is not None}
    if "ISIN" not in hdr or "NSE Symbol" not in hdr:
        return 0
    for name, _ in NSE_COLUMNS:
        if name not in hdr:
            hdr[name] = ws.max_column + 1
            ws.cell(HEADER_ROW, hdr[name], name)
    filled = 0
    for row in range(HEADER_ROW + 1, ws.max_row + 1):
        isin = _s(ws.cell(row, hdr["ISIN"]).value).upper()
        if not isin:
            continue
        rec = by_sym.get(_s(ws.cell(row, hdr["NSE Symbol"]).value).upper())
        if rec:
            values = {name: rec[key] for name, key in NSE_COLUMNS}
        else:
            values = by_isin.get(isin) or {}
        for name, _ in NSE_COLUMNS:
            ws.cell(row, hdr[name], values.get(name) or None)
        filled += bool(values)
    wb.save(path)
    return filled


def _sync(fund: str, st: dict) -> None:
    shipped = _shipped(fund)
    todo = []
    for p in blob_store.list_paths(STORED):
        m = NAME_RX.fullmatch(p["name"])
        if not m or p["name"] in shipped:
            continue  # not a list the parsers read (e.g. .xls), or one the parser ships: its own file is kept
        if st["lists"].get(p["name"]) != (p["size_bytes"], p["modified"]):
            todo.append((p, m.group(2)))
    if not todo:
        return
    # downloaded and given the NSE columns outside the parser's folder, so a half-done file is never read as a list
    incoming = Path(tempfile.mkdtemp(prefix="amfi-in-"))
    try:
        for p, year in todo:
            try:
                part = incoming / p["name"]
                if not blob_store.download(p["path"], part):
                    continue
                if "by_isin" not in st:
                    st["by_isin"] = _sectors_by_isin(fund)
                n = add_nse_columns(part, st["dir"] / "nse_industry.csv", st["by_isin"])
                dest = st["dir"] / year / p["name"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(part), dest)
                st["lists"][p["name"]] = (p["size_bytes"], p["modified"])
                print(f"AMFI list from storage for the {fund} parser: {p['name']} ({n} rows with an NSE sector)",
                      flush=True)
            except Exception as e:  # one bad file: skip it, keep the others
                print(f"AMFI list {p['name']} in storage not used: {type(e).__name__}: {e}", flush=True)
    finally:
        shutil.rmtree(incoming, ignore_errors=True)


def parser_dir(fund: str) -> Path | None:
    """The folder to give the fund's portfolio parser as MARKET_CAP_DIR; None to leave it on its own lists."""
    if fund not in PARSER_LISTS:
        return None
    try:
        with _lock:
            st = _state.get(fund)
            if st is None or not st["dir"].is_dir():
                st = _state[fund] = {"dir": _new_dir(fund), "lists": {}, "checked": None}
            if st["checked"] is None or time.monotonic() - st["checked"] > CHECK_S:
                _sync(fund, st)
                st["checked"] = time.monotonic()
            return st["dir"]
    except Exception as e:  # storage unreachable, bad file: parse with the parser's own lists, as before
        print(f"AMFI lists in storage not used ({type(e).__name__}: {e}); the parser reads its own lists", flush=True)
        return None
