"""
Load one month's merged JSON (parse_jobs.merged: holdings + fund managers + AUM) into Neo4j.

The graph is the one the parser projects' own loaders build, on the same instance:

  MF   Historical-Scheme-Portfolio ingestion-pipeline/neo4j_parser.py
       (:FUND)-[:LATEST_MONTHLY_SNAPSHOT]->(:MONTHLY_SNAPSHOT)-[:PREVIOUS_MONTHLY_SNAPSHOT]->(older)
       (:MONTHLY_SNAPSHOT)-[:HAS_ASSET_CLASS]->(:ASSET_CLASS)-[:HAS_INSTRUMENT {holdings}]->(:INSTRUMENT)
       (:FUND_MANAGER)-[:MANAGES {startDate, endDate}]->(:FUND)
  SIF  parsers/sif/ingestion-pipeline/neo4j_parser.py: the same shape with SIF_ names and sif properties

Differences from those scripts, all because the input is the app's merged JSON rather than files on disk:
  - managers come from each fund's fund_manager in the merged JSON (every factsheet so far), not the factsheet CSV;
    a fund with no managers there keeps the ones it has in the graph
  - an MF reload replaces the snapshot's holdings too (the SIF script already did), so a corrected file leaves no
    stale rows behind
  - SIF statements filed under the wrong month are found in the month's parse results (date_check), not
    scheme_snapshot.csv

A load runs in a background thread of the app; its state is kept in state/neo4j/<MF|SIF>/<YEAR>/<MON>.json.
"""
import os
import re
import threading
import traceback
from datetime import datetime, timedelta, timezone

from pipeline import blob_store, parse_jobs

STALE_AFTER = timedelta(minutes=30)  # a "running" state older than this was cut off (app restarted)

# ---------- MF: same rules as the MF loader ----------

MF_ASSET_CLASS = {
    "equity": "Equity", "international": "Equity", "derivatives": "Equity", "debt": "Debt",
    "reit": "REITs & InvITs", "reits & invits": "REITs & InvITs", "commodity": "Commodities",
    "commodities": "Commodities", "cash & cash equivalents": "Cash and Cash Equivalents",
    "cash and cash equivalents": "Cash and Cash Equivalents", "net receivables / (payables)": "Net Receivable/Payable",
    "mf": "MF and ETF", "fund units": "MF and ETF", "mutual funds": "MF and ETF", "mf and etf": "MF and ETF",
    "aif": "AIF",
}
LOADED_CLASSES = {"Equity", "Debt", "REITs & InvITs", "Cash and Cash Equivalents", "MF and ETF", "AIF", "Commodities"}
LTD_RX = re.compile(r"\b(?:lim(?:ited|ted|tied|ite)|ltd)\b\.*", re.I)
LTD_TRUNCATED_RX = re.compile(r"^(\S+\s+\S+\s+.*?)\blt\.?$", re.I)


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _standardize_ltd(name):
    if not isinstance(name, str) or not name:
        return name
    ltd = "LTD" if name.upper() == name else "Ltd"
    return LTD_RX.sub(ltd, LTD_TRUNCATED_RX.sub(lambda m: m.group(1) + ltd, name))


def _number(v):
    if v is None or v == "":
        return 0
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        try:
            n = float(v.replace(",", "").replace("₹", "").strip())
            return int(n) if n.is_integer() else n
        except ValueError:
            return 0
    return 0


def mf_instruments(records: list) -> list[dict]:
    out = {}
    for item in records:
        raw = _first(item, "asset_class", "assetClass", "asset_class_name", "assetClassName")
        cls = MF_ASSET_CLASS.get(str(raw).strip().lower()) if raw else None
        if cls not in LOADED_CLASSES:
            continue
        row = {
            "assetClass": cls,
            "subType": _first(item, "subType", "sub_type"),
            "isin": _first(item, "isin", "ISIN"),
            "instrument": _standardize_ltd(_first(item, "instrument", "name")),
            "sector": _first(item, "sector"),
            "industry": _first(item, "industry"),
            "symbol": _first(item, "symbol"),
            "marketCap": _first(item, "marketCap", "market_cap"),
            "holdings": _number(_first(item, "holdings")),
        }
        key = row["isin"] or row["symbol"] or row["instrument"]
        if not key:
            continue
        if key in out:
            out[key]["holdings"] += row["holdings"]
        else:
            out[key] = row
    # listed shares without an ISIN can't be matched across funds
    return [r for r in out.values() if not (r["assetClass"] == "Equity" and not r["isin"])]


MF_QUERY = """
MERGE (fund:FUND {amfiCode: $code})
SET fund.fundName = $fundName, fund.category = $category

MERGE (snapshot:MONTHLY_SNAPSHOT {amfiCode: $code, year: $year, month: $month})
SET snapshot.reportedDate = date($reportedDate), snapshot.AUM = $AUM

WITH fund, snapshot
OPTIONAL MATCH (fund)-[latestRel:LATEST_MONTHLY_SNAPSHOT]->(currentLatest)
FOREACH (_ IN CASE WHEN currentLatest IS NOT NULL AND currentLatest <> snapshot
                        AND snapshot.reportedDate > currentLatest.reportedDate THEN [1] ELSE [] END |
    MERGE (snapshot)-[:PREVIOUS_MONTHLY_SNAPSHOT]->(currentLatest)
    DELETE latestRel
    MERGE (fund)-[:LATEST_MONTHLY_SNAPSHOT]->(snapshot))
FOREACH (_ IN CASE WHEN currentLatest IS NULL THEN [1] ELSE [] END |
    MERGE (fund)-[:LATEST_MONTHLY_SNAPSHOT]->(snapshot))

WITH snapshot
// a reload replaces the snapshot's holdings (ASSET_CLASS nodes belong to one snapshot; INSTRUMENT nodes are shared)
OPTIONAL MATCH (snapshot)-[:HAS_ASSET_CLASS]->(stale:ASSET_CLASS)
DETACH DELETE stale

WITH DISTINCT snapshot, $instruments AS instruments
UNWIND instruments AS item
MERGE (snapshot)-[:HAS_ASSET_CLASS]->(assetClass:ASSET_CLASS {name: item.assetClass})
SET assetClass.snapshotYear = snapshot.year, assetClass.snapshotMonth = snapshot.month
MERGE (instrument:INSTRUMENT {ISIN: coalesce(item.isin, item.instrument)})
REMOVE instrument.equityType, instrument.debtType, instrument.commodityType
SET instrument.name = item.instrument, instrument.assetClass = item.assetClass, instrument.subType = item.subType,
    instrument.sector = item.sector, instrument.industry = item.industry, instrument.symbol = item.symbol,
    instrument.marketCap = item.marketCap
MERGE (assetClass)-[h:HAS_INSTRUMENT]->(instrument)
SET h.holdings = item.holdings
"""

MF_MANAGERS = """
UNWIND $funds AS row
MERGE (fund:FUND {amfiCode: row.code})
ON CREATE SET fund.fundName = row.fundName, fund.category = row.category
WITH fund, row
OPTIONAL MATCH (:FUND_MANAGER)-[old:MANAGES]->(fund)
DELETE old
WITH DISTINCT fund, row
UNWIND row.tenures AS tenure
MERGE (manager:FUND_MANAGER {name: tenure.name})
CREATE (manager)-[:MANAGES {startDate: tenure.startDate, endDate: tenure.endDate}]->(fund)
"""

MF_CONSTRAINTS = [
    "CREATE CONSTRAINT fund_amfi_code_unique IF NOT EXISTS FOR (f:FUND) REQUIRE f.amfiCode IS UNIQUE",
    "CREATE CONSTRAINT snapshot_fund_year_month_unique IF NOT EXISTS FOR (s:MONTHLY_SNAPSHOT) REQUIRE (s.amfiCode, s.year, s.month) IS UNIQUE",
    "CREATE CONSTRAINT instrument_isin_unique IF NOT EXISTS FOR (i:INSTRUMENT) REQUIRE i.ISIN IS UNIQUE",
    "CREATE CONSTRAINT fund_manager_name_unique IF NOT EXISTS FOR (m:FUND_MANAGER) REQUIRE m.name IS UNIQUE",
]

# ---------- SIF: same rules as parsers/sif/ingestion-pipeline/neo4j_parser.py ----------

SIF_DERIVATIVES = {"derivative-hedging", "derivative-directional-position", "derivatives"}


def sif_instruments(records: list) -> list[dict]:
    out = {}
    for item in records:
        cls = str(item.get("asset_class") or "").strip()
        if cls not in LOADED_CLASSES:
            continue
        key = item.get("isin") or item.get("instrument")
        if not key:
            continue
        holdings = item.get("holdings") or 0
        if key in out:
            out[key]["holdings"] += holdings
            continue
        sub = item.get("subType")
        out[key] = {
            "key": key, "name": item.get("instrument"), "assetClass": cls, "subType": sub,
            # a derivative's subType belongs to the fund-month (hedging here, directional there), not the contract
            "instrumentSubType": None if sub in SIF_DERIVATIVES else sub,
            "sector": item.get("sector"), "industry": item.get("industry"), "symbol": item.get("symbol"),
            "marketCap": item.get("market_cap"), "holdings": holdings,
            "includedInNetAssets": item.get("included_in_net_assets"),
        }
    return list(out.values())


SIF_QUERY = """
MERGE (fund:SIF_FUND {sifCode: $code})
SET fund.sifFundName = $fundName, fund.sifCategory = $category

MERGE (snapshot:SIF_MONTHLY_SNAPSHOT {sifCode: $code, sifYear: $year, sifMonth: $month})
SET snapshot.sifReportedDate = date($reportedDate), snapshot.sifAUM = $AUM

WITH fund, snapshot
OPTIONAL MATCH (fund)-[latestRel:SIF_LATEST_MONTHLY_SNAPSHOT]->(currentLatest)
FOREACH (_ IN CASE WHEN currentLatest IS NOT NULL AND currentLatest <> snapshot
                        AND snapshot.sifReportedDate > currentLatest.sifReportedDate THEN [1] ELSE [] END |
    MERGE (snapshot)-[:SIF_PREVIOUS_MONTHLY_SNAPSHOT]->(currentLatest)
    DELETE latestRel
    MERGE (fund)-[:SIF_LATEST_MONTHLY_SNAPSHOT]->(snapshot))
FOREACH (_ IN CASE WHEN currentLatest IS NULL THEN [1] ELSE [] END |
    MERGE (fund)-[:SIF_LATEST_MONTHLY_SNAPSHOT]->(snapshot))

WITH snapshot
OPTIONAL MATCH (snapshot)-[:SIF_HAS_ASSET_CLASS]->(stale:SIF_ASSET_CLASS)
DETACH DELETE stale

WITH DISTINCT snapshot, $instruments AS instruments
UNWIND instruments AS item
MERGE (snapshot)-[:SIF_HAS_ASSET_CLASS]->(assetClass:SIF_ASSET_CLASS {sifName: item.assetClass})
SET assetClass.sifSnapshotYear = snapshot.sifYear, assetClass.sifSnapshotMonth = snapshot.sifMonth
MERGE (instrument:SIF_INSTRUMENT {sifISIN: item.key})
SET instrument.sifName = item.name, instrument.sifAssetClass = item.assetClass,
    instrument.sifSubType = item.instrumentSubType, instrument.sifSector = item.sector,
    instrument.sifIndustry = item.industry, instrument.sifSymbol = item.symbol, instrument.sifMarketCap = item.marketCap
MERGE (assetClass)-[h:SIF_HAS_INSTRUMENT]->(instrument)
SET h.sifHoldings = item.holdings, h.sifSubType = item.subType, h.sifIncludedInNetAssets = item.includedInNetAssets
"""

SIF_MANAGERS = """
UNWIND $funds AS row
MERGE (fund:SIF_FUND {sifCode: row.code})
ON CREATE SET fund.sifFundName = row.fundName, fund.sifCategory = row.category
WITH fund, row
OPTIONAL MATCH (:SIF_FUND_MANAGER)-[old:SIF_MANAGES]->(fund)
DELETE old
WITH DISTINCT fund, row
UNWIND row.tenures AS tenure
MERGE (manager:SIF_FUND_MANAGER {sifName: tenure.name})
CREATE (manager)-[:SIF_MANAGES {sifStartDate: tenure.startDate, sifEndDate: tenure.endDate}]->(fund)
"""

SIF_CONSTRAINTS = [
    "CREATE CONSTRAINT sif_fund_code_unique IF NOT EXISTS FOR (f:SIF_FUND) REQUIRE f.sifCode IS UNIQUE",
    "CREATE CONSTRAINT sif_snapshot_fund_year_month_unique IF NOT EXISTS FOR (s:SIF_MONTHLY_SNAPSHOT) REQUIRE (s.sifCode, s.sifYear, s.sifMonth) IS UNIQUE",
    "CREATE CONSTRAINT sif_instrument_isin_unique IF NOT EXISTS FOR (i:SIF_INSTRUMENT) REQUIRE i.sifISIN IS UNIQUE",
    "CREATE CONSTRAINT sif_fund_manager_name_unique IF NOT EXISTS FOR (m:SIF_FUND_MANAGER) REQUIRE m.sifName IS UNIQUE",
]

# ---------- shared ----------


def _tenures(managers) -> list[dict]:
    """fund_manager in either merge's shape -> [{name, startDate, endDate}]:
    MF  [{"name", "startDate", "endDate"}]    SIF  [{"name", "tenure": [[start, end], ...]}]"""
    out = []
    for m in managers or []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        if "tenure" in m:
            out += [{"name": m["name"], "startDate": t[0], "endDate": t[1]}
                    for t in m.get("tenure") or [] if isinstance(t, (list, tuple)) and len(t) == 2]
        else:
            out.append({"name": m["name"], "startDate": m.get("startDate"), "endDate": m.get("endDate")})
    return out


def _date_mismatches(sources: list[str]) -> set[str]:
    """SIF names whose statement is for another month (sif_parser's date_check), from the month's parse results."""
    names = set()
    for s in sources:
        r = blob_store.get_json(blob_store.parsed_path(s)) or {}
        names |= {row.get("scheme_name") for row in r.get("snapshot") or []
                  if row.get("date_check") not in (None, "", "OK")}
    return names


def plan(fund: str, year, month: str) -> dict:
    """What a load of this month would write: {"snapshots", "managers", "skipped", "fingerprint"} (no Neo4j)."""
    m = parse_jobs.merged(year, month, fund=fund)
    if m.get("status") != "done":
        raise ValueError(f"The {fund} merged data for {month.upper()[:3]} {year} is not ready "
                         f"({m.get('status')}{': ' + m['error'] if m.get('error') else ''}).")
    sif = fund == "SIF"
    wrong_month = _date_mismatches(m.get("sources", {}).get("portfolio_files") or []) if sif else set()
    snapshots, managers, skipped = [], {}, []
    for y, cats in (m.get("merged") or {}).items():
        for category, funds in cats.items():
            for f in funds:
                code, name = f.get("scheme_amfi_code"), f.get("fund_name")
                if not code:
                    skipped.append(f"{name}: no scheme code")
                    continue
                code = str(code)
                tenures = _tenures(f.get("fund_manager"))
                if tenures and code not in managers:
                    managers[code] = {"code": code, "fundName": name, "category": category, "tenures": tenures}
                for mk, mv in f.items():
                    if mk in ("fund_name", "scheme_amfi_code", "fund_manager"):
                        continue
                    aum, records = (mv.get("AUM"), mv.get("portfolio")) if isinstance(mv, dict) else (None, mv)
                    if not isinstance(records, list):
                        continue
                    try:
                        d = datetime(int(y), datetime.strptime(mk, "%B").month, 1)
                    except ValueError:
                        skipped.append(f"{name}: unknown month {mk!r}")
                        continue
                    if sif and name in wrong_month:
                        skipped.append(f"{name}: statement is for a different month")
                        continue
                    instruments = sif_instruments(records) if sif else mf_instruments(records)
                    if not sif and not instruments:  # as the MF loader: no holdings, no snapshot
                        continue
                    snapshots.append({"code": code, "fundName": name, "category": category, "year": d.year,
                                      "month": d.strftime("%B"), "reportedDate": d.strftime("%Y-%m-%d"),
                                      "AUM": aum, "instruments": instruments})
    return {"snapshots": snapshots, "managers": list(managers.values()), "skipped": skipped,
            "fingerprint": m.get("fingerprint")}


def _state_path(fund: str, year, month: str) -> str:
    return f"{blob_store.STATE}/neo4j/{fund}/{int(year)}/{month.upper()[:3]}.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def configured() -> bool:
    return all(os.getenv(k) for k in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"))


def status(fund: str, year, month: str) -> dict:
    """The month's last load, and whether its merged data has changed since ("changed")."""
    fund = "SIF" if str(fund).upper() == "SIF" else "MF"
    st = blob_store.get_json(_state_path(fund, year, month)) or {"status": "never"}
    if st.get("status") == "running" and datetime.now(timezone.utc) - datetime.fromisoformat(st["started_at"]) > STALE_AFTER:
        st = {**st, "status": "failed", "error": "The load was cut off (the app restarted). Load again."}
    if st.get("status") == "done":
        st["changed"] = st.get("fingerprint") != parse_jobs.merged_fingerprint(year, month, fund)
    st["configured"] = configured()
    st["database"] = os.getenv("NEO4J_DATABASE", "neo4j")
    return st


_lock = threading.Lock()
_running: set[str] = set()


def start(fund: str, year, month: str) -> dict:
    """Start loading the month in a background thread; returns its first state."""
    fund = "SIF" if str(fund).upper() == "SIF" else "MF"
    if not configured():
        raise ValueError("Neo4j is not set up: NEO4J_URI, NEO4J_USERNAME and NEO4J_PASSWORD are missing.")
    path = _state_path(fund, year, month)
    with _lock:
        if path in _running:
            raise ValueError("This month is already loading.")
        _running.add(path)
    st = {"status": "running", "started_at": _now(), "fund": fund, "year": int(year), "month": month.upper()[:3],
          "progress": {"done": 0, "total": None}}
    blob_store.put_json(path, st)
    threading.Thread(target=_load, args=(fund, year, month, path, st), daemon=True).start()
    return st


def _load(fund, year, month, path, st):
    from neo4j import GraphDatabase, RoutingControl
    db = os.getenv("NEO4J_DATABASE", "neo4j")
    try:
        p = plan(fund, year, month)
        sif = fund == "SIF"
        st["progress"] = {"done": 0, "total": len(p["snapshots"])}
        blob_store.put_json(path, st)
        with GraphDatabase.driver(os.getenv("NEO4J_URI"),
                                  auth=(os.getenv("NEO4J_USERNAME"), os.getenv("NEO4J_PASSWORD"))) as driver:
            driver.verify_connectivity()
            for c in SIF_CONSTRAINTS if sif else MF_CONSTRAINTS:
                driver.execute_query(c, database_=db)
            for i, s in enumerate(p["snapshots"], 1):
                driver.execute_query(SIF_QUERY if sif else MF_QUERY, **s, database_=db, routing_=RoutingControl.WRITE)
                if i % 10 == 0:
                    st["progress"]["done"] = i
                    blob_store.put_json(path, st)
            if p["managers"]:
                driver.execute_query(SIF_MANAGERS if sif else MF_MANAGERS, funds=p["managers"],
                                     database_=db, routing_=RoutingControl.WRITE)
        snaps = p["snapshots"]
        st.update(status="done", finished_at=_now(), fingerprint=p["fingerprint"], skipped=p["skipped"][:50],
                  progress={"done": len(snaps), "total": len(snaps)},
                  counts={"funds": len({s["code"] for s in snaps} | {m["code"] for m in p["managers"]}),
                          "snapshots": len(snaps),
                          "holdings": sum(len(s["instruments"]) for s in snaps),
                          "with_aum": sum(s["AUM"] is not None for s in snaps),
                          "managed_funds": len(p["managers"]),
                          "tenures": sum(len(m["tenures"]) for m in p["managers"])})
    except Exception as e:
        st.update(status="failed", finished_at=_now(), error=f"{type(e).__name__}: {e}",
                  log_tail=traceback.format_exc()[-2000:])
    finally:
        blob_store.put_json(path, st)
        with _lock:
            _running.discard(path)
