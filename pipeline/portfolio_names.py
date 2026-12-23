"""The name a Monthly Portfolio Disclosure is saved under in Drive and storage: "<Scheme name> - <MON> <YEAR>.<ext>".

    Altiva Hybrid Long-Short Fund - NOV 2026.xlsx
    Mirae Asset Healthcare Fund - AUG 2024.xlsx
    MSIF - All schemes - NOV 2026.xlsx          (one workbook with several schemes)

The scheme names are the parsers' scheme masters' (parsers/sif/.../sif_scheme_master.xlsx for SIF,
parsers/historical/excel/.../scheme_master.xlsx for MF), so the coverage page can place a file before it is parsed.

The scheme is found from the AMC's own file name: the scheme name's own words ("Natural Resources and New Energy"),
else the category's keywords (drive_targets.category_of: "bluechip" -> Large Cap) when the AMC/SIF has one scheme in
it, else, for a SIF with one scheme, that scheme. When none of these settle it, the upload asks for the scheme.
The month and year written in the AMC's file name ("..._30November2025_...") must be the upload's.
"""
import re
from functools import lru_cache
from pathlib import Path

from pipeline import drive_targets as dt

ROOT = Path(__file__).resolve().parent.parent
MASTERS = {"mf": ROOT / "parsers" / "historical" / "excel" / "scheme_master_mapping" / "scheme_master.xlsx",
           "sif": ROOT / "parsers" / "sif" / "scheme_master_mapping" / "sif_scheme_master.xlsx"}
ALL_SCHEMES = "All schemes"
# MF scheme master category -> the app's category (as parsers/historical/excel/factsheets/factsheet_parser.CATEGORIES)
MF_CATEGORIES = {
    "LARGE CAP": "Large Cap", "MID CAP": "Mid Cap", "SMALL CAP": "Small Cap",
    "FLEXI CAP": "Flexi Cap", "FOCUSED": "Focused", "VALUE": "Value", "CONTRA": "Contra",
    "THEMATIC BUSINESS CYCLE": "Business Cycle", "BALANCED ADVANTAGE": "Balanced Advantage",
    "MULTI ASSET ALLOCATION": "Multi Asset", "CONSERVATIVE HYBRID": "Conservative Hybrid",
    "BALANCED HYBRID": "Balanced Hybrid",
    "SECTORAL BANKING FINANCIAL SERVICES": "Banking and Financial Services",
    "SECTORAL PHARMA HEALTHCARE": "Healthcare", "SECTORAL TECHNOLOGY": "Technology",
    "THEMATIC ENERGY": "Energy", "AGGRESSIVE HYBRID": "Aggressive Hybrid", "MULTI CAP": "Multi Cap",
}
SYNONYMS = [(r"\bmidcap\b", "mid cap"), (r"\bsmallcap\b", "small cap"), (r"\blargecap\b", "large cap"),
            (r"\bmulticap\b", "multi cap"), (r"\bflexicap\b", "flexi cap"), (r"\blongshort\b", "long short"),
            (r"\bextop\b", "ex top"), (r"\btop100\b", "top 100"), (r"\bcycles\b", "cycle"),
            # short names used in file names: "ABSL_Bal_Adv_Nov2026", "Kotak_Cons_Hybrid", "SBI_Large_Nov2026"
            (r"\bbal adv\b", "balanced advantage"), (r"\bbus cycle\b", "business cycle"),
            (r"\bcons hybrid\b", "conservative hybrid"), (r"\bbal hybrid\b", "balanced hybrid"),
            (r"\bagressive\b", "aggressive"), (r"\b(large|mid|small)\b(?! cap\b)", r"\1 cap")]
# words that don't tell one scheme of an AMC from another
FILLER = {"fund", "funds", "the", "scheme", "plan", "an", "of", "and", "sif", "mf", "mutual", "open", "ended",
          "regular", "direct", "growth", "option", "portfolio", "monthly", "statement", "notes", "disclosure"}

MONTH_RX = re.compile(r"(?<![a-z])(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                      r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?![a-z])")
YEAR_RX = re.compile(r"(?<!\d)(20\d\d)(?!\d)")
YM_RX = re.compile(r"(?<!\d)(20\d\d)[-_.](0[1-9]|1[0-2])(?!\d)")                      # 2024-04
DMY_RX = re.compile(r"(?<!\d)(0?[1-9]|[12]\d|3[01])[-_.](0?[1-9]|1[0-2])[-_.](20\d\d)(?!\d)")  # 30-11-2026
STANDARD_RX = re.compile(r"^(?P<scheme>.+) - (?P<mon>[A-Z]{3}) (?P<year>\d{4})$")


def _words(text: str) -> list[str]:
    n = dt._norm(text)
    for rx, rep in SYNONYMS:
        n = re.sub(rx, rep, n)
    return n.split()


def base_name(scheme_name: str) -> str:
    """'HDFC Mid Cap Fund - Regular Plan - Growth' -> 'HDFC Mid Cap Fund'; 'Franklin India Mid Cap Fund-Growth' ->
    'Franklin India Mid Cap Fund'."""
    name = re.split(r"\s+-\s+", str(scheme_name).strip())[0]
    name = re.sub(r"\s*-?\s*\b(?:regular|direct)\b.*$", "", name, flags=re.I)  # "... Fund Regular Growth"
    name = re.sub(r"(\bfund)\s*-?\s*(?:growth|idcw)\b.*$", r"\1", name, flags=re.I)  # "... Fund-Growth"
    return re.sub(r"\s+", " ", name).strip()


def _category(kind: str, master_category: str) -> str | None:
    if kind == "mf":
        return MF_CATEGORIES.get(str(master_category).strip().upper())
    names = {c.upper(): c for c, _ in dt.SIF_CATEGORIES}
    return names.get(str(master_category).strip().upper())


@lru_cache(maxsize=2)
def _master(kind: str) -> dict[str, list[dict]]:
    """{app AMC/SIF: [{"name", "category" (the app's, or None if not tracked), "words"}]} from the scheme master."""
    import pandas as pd

    df = pd.read_excel(MASTERS[kind], sheet_name="scheme_master")
    pool = dt.MANAGERS[kind]
    out: dict[str, list[dict]] = {}
    for house, rows in df.groupby("fund_house"):
        if kind == "sif":
            amc = next((a for a in pool if dt._norm(a) == dt._norm(house)), None)
        else:
            hits = [a for a in pool if dt.amc_matches(a, house)]
            amc = hits[0] if len(hits) == 1 else None
        if not amc:
            continue
        house_words = set(_words(house)) | {w for k in pool[amc] for w in _words(k)}
        seen = {}
        for _, r in rows.iterrows():
            name = base_name(r["scheme_name"])
            if dt._norm(name) in seen:
                continue
            words = [w for w in _words(name) if w not in FILLER and w not in house_words]
            seen[dt._norm(name)] = {"name": name, "category": _category(kind, r["category"]), "words": words}
        out.setdefault(amc, []).extend(seen.values())
    return out


def schemes(doc_type: str, amc: str) -> list[dict]:
    return _master(dt.DOC_TYPES[doc_type]["managers"]).get(amc, [])


def find_scheme(doc_type: str, amc: str, filename: str) -> dict | None:
    """The scheme an AMC's file name points to, or None if it doesn't settle on one."""
    pool = schemes(doc_type, amc)
    stem = Path(filename).stem if Path(filename).suffix else filename
    have = set(_words(stem))
    # 1. every distinguishing word of the scheme's name is in the file name; the scheme that needs the most words
    #    wins ("Large & Mid Cap" over "Large Cap" and "Mid Cap")
    hits = [s for s in pool if s["words"] and set(s["words"]) <= have]
    if hits:
        most = max(len(set(s["words"])) for s in hits)
        best = [s for s in hits if len(set(s["words"])) == most]
        if len(best) == 1:
            return best[0]
    # 2. the category's keywords, when the AMC/SIF has one scheme in that category
    cat = dt.category_of(filename, doc_type) or dt.category_of(" ".join(_words(stem)), doc_type)  # "Bal_Adv"
    in_cat = [s for s in pool if cat and s["category"] == cat]
    if len(in_cat) == 1:
        return in_cat[0]
    # 3. a SIF with a single strategy ("msif portfolio nov 2026.xlsx", "prism october.xlsx")
    if dt.DOC_TYPES[doc_type]["managers"] == "sif" and len(pool) == 1 and not cat:
        return pool[0]
    return None


def dates_in_name(filename: str) -> tuple[set[int], set[int]]:
    """({month numbers}, {years}) written in a file name: 'November 2025', 'nov2026', '31aug2024', '2024-04', '30-11-2026'."""
    n = Path(filename).stem.lower() if Path(filename).suffix else filename.lower()
    months, years = set(), set()
    for m in MONTH_RX.finditer(n):
        months.add(dt.MONTHS.index(m.group(1)[:3].upper()) + 1)
    for y, m in YM_RX.findall(n):
        months.add(int(m))
    for _, m, y in DMY_RX.findall(n):
        months.add(int(m))
    years |= {int(y) for y in YEAR_RX.findall(n)}
    return months, years


def date_mismatch(filename: str, year: int, mon: str) -> str | None:
    """Why the month or year written in the file name isn't the upload's, or None."""
    months, years = dates_in_name(filename)
    want_m = dt.MONTHS.index(mon) + 1
    bad = []
    if months and want_m not in months:
        bad.append("month " + "/".join(dt.MONTHS[m - 1] for m in sorted(months)))
    if years and year not in years:
        bad.append("year " + "/".join(str(y) for y in sorted(years)))
    if not bad:
        return None
    return (f"'{filename}' names {' and '.join(bad)}, but it is being uploaded as {mon} {year}. "
            f"It may be another month's portfolio.")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', " ", str(text))).strip()


def standard_name(doc_type: str, amc: str, year: int, mon: str, filename: str,
                  scheme: str | None = None, confirm_date: bool = False) -> dict:
    """{"ok": True, "name", "scheme", "warning"?} or {"ok": False, "ask": True, "error", "choices"?}."""
    ext = Path(filename).suffix.lower() or ".xlsx"
    warnings = []
    problem = date_mismatch(filename, year, mon)
    if problem and not confirm_date:
        return {"ok": False, "ask": True,
                "error": f"{problem} Ask the user whether this file really is the {mon} {year} portfolio. Upload it "
                         f"(with confirm_date=true) only if they say so; otherwise ask for the right file."}
    if problem:
        warnings.append(problem + " The user confirmed it.")
    pool = schemes(doc_type, amc)
    if scheme and scheme.strip():
        s = scheme.strip()
        if dt._norm(s) in (dt._norm(ALL_SCHEMES), "all", "all funds"):
            name, chosen = f"{amc} - {ALL_SCHEMES}", ALL_SCHEMES
        else:
            hit = next((p for p in pool if dt._norm(p["name"]) == dt._norm(s)), None) or find_scheme(doc_type, amc, s)
            if hit:
                name = chosen = hit["name"]
            else:
                name = chosen = _clean(s)
                warnings.append(f"'{chosen}' is not in the scheme master for {amc}: check the spelling, or add the "
                                "scheme to the scheme master so the parser knows it.")
    else:
        hit = find_scheme(doc_type, amc, filename)
        if not hit:
            listed = [p["name"] for p in pool if p["category"]] or [p["name"] for p in pool]
            return {"ok": False, "ask": True, "choices": listed + [ALL_SCHEMES],
                    "error": f"Can't tell which {amc} scheme '{filename}' is from its name. Ask the user which scheme "
                             f"it is (one of: {', '.join(listed)}; or '{ALL_SCHEMES}' for a workbook with several "
                             f"schemes), then call again with scheme=<their answer>. You may read the file first to "
                             f"suggest one."}
        name = chosen = hit["name"]
    out = {"ok": True, "name": f"{_clean(name)} - {mon} {int(year)}{ext}", "scheme": chosen}
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


def category_of_name(doc_type: str, amc: str, filename: str) -> str | None:
    """The tracked category of a file saved under a standard name ("<Scheme> - NOV 2026.xlsx"), from the scheme master."""
    m = STANDARD_RX.match(Path(filename).stem.strip())
    if not m:
        return None
    try:
        pool = schemes(doc_type, amc)
    except Exception:
        return None
    hit = next((p for p in pool if dt._norm(p["name"]) == dt._norm(m["scheme"])), None)
    return hit["category"] if hit else None
