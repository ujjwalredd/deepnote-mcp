"""
Stress + safety test harness for deepnote-mcp.

Covers:
  Happy path     — full load → SQL → Python → chart → notebook pipeline
  Persistence    — variables survive across tool calls
  Recovery       — bad SQL / bad Python don't kill the session
  Limits         — row cap, output cap, file size cap, block cap
  Path safety    — traversal attempts blocked
  Safe mode      — run_python and run_notebook refuse when SAFE_MODE=1

Usage: python stress_test.py
Exit code 0 = all green, 1 = any failure.
"""
from __future__ import annotations
import csv
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

# Import after sys.path tweak; SAFE_MODE off for the main suite.
os.environ.pop("DEEPNOTE_MCP_SAFE_MODE", None)
os.environ["DEEPNOTE_MCP_MAX_OUTPUT_CHARS"] = "2000"
os.environ["DEEPNOTE_MCP_MAX_ROWS"] = "5000"
os.environ["DEEPNOTE_MCP_MAX_FILE_MB"] = "5"
os.environ["DEEPNOTE_MCP_MAX_BLOCKS"] = "10"

import server  # noqa: E402

PASS, FAIL = "✅", "❌"
results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((name, cond, detail))
    print(f"  {PASS if cond else FAIL} {name}" + (f" — {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n── {title} ──")


def parse(s):
    return json.loads(s)


# ---------------------------------------------------------------------------
section("1. Happy path — load → SQL → Python → chart → notebook")

r = parse(server.load_csv("popular_cities_weather.csv", "cities"))
check("load_csv loads popular_cities_weather.csv",
      r.get("table") == "cities" and r.get("rows_in_session") == 5000,
      f"rows={r.get('rows_in_session')}")  # capped to MAX_ROWS=5000 by stress config

r = parse(server.run_sql(
    "SELECT city, ROUND(AVG(tmax), 1) AS mean_tmax FROM cities "
    "WHERE month(date) = 5 GROUP BY city ORDER BY mean_tmax DESC LIMIT 10",
    "hottest_may",
))
check("run_sql binds DataFrame", r.get("bound_to") == "hottest_may" and r.get("rows") == 10)

r = parse(server.run_python("hottest_may['mean_tmax'].max()"))
check("run_python sees prior var",
      r.get("success") and float(r.get("result_repr", "0")) > 30,
      f"max May tmax = {r.get('result_repr')}")

img = server.create_chart("hottest_may", "city", "mean_tmax", "bar",
                          title="Hottest cities — May tmax")
check("create_chart returns PNG",
      img.data[:8] == b"\x89PNG\r\n\x1a\n" and len(img.data) > 1000,
      f"{len(img.data)} bytes")

r = parse(server.run_notebook("cities_weather.deepnote"))
check("run_notebook .deepnote executes",
      r.get("format") == "deepnote" and len(r.get("blocks", [])) >= 4)
check("run_notebook all blocks succeed",
      all(b.get("success") for b in r.get("blocks", [])))

# ---------------------------------------------------------------------------
section("2. Persistence — session survives across calls")

server.run_python("x = 42")
r = parse(server.run_python("x * 2"))
check("python state persists", r.get("result_repr") == "84")

server.run_python("import pandas as pd; persist_df = pd.DataFrame({'a':[1,2,3]})")
vars_out = parse(server.list_session_vars())
names = {v["name"] for v in vars_out}
check("list_session_vars sees new DataFrame", "persist_df" in names)

# ---------------------------------------------------------------------------
section("3. Error recovery — bad input doesn't break the session")

r = parse(server.run_sql("SELECT * FROM nonexistent_table"))
check("bad SQL returns error JSON", "error" in r)

r = parse(server.run_python("undefined_variable_zzz"))
check("bad Python returns traceback", not r.get("success") and "NameError" in r.get("error", ""))

r = parse(server.run_python("x"))
check("session intact after error", r.get("result_repr") == "42")

# ---------------------------------------------------------------------------
section("4. Limits — caps enforced")

# Row cap on SQL
big_q = "SELECT * FROM range(20000) t(n)"
r = parse(server.run_sql(big_q, "big"))
check("SQL row cap injected", r.get("row_cap_applied") and r.get("rows") == 5000)

# Existing LIMIT preserved
r = parse(server.run_sql("SELECT * FROM range(100) t(n) LIMIT 7", "small"))
check("explicit LIMIT preserved", not r.get("row_cap_applied") and r.get("rows") == 7)

# Output truncation
big_print = "print('x' * 50000)"
r = parse(server.run_python(big_print))
check("stdout truncated to ~2000 chars", len(r.get("stdout", "")) < 2300 and "truncated" in r.get("stdout", ""))

# File size cap — synthesize a 6 MB file (cap = 5 MB)
with tempfile.NamedTemporaryFile(
    "w", delete=False, suffix=".csv", dir=str(ROOT / "examples")
) as f:
    f.write("a,b,c\n")
    row = "1,2," + "x" * 100 + "\n"
    while Path(f.name).stat().st_size < 6 * 1024 * 1024:
        f.write(row * 1000)
    big_path = Path(f.name)
try:
    r = parse(server.load_csv(big_path.name, "too_big"))
    check("file size cap rejects oversized CSV", "too large" in r.get("error", ""))
finally:
    big_path.unlink()

# Block cap on run_notebook — synthesize a .deepnote with 25 blocks (cap=10)
import yaml
proj = {
    "metadata": {"createdAt": "2026-05-07T00:00:00Z"},
    "project": {
        "id": "stress",
        "initNotebookId": "nb1",
        "integrations": [],
        "name": "stress",
        "notebooks": [{
            "id": "nb1",
            "name": "stress",
            "executionMode": "block",
            "isModule": False,
            "blocks": [
                {"id": f"b{i}", "blockGroup": f"g{i}", "sortingKey": f"{i:06d}",
                 "type": "code", "content": f"_stress_{i} = {i}", "outputs": [], "metadata": {}}
                for i in range(25)
            ],
        }],
        "settings": {},
    },
    "version": "1.0.0",
}
big_nb = ROOT / "examples" / "_stress.deepnote"
big_nb.write_text(yaml.safe_dump(proj))
try:
    r = parse(server.run_notebook("_stress.deepnote"))
    check("block cap applied at 10", r.get("block_cap_applied") and len(r["blocks"]) == 10)
finally:
    big_nb.unlink()

# Chart row cap — DataFrame with 10k rows, MAX_CHART_ROWS default is 5000
server.run_python(
    "import pandas as pd; big_df = pd.DataFrame({'x': list(range(10000)), 'y': list(range(10000))})"
)
img = server.create_chart("big_df", "x", "y", "point")
check("chart still renders for huge df", img.data[:8] == b"\x89PNG\r\n\x1a\n",
      f"{len(img.data)} bytes after sampling")

# ---------------------------------------------------------------------------
section("5. Path safety — traversal blocked")

r = parse(server.load_csv("../../../etc/passwd", "pw"))
check("traversal via ../ blocked", "outside DATA_DIR" in r.get("error", ""))

r = parse(server.load_csv("/etc/passwd", "pw"))
check("absolute path outside DATA_DIR blocked", "outside DATA_DIR" in r.get("error", ""))

r = parse(server.run_notebook("/tmp/whatever.deepnote"))
check("run_notebook absolute path blocked", "outside DATA_DIR" in r.get("error", ""))

# Bad table name (SQL identifier injection guard)
r = parse(server.load_csv("sales.csv", "drop table; --"))
check("invalid table_name rejected", "invalid table_name" in r.get("error", ""))

# Missing column on chart
try:
    server.create_chart("hottest_may", "nope", "mean_tmax", "bar")
    check("missing column raises", False, "no exception raised")
except ValueError as e:
    check("missing column raises", "not in DataFrame" in str(e))

# Bad chart_type
try:
    server.create_chart("hottest_may", "city", "mean_tmax", "pie")
    check("bad chart_type raises", False)
except ValueError as e:
    check("bad chart_type raises", "invalid chart_type" in str(e))

# ---------------------------------------------------------------------------
section("6. Safe mode — re-import server in subprocess with SAFE_MODE=1")

probe = """
import os, sys, json
os.environ['DEEPNOTE_MCP_SAFE_MODE'] = '1'
sys.path.insert(0, 'src')
import server
print('PY:', server.run_python('1+1'))
print('NB:', server.run_notebook('cities_weather.deepnote'))
print('SQL:', json.loads(server.run_sql('SELECT 1 AS one')).get('rows'))
"""
out = subprocess.run(
    [sys.executable, "-c", probe],
    cwd=str(ROOT), capture_output=True, text=True, timeout=30,
)
stdout = out.stdout
check("SAFE_MODE blocks run_python",
      'DEEPNOTE_MCP_SAFE_MODE' in stdout and 'PY:' in stdout)
check("SAFE_MODE blocks run_notebook",
      stdout.count('DEEPNOTE_MCP_SAFE_MODE') >= 2)
check("SAFE_MODE leaves run_sql working", "SQL: 1" in stdout)

# ---------------------------------------------------------------------------
section("Summary")
total = len(results)
passed = sum(1 for _, ok, _ in results if ok)
failed = total - passed
print(f"\n  {passed}/{total} passed, {failed} failed")
if failed:
    print("\nFailures:")
    for name, ok, detail in results:
        if not ok:
            print(f"  {FAIL} {name} — {detail}")
sys.exit(0 if failed == 0 else 1)
