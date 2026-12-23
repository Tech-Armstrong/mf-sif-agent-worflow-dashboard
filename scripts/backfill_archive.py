"""Copy files that are in Google Drive but not in the archive (Azure) into it, then parse them. Local only: run it
from your machine, it is not part of the app.

    python -m scripts.backfill_archive --from 2020-01 --to 2023-12             # dry run: lists what is missing
    python -m scripts.backfill_archive --from 2020-01 --to 2023-12 --apply     # copy; the Azure jobs parse
    python -m scripts.backfill_archive --from 2023-01 --to 2023-03 --apply --limit 5   # a small trial first

Drive is only read: nothing there is renamed, moved, created or deleted. A file whose archive path already exists
is skipped, so the script can be run again after a stop; files it copied whose parse never finished are parsed again.

What is copied (--types, default portfolio,factsheet):
  portfolio  MF Monthly Portfolio Disclosures: <root>/<YEAR>/<MON>/<AMC folder>/<file>, stored under the file's
             Drive name in the AMC's folder, as an upload through the app is (AMC folders matched as in Coverage).
  factsheet  MF factsheets: <root>/<YEAR>/<MON>/<file>.pdf, stored as '<AMC>.pdf', the name the parser looks for.
  sif-portfolio / sif-factsheet: the same for SIF.
Folders that match no AMC/SIF, sub-folders and Drive shortcuts are listed and skipped.

Parsing (--parse-in):
  azure (default)  each copied file goes on the Azure parse queue, as an upload through the app on Azure does, and
                   the parse-portfolio / parse-factsheet jobs parse it with the parsers deployed there. The script
                   does not wait: follow it on the Parsed tab.
  local            parse here with this checkout's parsers, one file at a time, and wait until all are done
                   (factsheets need FACTSHEET_PYTHON, a Python with docling).
Portfolios are copied and queued before factsheets. A factsheet parses the funds whose portfolios are parsed; one
that ran too early is queued again by those portfolios (parse_jobs._refresh_factsheets), as is an AMC's factsheet
that was already stored. Factsheets use the LLM, so they cost money: --types portfolio leaves them out.
"""
import argparse
import calendar
import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from pipeline import blob_store, drive_targets as dt, parse_jobs  # noqa: E402

TYPES = {"portfolio": "Monthly Portfolio Disclosure", "factsheet": "Factsheet",
         "sif-portfolio": "SIF Monthly Portfolio Disclosure", "sif-factsheet": "SIF Factsheet"}
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
UNFINISHED = ("queued", "running")
# Drive month folder names seen: 'JAN', 'Jan', 'January', 'Aug ' (normalised by dt._norm)
MONTH_SPELLINGS = {m: {m.lower(), calendar.month_name[i + 1].lower()} | ({"sept"} if m == "SEP" else set())
                   for i, m in enumerate(dt.MONTHS)}


def months(start: str, end: str) -> list[tuple[int, str]]:
    def idx(s):
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", s)
        if not m or not 1 <= int(m[2]) <= 12:
            raise SystemExit(f"Use YYYY-MM, not {s!r}")
        return int(m[1]) * 12 + int(m[2]) - 1
    return [(i // 12, dt.MONTHS[i % 12]) for i in range(idx(start), idx(end) + 1)]


def safe_name(name: str) -> str:
    """The Drive name as an archive file name: no path separators."""
    return re.sub(r"[\\/]+", "-", name).strip()


def month_folder(doc_type: str, year: int, mon: str, skipped: list) -> dict | None:
    """The Drive month folder, also when it is spelled out: older years have 'January', 'June', 'Aug '."""
    y = dt._child_folder(dt.DOC_TYPES[doc_type]["root_id"], str(year))
    if not y:
        return None
    hits = [k for k in dt._children(y["id"]) if k["mimeType"] == dt.FOLDER_MIME and dt._norm(k["name"])[:3] == mon.lower()
            and dt._norm(k["name"]) in MONTH_SPELLINGS[mon]]
    if len(hits) > 1:
        skipped.append(f"{dt.DOC_TYPES[doc_type]['root']}/{year}: {len(hits)} {mon} folders "
                       f"({', '.join(k['name'] for k in hits)}): which one?")
    return hits[0] if len(hits) == 1 else None


def drive_files(doc_type: str, year: int, mon: str, amc_filter: str | None, skipped: list) -> list[dict]:
    """[{drive id, mime, drive name, amc, name (archive), path (archive)}] of one Drive month folder."""
    cfg = dt.DOC_TYPES[doc_type]
    folder = month_folder(doc_type, year, mon, skipped)
    if not folder:
        return []
    pool = dt.managers_for(doc_type)
    where = f"{cfg['root']}/{year}/{mon}"
    out = []

    def add(f, amc, name):
        if f["mimeType"] == SHORTCUT_MIME or (f["mimeType"].startswith("application/vnd.google-apps.")
                                              and f["mimeType"] != SHEET_MIME):
            skipped.append(f"{where}: {f['name']} (Drive {f['mimeType'].rsplit('.', 1)[-1]}, not a file)")
            return
        if f["mimeType"] == SHEET_MIME and not name.lower().endswith(".xlsx"):
            name += ".xlsx"  # a Google Sheet: exported as Excel
        layout_amc = amc if cfg["layout"] == "amc_folder" else None
        out.append({"id": f["id"], "mime": f["mimeType"], "drive_name": f["name"], "amc": amc, "name": name,
                    "path": blob_store.file_path(cfg["root"], year, mon, layout_amc, name)})

    kids = dt._children(folder["id"])
    if cfg["layout"] == "amc_folder":
        subs = [k for k in kids if k["mimeType"] == dt.FOLDER_MIME]
        with ThreadPoolExecutor(8) as ex:  # one Drive call per AMC folder: list them together (cached for later)
            list(ex.map(lambda k: dt._children(k["id"]), subs))
        for sub in subs:
            hits = [a for a in pool if dt.amc_matches(a, sub["name"])]
            if len(hits) != 1:
                skipped.append(f"{where}/{sub['name'].strip()}/ (folder matches {' / '.join(hits) or 'no tracked AMC/SIF'})")
                continue
            amc = hits[0]
            if amc_filter and amc_filter.lower() not in amc.lower():
                continue
            for f in dt._children(sub["id"]):
                if f["mimeType"] == dt.FOLDER_MIME:
                    skipped.append(f"{where}/{sub['name'].strip()}/{f['name']}/ (sub-folder)")
                else:
                    add(f, amc, safe_name(f["name"]))
        for f in (k for k in kids if k["mimeType"] != dt.FOLDER_MIME):
            skipped.append(f"{where}/{f['name']} (not in an AMC/SIF folder)")
    else:
        by_amc = defaultdict(list)
        for f in (k for k in kids if k["mimeType"] != dt.FOLDER_MIME):
            hits = [a for a in pool if dt.amc_matches(a, f["name"])]
            if len(hits) != 1 or not f["name"].lower().endswith(".pdf"):
                why = "not a PDF" if len(hits) == 1 else f"name matches {' / '.join(hits) or 'no tracked AMC/SIF'}"
                skipped.append(f"{where}/{f['name']} ({why})")
            elif not amc_filter or amc_filter.lower() in hits[0].lower():
                by_amc[hits[0]].append(f)
        for amc, fs in by_amc.items():
            if len(fs) > 1:
                skipped.append(f"{where}: {len(fs)} {amc} factsheets ({', '.join(f['name'] for f in fs)}): which one?")
                continue
            add(fs[0], amc, cfg["file_name"].format(name=amc, short=dt.SIF_SHORT.get(amc, amc)) + ".pdf")
    seen = Counter(f["path"].lower() for f in out)
    for p in {f["path"] for f in out if seen[f["path"].lower()] > 1}:
        skipped.append(f"{p}: several Drive files would be stored under this name")
    return [f for f in out if seen[f["path"].lower()] == 1]


_local = threading.local()


def _client(tmp: Path):
    """One Composio client per download thread, each saving into its own folder (two AMCs' files may share a name)."""
    if not hasattr(_local, "client"):
        from composio import Composio
        d = Path(tempfile.mkdtemp(prefix="dl-", dir=tmp))
        _local.client = Composio(dangerously_allow_auto_upload_download_files=True, file_download_dir=str(d))
    return _local.client


def copy(tmp: Path, user_id: str, f: dict) -> str | None:
    """Drive -> archive for one file; the error text if it failed."""
    try:
        local = download(_client(tmp), user_id, f)
        blob_store.put_file(f["path"], local)
        local.unlink(missing_ok=True)
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def download(client, user_id: str, f: dict) -> Path:
    args = {"file_id": f["id"]}
    if f["mime"] == SHEET_MIME:
        args["mime_type"] = XLSX_MIME
    res = client.tools.execute("GOOGLEDRIVE_DOWNLOAD_FILE", args, user_id=user_id, dangerously_skip_version_check=True)
    data = (res or {}).get("data") or {}
    local = data.get("downloaded_file_content")
    if not res.get("successful") or not isinstance(local, str) or not Path(local).is_file():
        raise RuntimeError(f"download failed: {res.get('error') or 'no file returned'}")
    return Path(local)


def wait(sources: list[str], every: int = 60) -> Counter:
    """Until no parse queued here is queued or running; prints progress when it changes."""
    t0, last = time.monotonic(), None
    by_index = defaultdict(list)
    for s in sources:
        by_index[parse_jobs._index_path(s)].append(s)
    while True:
        status = Counter()
        for path, srcs in by_index.items():
            idx = blob_store.get_json(path) or {}
            for s in srcs:
                status[(idx.get(s) or {}).get("status", "missing")] += 1
        line = ", ".join(f"{k} {v}" for k, v in sorted(status.items()))
        if line != last:
            print(f"  [{(time.monotonic() - t0) / 60:.0f} min] {line}", flush=True)
            last = line
        if not any(status[u] for u in UNFINISHED):
            return status
        time.sleep(every)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", required=True, help="first month, YYYY-MM")
    ap.add_argument("--to", dest="end", required=True, help="last month, YYYY-MM")
    ap.add_argument("--types", default="portfolio,factsheet", help=f"comma list of {', '.join(TYPES)}")
    ap.add_argument("--amc", help="only AMCs/SIFs whose name contains this")
    ap.add_argument("--apply", action="store_true", help="copy and parse (default: dry run, list only)")
    ap.add_argument("--parse-in", choices=["azure", "local"], default="azure", help="where the files are parsed")
    ap.add_argument("--no-parse", action="store_true", help="copy only")
    ap.add_argument("--workers", type=int, default=4, help="downloads at a time")
    ap.add_argument("--limit", type=int, help="copy at most this many files of each type (a trial run)")
    args = ap.parse_args()

    if blob_store.enabled_backend() != "azure":
        raise SystemExit("AZURE_STORAGE_CONNECTION_STRING is not set: this would copy into the local archive folder.")
    kinds = [k.strip() for k in args.types.split(",") if k.strip()]
    if bad := [k for k in kinds if k not in TYPES]:
        raise SystemExit(f"Unknown type {bad}; use {', '.join(TYPES)}")
    # read by parse_jobs.queue() at call time: "queue" sends to the Azure jobs, "inline" parses in this process
    parse_jobs.RUNNER = "queue" if args.parse_in == "azure" else "inline"
    kinds.sort(key=lambda k: "factsheet" in k)  # portfolios first: a factsheet parses the funds already parsed
    user_id = os.getenv("AGENT_USER_ID", "techops")
    dt.configure(user_id)
    span = months(args.start, args.end)

    plan, skipped, resume = {}, [], []
    for kind in kinds:
        doc_type = TYPES[kind]
        root = dt.DOC_TYPES[doc_type]["root"]
        todo, have = [], 0
        for year, mon in span:
            stored = {p["path"].lower() for p in blob_store.list_files(f"{root}/{year}/{mon}")}
            files = drive_files(doc_type, year, mon, args.amc, skipped)
            missing = [f for f in files if f["path"].lower() not in stored]
            have += len(files) - len(missing)
            todo += missing
            if files:
                print(f"{kind:14} {year} {mon}: Drive {len(files):4}, in Azure {len(files) - len(missing):4}, "
                      f"to copy {len(missing):4}", flush=True)
            # copied by an earlier run that stopped before queueing it (azure), or before its parse finished (local)
            if args.apply and not args.no_parse and doc_type in parse_jobs.PARSEABLE and len(missing) < len(files):
                idx = blob_store.get_json(f"{blob_store.PARSED}/{root}/{year}/{mon}/_index.json") or {}
                new = {f["path"] for f in missing}
                again = ("missing",) if args.parse_in == "azure" else (*UNFINISHED, "missing")
                resume += [f["path"] for f in files if f["path"] not in new
                           and (idx.get(f["path"]) or {}).get("status", "missing") in again]
        plan[kind] = todo[:args.limit] if args.limit else todo
        exts = Counter(Path(f["name"]).suffix.lower() or "(none)" for f in todo)
        print(f"== {kind}: {len(todo)} to copy ({', '.join(f'{e} {n}' for e, n in exts.most_common())}), "
              f"{have} already in Azure" + (f"; copying the first {len(plan[kind])} (--limit)" if args.limit else ""))
    if skipped:
        print(f"\nSkipped ({len(skipped)}):")
        for s in skipped:
            print("  " + s)
    if not args.apply:
        print("\nDry run: nothing copied. Add --apply to copy and parse.")
        return

    queued = []
    tmp = Path(tempfile.mkdtemp(prefix="backfill-"))
    try:
        for kind in kinds:
            doc_type = TYPES[kind]
            parse = not args.no_parse and doc_type in parse_jobs.PARSEABLE
            ok = failed = 0
            with ThreadPoolExecutor(max(1, args.workers)) as ex:
                for n, (f, err) in enumerate(zip(plan[kind], ex.map(lambda f: copy(tmp, user_id, f), plan[kind])), 1):
                    if err:
                        failed += 1
                        print(f"  FAILED {f['path']}: {err}", flush=True)
                    else:
                        ok += 1
                        if parse:
                            parse_jobs.queue(f["path"])
                            queued.append(f["path"])
                    if n % 50 == 0:
                        print(f"  {kind}: {n}/{len(plan[kind])} done ({failed} failed)", flush=True)
            print(f"== {kind}: copied {ok}, failed {failed}" + (" (run again to retry them)" if failed else ""), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for s in resume:
        parse_jobs.queue(s)
    queued += resume
    if resume:
        print(f"== queued {len(resume)} copied by an earlier run that stopped before they were parsed")
    if not queued:
        return
    if args.parse_in == "azure":
        print(f"\nQueued {len(queued)} files for the Azure parse jobs: follow them on the Parsed tab.")
        return
    print(f"\nParsing {len(queued)} files here, one at a time (Ctrl+C stops; run again to carry on):", flush=True)
    status = wait(queued)
    print("Done: " + ", ".join(f"{k} {v}" for k, v in sorted(status.items())))
    # factsheets that were already stored, queued again by these portfolios (parse_jobs._refresh_factsheets)
    parse_jobs._pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
