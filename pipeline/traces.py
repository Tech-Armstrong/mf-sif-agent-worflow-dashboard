"""The MF factsheet agent's LangSmith traces, read back for the Parsed tab's Trace view.

factsheet_parser.py (parsers/historical) traces each fund's extraction as a `fund_extraction` run: under it the
agent's model calls and tools (read_page, factsheet_date, submit, ...), on it the rubric scores as feedback. When
`enabled()`, parse_jobs turns that tracing on for the MF factsheet parser (only: the app and the other parsers are
not traced). Traces go to the LangSmith agent LANGSMITH_AGENT_ID, environment LANGSMITH_AGENT_ENVIRONMENT (local,
development, staging or production), as in Historical-Scheme-Portfolio. A fund's runs are found by its scheme code
among the runs that started during the factsheet's last parse.
"""
import asyncio
import json
import os
from datetime import datetime, timedelta
from functools import lru_cache

SETTINGS = ("LANGSMITH_API_KEY", "LANGSMITH_AGENT_ID", "LANGSMITH_AGENT_ENVIRONMENT")
MAX_TEXT = 6000  # characters of a tool's input or output sent to the page
SLACK = timedelta(minutes=2)  # around the parse's start and end: clocks and queueing


def enabled() -> bool:
    return all(os.getenv(k) for k in SETTINGS)


def parser_env() -> dict:
    """Tracing on for a parser process; the key and the agent it inherits. parse_jobs._exec sets both flags to
    "false" otherwise, and LangSmith reads LANGCHAIN_TRACING_V2 before LANGSMITH_TRACING."""
    return {"LANGSMITH_TRACING": "true", "LANGCHAIN_TRACING_V2": "true"} if enabled() else {}


@lru_cache(maxsize=1)
def _client():
    from langsmith import Client
    return Client()


_projects: dict[tuple, str] = {}


async def _project_id() -> str:
    """The tracing project the agent address names (one request, then kept)."""
    key = (os.environ["LANGSMITH_AGENT_ID"], os.environ["LANGSMITH_AGENT_ENVIRONMENT"].upper())
    if key not in _projects:
        r = await _client().sessions.resolve(kind="AGENT", id=key[0], environment=key[1])
        _projects[key] = str(r.session_id)
    return _projects[key]


def _host() -> str:
    """The LangSmith web app, for links: https://api.smith.langchain.com -> https://smith.langchain.com."""
    c = _client()
    return getattr(c, "_host_url", None) or c.api_url.replace("://api.", "://").replace(".api.", ".").rstrip("/")


def _unwrap(v):
    """A run's inputs/outputs as LangChain records them ({"input": ...}, a ToolMessage) -> the value itself."""
    if isinstance(v, dict) and len(v) == 1:
        v = next(iter(v.values()))
    if isinstance(v, dict) and "content" in v:
        v = v["content"]
    return v


def _text(v) -> str:
    v = _unwrap(v)
    if v is None:
        return ""
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1, default=str)
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + f"\n... ({len(s):,} characters in all)"


def _secs(d: dict) -> float | None:
    return round(d["latency_seconds"], 1) if d.get("latency_seconds") is not None else None


def _usage(d: dict) -> dict:
    """Tokens (prompt / output / of which reasoning) and cost in USD of a run, as LangSmith totals them."""
    details = d.get("completion_token_details") or {}
    details = details.get("raw", details)  # query_v2 nests them: {"raw": {"reasoning": 128, ...}}
    cost = d.get("total_cost")
    return {"tokens": d.get("total_tokens"), "prompt_tokens": d.get("prompt_tokens"),
            "output_tokens": d.get("completion_tokens"), "reasoning_tokens": details.get("reasoning"),
            "cost": float(cost) if cost not in (None, "") else None}


def _model_call(outputs, extra) -> dict:
    """What one model call decided (its text and the tools it asked for, with their arguments) and which model and
    reasoning effort it ran with."""
    out = {}
    params = (extra or {}).get("invocation_params") or {}
    out["model"] = params.get("model_name") or params.get("model")
    out["effort"] = params.get("reasoning_effort")
    try:
        msg = outputs["generations"][0][0]["message"]["kwargs"]
    except (KeyError, IndexError, TypeError):
        return out
    text = msg.get("content")
    if isinstance(text, list):  # content blocks
        text = " ".join(b.get("text", "") for b in text if isinstance(b, dict))
    out["text"] = (text or "").strip()[:MAX_TEXT]
    out["calls"] = [{"name": c.get("name"), "args": _text(c.get("args"))} for c in msg.get("tool_calls") or []]
    return out


def _result(outputs) -> dict:
    """The agent's final answer for the fund (fund_extraction's output), as the page shows it."""
    o = outputs if isinstance(outputs, dict) else {}
    keys = ("fund_found", "fund_name_on_page", "aum_month_end_cr", "aum_monthly_average_cr", "aum_as_on_date",
            "fund_managers", "source_pages", "notes")
    return {k: o.get(k) for k in keys if k in o}


async def fund_traces(start: datetime, end: datetime, codes: set[str], year, month: str) -> list[dict]:
    """The fund_extraction runs of these scheme codes that started between start and end for the factsheet of this
    year and month (the parser's --year/--month, in each run's metadata), oldest first, each with the agent's steps
    and the rubric scores. The month keeps out a neighbouring factsheet of the same AMC parsed just before or after."""
    c, pid = _client(), await _project_id()
    runs = []
    async for r in c.runs.query_v2(
            project_ids=[pid], filter='eq(name, "fund_extraction")', min_start_time=start - SLACK,
            max_start_time=end + SLACK, page_size=100,
            selects=["ID", "START_TIME", "LATENCY_SECONDS", "STATUS", "ERROR_PREVIEW", "TRACE_ID", "INPUTS", "OUTPUTS",
                     "METADATA", "APP_PATH", "TOTAL_TOKENS", "PROMPT_TOKENS", "COMPLETION_TOKENS",
                     "COMPLETION_TOKEN_DETAILS", "TOTAL_COST"]):
        d = r.model_dump()
        meta = d.get("metadata") or {}
        if (str((d.get("inputs") or {}).get("scheme_code")) in codes and str(meta.get("year")) == str(year)
                and str(meta.get("month", "")).upper() == month.upper()):
            runs.append(d)
    runs.sort(key=lambda d: d["start_time"])
    scores = await asyncio.to_thread(_scores, [d["id"] for d in runs])
    steps = await asyncio.gather(*(_steps(pid, d) for d in runs))
    host = _host()
    out = []
    for d, st in zip(runs, steps):
        i = d.get("inputs") or {}
        # query_v2 gives no totals on the fund's own run: add up its model calls
        llms = [s for s in st if s["type"] == "llm"]
        usage = {k: (sum(s[k] for s in llms if s.get(k) is not None) if any(s.get(k) is not None for s in llms) else None)
                 for k in ("tokens", "prompt_tokens", "output_tokens", "reasoning_tokens", "cost")}
        first_llm = next((s for s in st if s["type"] == "llm" and s.get("model")), {})
        out.append({
            "id": str(d["id"]), "scheme_code": str(i.get("scheme_code")), "fund": i.get("scheme_name"),
            "category": i.get("category"), "factsheet_month": i.get("factsheet_month"),
            "start_time": d["start_time"].isoformat(), "seconds": _secs(d), "status": d.get("status"),
            "error": d.get("error_preview"), "url": host + d["app_path"] if d.get("app_path") else None,
            **usage, "model": first_llm.get("model"), "effort": first_llm.get("effort"),
            "result": _result(d.get("outputs")),
            "scores": scores.get(str(d["id"]), []), "steps": st,
        })
    return out


def _scores(run_ids: list) -> dict[str, list[dict]]:
    """Rubric scores (LangSmith feedback) per run: [{key, score, comment}]."""
    out: dict[str, list[dict]] = {}
    if run_ids:
        for f in _client().list_feedback(run_ids=run_ids):
            out.setdefault(str(f.run_id), []).append({"key": f.key, "score": f.score, "comment": f.comment or ""})
    return out


async def _steps(pid: str, run: dict) -> list[dict]:
    """The model calls and tools under one fund_extraction run, in order. Tools come with their full input and output
    (truncated); a model call with its time and tokens."""
    c, rid = _client(), str(run["id"])
    window = dict(project_ids=[pid], trace_id=str(run["trace_id"]), min_start_time=run["start_time"] - timedelta(seconds=5),
                  max_start_time=run["start_time"] + timedelta(seconds=(run.get("latency_seconds") or 0) + 5))
    found = []
    async for r in c.runs.query_v2(**window, page_size=100,
                                   selects=["ID", "NAME", "RUN_TYPE", "STATUS", "START_TIME", "LATENCY_SECONDS",
                                            "DOTTED_ORDER", "PARENT_RUN_IDS", "TOTAL_TOKENS", "PROMPT_TOKENS",
                                            "COMPLETION_TOKENS", "COMPLETION_TOKEN_DETAILS", "TOTAL_COST",
                                            "ERROR_PREVIEW"]):
        d = r.model_dump()
        # the trace holds every fund of the factsheet (extracted in parallel): keep this run's descendants
        if rid in {str(p) for p in d.get("parent_run_ids") or []} and (d["run_type"] in ("llm", "tool") or d.get("error_preview")):
            found.append(d)
    found.sort(key=lambda d: d["dotted_order"])
    io, calls = {}, {}
    tool_ids = [str(d["id"]) for d in found if d["run_type"] == "tool"]
    llm_ids = [str(d["id"]) for d in found if d["run_type"] == "llm"]

    async def tools_io():
        if tool_ids:
            async for r in c.runs.query_v2(**window, ids=tool_ids, page_size=100, selects=["ID", "INPUTS", "OUTPUTS"]):
                d = r.model_dump()
                io[str(d["id"])] = (_text(d.get("inputs")), _text(d.get("outputs")))

    async def model_calls():  # outputs only: a model call's inputs are the factsheet pages, too big for the page
        if llm_ids:
            async for r in c.runs.query_v2(**window, ids=llm_ids, page_size=100, selects=["ID", "OUTPUTS", "EXTRA"]):
                d = r.model_dump()
                calls[str(d["id"])] = _model_call(d.get("outputs"), d.get("extra"))

    await asyncio.gather(tools_io(), model_calls())
    t0 = run["start_time"]
    return [{"type": d["run_type"] if d["run_type"] in ("llm", "tool") else "other", "name": d["name"],
             "seconds": _secs(d), **_usage(d), "status": d.get("status"), "error": d.get("error_preview"),
             "offset": round((d["start_time"] - t0).total_seconds(), 2) if d.get("start_time") else None,
             "input": io.get(str(d["id"]), ("", ""))[0], "output": io.get(str(d["id"]), ("", ""))[1],
             **calls.get(str(d["id"]), {})} for d in found]
