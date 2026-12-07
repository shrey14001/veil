"""Persistent Python worker that executes agent-written analysis code on the TOKENISED DataFrame.

Protocol: first stdin line is an init JSON; then one JSON request per line, one JSON reply per line.
Network access is disabled inside the worker. The token map (needed only to write the user-facing,
re-hydrated copy of each chart) lives in memory, never on disk.
"""
import ast
import contextlib
import io
import json
import re
import socket
import sys
import traceback


class _NoNet(socket.socket):
    def __init__(self, *a, **k):
        raise PermissionError("network access is disabled in the Veil analysis sandbox")


socket.socket = _NoNet
socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(PermissionError("network disabled"))

init = json.loads(sys.stdin.readline())
sys.path.insert(0, init["veil_path"])

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from veil.rehydrate import Rehydrator  # noqa: E402

OUT = init["out_dir"]
_R = Rehydrator(dict(init.pop("token_map")).get)
df = pd.read_pickle(init["data"])
_charts: list = []
_files: list = []


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", name)[:80] or "output"


def save_chart(name: str = "chart", fig=None):
    """Save the current matplotlib figure. The user gets a copy with real labels."""
    fig = fig or plt.gcf()
    n = _safe(name)
    if not n.endswith(".png"):
        n += ".png"
    fig.savefig(f"{OUT}/agent/{n}", dpi=120, bbox_inches="tight")
    _R.figure(fig)
    fig.savefig(f"{OUT}/user/{n}", dpi=120, bbox_inches="tight")
    plt.close(fig)
    _charts.append(n)
    print(f"[chart saved: {n}]")


def save_file(obj, name: str):
    """Save a DataFrame (.csv/.xlsx) or text for the user to download."""
    n = _safe(name)
    path = f"{OUT}/agent/{n}"
    if isinstance(obj, pd.DataFrame):
        if n.endswith(".xlsx"):
            obj.to_excel(path, index=False)
        else:
            obj.to_csv(path, index=False)
    else:
        with open(path, "w") as f:
            f.write(str(obj))
    _files.append(n)
    print(f"[file saved: {n}]")


ns = {"df": df, "pd": pd, "np": np, "plt": plt, "save_chart": save_chart, "save_file": save_file}
pd.set_option("display.width", 160)
pd.set_option("display.max_columns", 30)
pd.set_option("display.max_rows", 60)


def run(code: str) -> str:
    tree = ast.parse(code)
    last = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = ast.Expression(tree.body.pop().value)
    exec(compile(tree, "<analysis>", "exec"), ns)
    if last is not None:
        v = eval(compile(last, "<analysis>", "eval"), ns)
        if v is not None:
            print(v if isinstance(v, str) else repr(v) if not hasattr(v, "to_string") else v.to_string())


for line in sys.stdin:
    req = json.loads(line)
    buf = io.StringIO()
    _charts.clear()
    _files.clear()
    ok = True
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            run(req["code"])
    except Exception:
        ok = False
        buf.write(traceback.format_exc(limit=2))
    out = buf.getvalue()
    if len(out) > 12000:
        out = out[:6000] + "\n...[truncated]...\n" + out[-5000:]
    sys.__stdout__.write(json.dumps({"ok": ok, "output": out, "charts": list(_charts), "files": list(_files)}) + "\n")
    sys.__stdout__.flush()
