"""
Deepnote MCP — turns Deepnote (via deepnote-toolkit) into a data agent
callable from any MCP client (Claude Desktop, Cursor, etc.).

Tools:
  - run_python    : execute Python in a stateful IPython kernel
  - run_sql       : run SQL against DuckDB (default) or a configured engine
  - load_csv      : ingest a CSV (path-checked) into DuckDB + session
  - create_chart  : render a Vega-Lite chart from a session DataFrame
  - run_notebook  : execute a .deepnote project (or .ipynb) end-to-end
  - list_session_vars : inspect what's in the session

Session state persists across tool calls within one server lifetime.

Safety controls (all configurable via env vars; see SAFETY_LIMITS below):
  - Path containment: file args must resolve under DEEPNOTE_MCP_DATA_DIR
    (override with DEEPNOTE_MCP_ALLOW_ABS=1 for trusted setups)
  - File-size cap on load_csv (DEEPNOTE_MCP_MAX_FILE_MB, default 100)
  - Row cap on SQL results (DEEPNOTE_MCP_MAX_ROWS, default 100_000) —
    queries without LIMIT get one injected automatically
  - Output truncation on stdout/stderr/result_repr
    (DEEPNOTE_MCP_MAX_OUTPUT_CHARS, default 16_000 per stream)
  - Block cap on run_notebook (DEEPNOTE_MCP_MAX_BLOCKS, default 200)
  - Chart row cap (DEEPNOTE_MCP_MAX_CHART_ROWS, default 5_000)
  - Safe mode: DEEPNOTE_MCP_SAFE_MODE=1 disables run_python and run_notebook
    (only SQL + load_csv + create_chart + introspection allowed)
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any

import duckdb
import nbformat
import pandas as pd
import yaml
from IPython.core.interactiveshell import InteractiveShell
from mcp.server.fastmcp import FastMCP, Image


# ---- config / safety -------------------------------------------------------

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _bool_env(name: str) -> bool:
    return os.environ.get(name, "").lower() in {"1", "true", "yes", "on"}


DATA_DIR = Path(
    os.environ.get("DEEPNOTE_MCP_DATA_DIR", Path(__file__).parent.parent / "examples")
).resolve()
ALLOW_ABS_PATHS = _bool_env("DEEPNOTE_MCP_ALLOW_ABS")
SAFE_MODE = _bool_env("DEEPNOTE_MCP_SAFE_MODE")

MAX_FILE_BYTES = _int_env("DEEPNOTE_MCP_MAX_FILE_MB", 100) * 1024 * 1024
MAX_ROWS = _int_env("DEEPNOTE_MCP_MAX_ROWS", 100_000)
MAX_PREVIEW = _int_env("DEEPNOTE_MCP_MAX_PREVIEW", 50)
MAX_OUTPUT_CHARS = _int_env("DEEPNOTE_MCP_MAX_OUTPUT_CHARS", 16_000)
MAX_BLOCKS = _int_env("DEEPNOTE_MCP_MAX_BLOCKS", 200)
MAX_CHART_ROWS = _int_env("DEEPNOTE_MCP_MAX_CHART_ROWS", 5_000)


class UnsafePath(ValueError):
    pass


def _safe_path(path: str) -> Path:
    """Resolve `path`. If relative, resolve against DATA_DIR. If absolute,
    require ALLOW_ABS_PATHS or that the path lives under DATA_DIR."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = (DATA_DIR / p).resolve()
    else:
        p = p.resolve()
    if not ALLOW_ABS_PATHS:
        try:
            p.relative_to(DATA_DIR)
        except ValueError as e:
            raise UnsafePath(
                f"path {p} is outside DATA_DIR ({DATA_DIR}); set DEEPNOTE_MCP_ALLOW_ABS=1 to permit"
            ) from e
    return p


def _truncate(s: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if s is None:
        return s
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n…[truncated {len(s) - limit} chars]"


# ---- session ---------------------------------------------------------------

SHELL = InteractiveShell.instance()
SHELL.user_ns.setdefault("pd", pd)

DEFAULT_DUCKDB_PATH = os.environ.get("DEEPNOTE_MCP_DUCKDB", ":memory:")
DUCK = duckdb.connect(DEFAULT_DUCKDB_PATH)
SHELL.user_ns["duck"] = DUCK


def _capture_run(code: str) -> dict[str, Any]:
    """Run code in the shared IPython shell, capturing stdout/stderr/result."""
    stdout, stderr = io.StringIO(), io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout, stderr
    try:
        result = SHELL.run_cell(code, store_history=False)
    finally:
        sys.stdout, sys.stderr = old_out, old_err

    payload: dict[str, Any] = {
        "stdout": _truncate(stdout.getvalue()),
        "stderr": _truncate(stderr.getvalue()),
        "success": result.success,
    }
    if result.error_in_exec is not None:
        payload["error"] = _truncate(
            "".join(
                traceback.format_exception(
                    type(result.error_in_exec),
                    result.error_in_exec,
                    result.error_in_exec.__traceback__,
                )
            )
        )
    if result.result is not None:
        try:
            payload["result_repr"] = _truncate(repr(result.result), 4000)
        except Exception:
            payload["result_repr"] = "<unrepresentable>"
    return payload


# ---- server ----------------------------------------------------------------

mcp = FastMCP(
    "deepnote-mcp",
    instructions=(
        "Deepnote-backed data agent. Use run_sql for tabular queries, run_python "
        "for arbitrary analysis, load_csv to ingest data, create_chart for "
        "visualizations, and run_notebook to execute a .deepnote project. "
        "Session state persists between calls."
    ),
)


@mcp.tool()
def run_python(code: str) -> str:
    """Execute Python in a stateful IPython kernel.

    Variables persist across calls. `pd` (pandas) and `duck` (DuckDB connection)
    are pre-imported. Returns JSON with stdout, stderr, and the last expression's repr.
    Disabled when DEEPNOTE_MCP_SAFE_MODE=1.
    """
    if SAFE_MODE:
        return json.dumps({"error": "run_python disabled by DEEPNOTE_MCP_SAFE_MODE"})
    return json.dumps(_capture_run(code), indent=2)


_HAS_LIMIT_RE = re.compile(r"\blimit\b\s+\d+\s*;?\s*$", re.IGNORECASE)


def _maybe_inject_limit(query: str) -> str:
    q = query.strip().rstrip(";")
    if _HAS_LIMIT_RE.search(q):
        return query
    if not q.lower().lstrip().startswith("select"):
        return query  # don't touch DDL/DML
    return f"SELECT * FROM ({q}) AS _capped LIMIT {MAX_ROWS}"


@mcp.tool()
def run_sql(query: str, bind_to: str = "df") -> str:
    """Run a SQL query against the in-process DuckDB engine.

    Stores the resulting DataFrame in the session as `bind_to` (default: `df`),
    then returns the first 50 rows + schema as JSON. SELECT queries without
    LIMIT are auto-capped at MAX_ROWS to protect the wire.
    """
    capped = _maybe_inject_limit(query)
    try:
        df = DUCK.execute(capped).fetchdf()
    except Exception as e:
        return json.dumps({"error": str(e)})
    SHELL.user_ns[bind_to] = df
    truncated = capped != query
    return json.dumps(
        {
            "bound_to": bind_to,
            "rows": int(len(df)),
            "row_cap_applied": truncated,
            "columns": [{"name": c, "dtype": str(df[c].dtype)} for c in df.columns],
            "preview": df.head(MAX_PREVIEW).to_dict(orient="records"),
        },
        default=str,
        indent=2,
    )


@mcp.tool()
def load_csv(path: str, table_name: str = "data") -> str:
    """Load a CSV file into DuckDB as a table and into the session as a DataFrame.

    Path is resolved relative to DATA_DIR; absolute paths require
    DEEPNOTE_MCP_ALLOW_ABS=1. File size capped by DEEPNOTE_MCP_MAX_FILE_MB.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
        return json.dumps({"error": f"invalid table_name: {table_name!r}"})
    try:
        p = _safe_path(path)
    except UnsafePath as e:
        return json.dumps({"error": str(e)})
    if not p.exists():
        return json.dumps({"error": f"file not found: {p}"})
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        return json.dumps(
            {"error": f"file too large: {size} bytes > {MAX_FILE_BYTES} cap"}
        )
    DUCK.execute(
        f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM read_csv_auto(?)",
        [str(p)],
    )
    df = DUCK.execute(f"SELECT * FROM {table_name} LIMIT {MAX_ROWS}").fetchdf()
    SHELL.user_ns[table_name] = df
    return json.dumps(
        {
            "loaded": str(p),
            "table": table_name,
            "bytes": size,
            "rows_in_session": int(len(df)),
            "columns": list(df.columns),
        }
    )


@mcp.tool()
def create_chart(
    df_var: str,
    x: str,
    y: str,
    chart_type: str = "bar",
    color: str | None = None,
    title: str | None = None,
) -> Image:
    """Render a Vega-Lite chart from a session DataFrame and return it as PNG.

    chart_type is one of: bar, line, point, area. DataFrame is sampled to
    MAX_CHART_ROWS to keep payloads manageable.
    """
    if chart_type not in {"bar", "line", "point", "area"}:
        raise ValueError(f"invalid chart_type: {chart_type}")
    if df_var not in SHELL.user_ns:
        raise ValueError(f"variable '{df_var}' not found in session — run a query first")
    df = SHELL.user_ns[df_var]
    if not isinstance(df, pd.DataFrame):
        raise ValueError(f"'{df_var}' is not a DataFrame")
    for col in (x, y, *((color,) if color else ())):
        if col not in df.columns:
            raise ValueError(f"column '{col}' not in DataFrame {df_var}")
    if len(df) > MAX_CHART_ROWS:
        df = df.sample(MAX_CHART_ROWS, random_state=0)

    spec: dict[str, Any] = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "data": {"values": df.to_dict(orient="records")},
        "mark": chart_type,
        "encoding": {
            "x": {"field": x, "type": "nominal" if df[x].dtype == object else "quantitative"},
            "y": {"field": y, "type": "quantitative"},
        },
        "width": 480,
        "height": 320,
    }
    if color:
        spec["encoding"]["color"] = {"field": color, "type": "nominal"}
    if title:
        spec["title"] = title

    import vl_convert as vlc

    png = vlc.vegalite_to_png(json.dumps(spec), scale=2)
    return Image(data=png, format="png")


def _iter_deepnote_blocks(project: dict) -> list[tuple[str, str, str]]:
    """Yield (notebook_name, block_id, source) for every code block in a .deepnote project."""
    out = []
    for nb in project.get("project", {}).get("notebooks", []):
        nb_name = nb.get("name", nb.get("id", "notebook"))
        blocks = sorted(nb.get("blocks", []), key=lambda b: b.get("sortingKey", ""))
        for b in blocks:
            if b.get("type") == "code":
                out.append((nb_name, b.get("id", ""), b.get("content", "")))
    return out


@mcp.tool()
def run_notebook(path: str, notebook: str | None = None) -> str:
    """Execute every code block of a .deepnote project (or .ipynb) in the shared session.

    Path-checked. Block count capped by DEEPNOTE_MCP_MAX_BLOCKS.
    Disabled when DEEPNOTE_MCP_SAFE_MODE=1.
    """
    if SAFE_MODE:
        return json.dumps({"error": "run_notebook disabled by DEEPNOTE_MCP_SAFE_MODE"})
    try:
        p = _safe_path(path)
    except UnsafePath as e:
        return json.dumps({"error": str(e)})
    if not p.exists():
        return json.dumps({"error": f"notebook not found: {p}"})

    if p.suffix == ".deepnote":
        project = yaml.safe_load(p.read_text())
        blocks = _iter_deepnote_blocks(project)
        if notebook:
            blocks = [b for b in blocks if b[0] == notebook]
        kind = "deepnote"
    else:
        nb = nbformat.read(p, as_version=4)
        blocks = [
            ("ipynb", str(i), cell.source)
            for i, cell in enumerate(nb.cells)
            if cell.cell_type == "code"
        ]
        kind = "ipynb"

    truncated = False
    if len(blocks) > MAX_BLOCKS:
        blocks = blocks[:MAX_BLOCKS]
        truncated = True

    results = []
    for nb_name, block_id, source in blocks:
        out = _capture_run(source)
        out["notebook"] = nb_name
        out["block_id"] = block_id
        results.append(out)
        if not out["success"]:
            break
    return json.dumps(
        {
            "format": kind,
            "path": str(p),
            "block_cap_applied": truncated,
            "blocks": results,
        },
        indent=2,
        default=str,
    )


@mcp.tool()
def list_session_vars() -> str:
    """List user-defined variables currently in the session."""
    skip = {"In", "Out", "exit", "quit", "get_ipython", "open"}
    rows = []
    for k, v in SHELL.user_ns.items():
        if k.startswith("_") or k in skip:
            continue
        t = type(v).__name__
        extra = ""
        if isinstance(v, pd.DataFrame):
            extra = f" shape={v.shape}"
        rows.append({"name": k, "type": t, "info": extra.strip()})
    return json.dumps(rows, indent=2)


if __name__ == "__main__":
    mcp.run()
