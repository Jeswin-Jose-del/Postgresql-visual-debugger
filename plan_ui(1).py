#!/usr/bin/env python3
"""
plan_ui.py - live view of the PostgreSQL optimizer's current plan tree.

It reads the [OPT] and [TREE] lines that the modified planner writes to the
server log, splits the latest query into steps (rewrites, join levels, final
plan) and serves a web page that shows one column per step. The page refreshes
every second, so while the debugger is paused at a breakpoint it shows the
trees logged so far, and a new column appears each time you continue.

Run (inside the dev container):
    python3 plan_ui.py                 # reads ~/pg.log, serves on port 8765
    python3 plan_ui.py --log ~/pg.log --port 8765
Then open http://localhost:8765 in a browser on Windows.

Only the Python standard library is used.
"""

import argparse
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# "2026-11-16 18:30:06.198 UTC [3318] LOG:  message"
LINE_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)\s+\S+\s+\[(\d+)\]\s+(\w+):\s\s(.*)$")
# Path/plan node: "MergeJoin (a b) rows=32512 cost=359.57..860.00"
COST_NODE_RE = re.compile(
    r"^(\w+)(?: \(([^)]*)\))? rows=(\S+) cost=([\d.]+)\.\.([\d.]+)\s*$")
# Rewrite node: "FromList (1 items, WHERE: yes)", "Join SEMI", "Table (a)"
REWRITE_NODE_RE = re.compile(r"^(\w+)(?: (.*))?$")

MAX_BYTES = 20 * 1024 * 1024   # only read the last 20 MB of the log
MAX_QUERIES = 30               # keep the last 30 planned queries


# --------------------------------------------------------------------------
# Log parsing
# --------------------------------------------------------------------------

def read_log_lines(path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > MAX_BYTES:
            f.seek(size - MAX_BYTES)
            f.readline()                    # drop the partial first line
        data = f.read()
    return data.decode("utf-8", errors="replace").splitlines()


def parse_node(text):
    """Turn one tree line (without indentation) into a node dict."""
    m = COST_NODE_RE.match(text)
    if m:
        return {
            "name": m.group(1),
            "tables": m.group(2) or "",
            "rows": m.group(3),
            "startup": m.group(4),
            "total": m.group(5),
            "children": [],
        }
    m = REWRITE_NODE_RE.match(text)
    name = m.group(1) if m else text
    detail = (m.group(2) or "") if m else ""
    if detail.startswith("(") and detail.endswith(")"):
        detail = detail[1:-1]
    return {"name": name, "detail": detail, "children": []}


def build_tree(lines):
    """lines: list of (depth, node). Returns the root node (or None)."""
    root = None
    stack = []
    for depth, node in lines:
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        elif root is None:
            root = node
        else:                               # a second root: keep it anyway
            root = {"name": "(group)", "detail": "", "children": [root, node]}
        stack.append((depth, node))
    return root


def new_query(ts, pid, sql):
    return {"start": ts, "pid": pid, "sql": sql, "steps": [], "trace": [],
            "_cur": None, "_level_attempts": {}, "_cur_join_level": None,
            "_dp": {"tables": {}, "events": [], "method": None, "finals": {},
                    "levels_needed": None}}


def new_step(query, kind, title, note=""):
    step = {"kind": kind, "title": title, "note": note, "trees": [],
            "_tree_lines": []}
    query["steps"].append(step)
    return step


def start_tree(step, label=""):
    step["_tree_lines"].append((label, []))


def parse_log(path):
    queries = []
    active = {}          # pid -> query currently being planned
    pending_sql = {}     # pid -> last "statement:" line (if log_statement on)

    for raw in read_log_lines(path):
        m = LINE_RE.match(raw)
        if not m:
            continue
        ts, pid, _level, msg = m.groups()

        if msg.startswith("statement: "):
            pending_sql[pid] = msg[len("statement: "):]
            continue

        if msg.startswith("[DP] "):
            q = active.get(pid)
            if q is not None:
                parse_dp_line(q["_dp"], msg[len("[DP] "):])
            continue

        if msg.startswith("[OPT]"):
            body = msg[len("[OPT] "):]
            if body.startswith("1. standard_planner"):
                q = new_query(ts, pid, pending_sql.pop(pid, ""))
                queries.append(q)
                active[pid] = q
            q = active.get(pid)
            if q is None:
                continue
            q["trace"].append({"ts": ts[11:], "text": body,
                               "step": len(q["steps"])})

            if body.startswith("2. rewrite"):
                if "before rewrites" in body:
                    st = new_step(q, "rewrite", "Query tree before rewrites")
                    start_tree(st)
                    q["_cur"] = st
                else:
                    rm = re.match(r"2\. rewrite (\S+): (.*)$", body)
                    name = rm.group(1) if rm else "?"
                    if rm and rm.group(2).startswith("CHANGED"):
                        st = new_step(q, "rewrite", "After " + name,
                                      "changed the tree")
                        start_tree(st)
                        q["_cur"] = st
                    else:
                        new_step(q, "rewrite", "After " + name,
                                 "no change", )["unchanged"] = True
                        q["_cur"] = None
            elif body.startswith("7. join_search_one_level"):
                lm = re.search(r"size (\d+)", body)
                if lm:
                    lvl = int(lm.group(1))
                    q["_cur_join_level"] = lvl
                    q["_level_attempts"].setdefault(lvl, 0)
                q["_cur"] = None
            elif body.startswith("8. make_join_rel"):
                lvl = q["_cur_join_level"]
                if lvl is not None:
                    q["_level_attempts"][lvl] = q["_level_attempts"].get(lvl, 0) + 1
                q["_cur"] = None
            elif body.startswith("9. join search method"):
                dp = q["_dp"]
                dp["method"] = "GEQO" if "GEQO" in body else "DP"
                nm = re.search(r"method: (\d+) tables", body)
                if nm:
                    dp["levels_needed"] = int(nm.group(1))
                q["_cur"] = None
            elif body.startswith("12."):
                st = new_step(q, "plan", "Final plan (create_plan)")
                start_tree(st)
                q["_cur"] = st
            else:
                q["_cur"] = None
            continue

        if msg.startswith("[TREE]"):
            q = active.get(pid)
            if q is None:
                continue
            text = msg[len("[TREE] "):]
            lm = re.match(r"level (\d+): cheapest path", text)
            if lm:
                lvl = int(lm.group(1))
                km = re.search(r"\((\d+) paths kept\)", text)
                kept = int(km.group(1)) if km else None
                last = q["steps"][-1] if q["steps"] else None
                if last and last["kind"] == "level" and last.get("level") == lvl:
                    st = last
                else:
                    st = new_step(q, "level", "Join level %d" % lvl)
                    st["level"] = lvl
                start_tree(st, kept)
                q["_cur"] = st
                q["_dp"]["_pending_final"] = (lvl, kept)
                continue
            st = q["_cur"]
            if st is None or not st["_tree_lines"]:
                continue
            stripped = text.lstrip(" ")
            depth = (len(text) - len(stripped)) // 2
            node = parse_node(stripped.strip())
            st["_tree_lines"][-1][1].append((depth, node))
            pend = q["_dp"].pop("_pending_final", None)
            if pend and depth == 0 and st["kind"] == "level":
                # the root line names the set of tables that just got its winner
                key = " ".join(node.get("tables", "").split())
                ev = q["_dp"]["events"]
                q["_dp"]["finals"][key] = {
                    "level": pend[0], "kept": pend[1], "at": len(ev),
                    "type": node["name"], "total": node.get("total"),
                    "startup": node.get("startup"), "rows": node.get("rows")}

    queries = queries[-MAX_QUERIES:]
    for q in queries:
        finish_query(q)
    return queries


# --------------------------------------------------------------------------
# System-R DP table, from the [DP] lines
# --------------------------------------------------------------------------

DP_ADD_RE = re.compile(
    r"add rel=\{([\d ]*)\} type=(\S+) outer=\{([\d ]*)\} inner=\{([\d ]*)\} "
    r"rows=(\S+) cost=([\d.]+)\.\.([\d.]+) sorted=(\w+) param=(\w+) -> (\w+) removed=(-?\d+)")
DP_TRY_RE = re.compile(r"try \{([\d ]*)\} x \{([\d ]*)\}")
DP_TABLE_RE = re.compile(r"table (\d+) = (.+)$")


def names_of(dp, nums):
    """'1 3' -> 't mc' (numbers that are not tables, e.g. outer joins, are skipped)."""
    out = [dp["tables"][n] for n in sorted(int(x) for x in nums.split()) if n in dp["tables"]]
    return " ".join(out)


def parse_dp_line(dp, body):
    m = DP_TABLE_RE.match(body)
    if m:
        dp["tables"][int(m.group(1))] = m.group(2).strip()
        return
    m = DP_TRY_RE.match(body)
    if m:
        a, b = names_of(dp, m.group(1)), names_of(dp, m.group(2))
        if a and b:
            dp["events"].append({"k": "try", "a": a, "b": b,
                                 "rel": names_of(dp, m.group(1) + " " + m.group(2))})
        return
    m = DP_ADD_RE.match(body)
    if m:
        rel = names_of(dp, m.group(1))
        if not rel or rel in dp["finals"]:
            return                      # upper rels, or changes after the winner was fixed
        dp["events"].append({
            "k": "add", "rel": rel, "type": m.group(2),
            "outer": names_of(dp, m.group(3)), "inner": names_of(dp, m.group(4)),
            "rows": m.group(5), "startup": m.group(6), "total": m.group(7),
            "sorted": m.group(8) == "yes", "param": m.group(9) == "yes",
            "kept": m.group(10) == "kept", "removed": int(m.group(11))})


def build_dp(dp):
    events = dp["events"]
    sets = {}
    order = []
    for i, ev in enumerate(events):
        key = ev["rel"]
        s = sets.get(key)
        if s is None:
            s = sets[key] = {"key": key, "size": len(key.split()), "tries": [],
                             "offered": [], "first": i, "last": i}
            order.append(key)
        s["last"] = i
        if ev["k"] == "try":
            pair = ev["a"] + "  ⋈  " + ev["b"]
            if pair not in s["tries"]:
                s["tries"].append(pair)
        else:
            s["offered"].append({k: ev[k] for k in ("type", "outer", "inner", "rows", "startup",
                                                    "total", "sorted", "param", "kept", "removed")})
    for key, fin in dp["finals"].items():
        if key not in sets:
            sets[key] = {"key": key, "size": len(key.split()), "tries": [], "offered": [],
                         "first": fin["at"], "last": fin["at"]}
            order.append(key)

    current = events[-1]["rel"] if events else None
    levels = {}
    totals = {"sets": 0, "offered": 0, "pruned": 0}
    for key in order:
        s = sets[key]
        fin = dp["finals"].get(key)
        kept_now = sum(1 for o in s["offered"] if o["kept"]) - sum(max(o["removed"], 0) for o in s["offered"])
        s["kept"] = fin["kept"] if fin and fin["kept"] is not None else kept_now
        s["pruned"] = max(len(s["offered"]) - s["kept"], 0)
        s["level"] = fin["level"] if fin else s["size"]
        s["done"] = fin is not None
        s["current"] = (key == current and not s["done"])
        if fin:
            s["winner"] = {k: fin[k] for k in ("type", "total", "startup", "rows")}
            for o in reversed(s["offered"]):
                if o["kept"] and o["type"] == fin["type"] and o["total"] == fin["total"]:
                    o["winner"] = True
                    s["winner"]["outer"], s["winner"]["inner"] = o["outer"], o["inner"]
                    break
        levels.setdefault(s["level"], []).append(s)
        totals["sets"] += 1
        totals["offered"] += len(s["offered"])
        totals["pruned"] += s["pruned"]
    return {"method": dp["method"], "levels_needed": dp["levels_needed"],
            "tables": [dp["tables"][n] for n in sorted(dp["tables"])],
            "totals": totals, "has_data": bool(events),
            "levels": [{"level": k, "sets": levels[k]} for k in sorted(levels)]}


# --------------------------------------------------------------------------
# Post-processing: build trees, mark changes and reuse
# --------------------------------------------------------------------------

def node_label(n):
    return "%s|%s|%s" % (n["name"], n.get("tables", ""), n.get("detail", ""))


def mark_rewrite_changes(tree, prev):
    """Flag nodes that differ from the same position in the previous tree."""
    def walk(n, p):
        n["changed"] = p is None or node_label(n) != node_label(p)
        for i, c in enumerate(n["children"]):
            pc = p["children"][i] if p and i < len(p["children"]) else None
            walk(c, pc)
    if tree:
        walk(tree, prev)


def path_sig(n):
    return "%s|%s|%s|%s" % (n["name"], n.get("tables", ""),
                            n.get("startup", ""), n.get("total", ""))


def mark_reuse(tree, winners):
    """Flag sub-trees that are an earlier level's winner, reused unchanged."""
    def walk(n, is_root):
        if not is_root and path_sig(n) in winners:
            n["reused_from"] = winners[path_sig(n)]
            return                      # whole sub-tree is the reused winner
        for c in n["children"]:
            walk(c, False)
    if tree:
        walk(tree, True)


def finish_query(q):
    prev_rewrite_tree = None
    winners = {}                        # signature -> level it won at
    for st in q["steps"]:
        for label, lines in st.pop("_tree_lines"):
            tree = build_tree(lines)
            if tree is None:
                continue
            st["trees"].append({"label": tree.get("tables", ""), "root": tree})

        if st["kind"] == "rewrite":
            if st.get("unchanged") and prev_rewrite_tree is not None:
                st["trees"] = [{"label": "", "root": prev_rewrite_tree,
                                "same_as_before": True}]
            elif st["trees"]:
                root = st["trees"][0]["root"]
                if prev_rewrite_tree is not None:
                    mark_rewrite_changes(root, prev_rewrite_tree)
                prev_rewrite_tree = root

        elif st["kind"] == "level":
            lvl = st["level"]
            st["attempts"] = q["_level_attempts"].get(lvl)
            st["note"] = "%d set(s) of %d tables" % (len(st["trees"]), lvl)
            if st["attempts"]:
                st["note"] += ", %d make_join_rel call(s)" % st["attempts"]
            for t in st["trees"]:
                mark_reuse(t["root"], winners)
            for t in st["trees"]:
                winners[path_sig(t["root"])] = lvl

    q["dp"] = build_dp(q.pop("_dp"))
    q.pop("trace", None)
    for k in ("_cur", "_level_attempts", "_cur_join_level"):
        q.pop(k, None)


_cache = {"key": None, "data": None}


def get_queries(path):
    try:
        stat = os.stat(path)
    except OSError as e:
        return None, str(e)
    key = (stat.st_size, stat.st_mtime_ns)
    if _cache["key"] != key:
        data = parse_log(path)
        newest = None
        for q in reversed(data):
            if q["dp"]["has_data"] or q["dp"]["method"]:
                newest = q
                break
        for q in data:
            if q is not newest:
                q["dp"] = None
        _cache["data"] = data
        _cache["key"] = key
    return _cache["data"], None


# --------------------------------------------------------------------------
# Web page
# --------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Optimizer Viewer</title>
<style>
:root {
  --bg: #ffffff; --panel: #f7f8fa; --text: #1d2330; --muted: #6b7280; --line: #b8c0cc;
  --border: #dde1e7; --accent: #2563eb; --accent-bg: #eef3ff;
  --scan: #e7f6ec; --scan-b: #3c9a5f; --join: #e8efff; --join-b: #3b6fd8;
  --helper: #f2f2f4; --helper-b: #8a8f99; --rw: #f3ecff; --rw-b: #7c4ddb;
  --sub: #fff3e3; --sub-b: #d68a1d; --chg: #fff4c2; --chg-b: #d4a400;
  --kept: #1f8a4c; --pruned: #9aa1ad; --win: #b7791f;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171c; --panel: #1b1f25; --text: #e6e8ec; --muted: #9aa1ad; --line: #4a525e;
    --border: #2c323b; --accent: #6b9bff; --accent-bg: #1f2a44;
    --scan: #183323; --scan-b: #4fbf7a; --join: #1b2847; --join-b: #6b9bff;
    --helper: #262a31; --helper-b: #8a8f99; --rw: #2a2140; --rw-b: #a985ff;
    --sub: #3a2c15; --sub-b: #f0a73c; --chg: #3d3410; --chg-b: #f2c94c;
    --kept: #4fbf7a; --pruned: #6b7280; --win: #f2c94c;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.4 system-ui, -apple-system, "Segoe UI", sans-serif; }
nav { display: flex; gap: 4px; padding: 10px 16px 0; border-bottom: 1px solid var(--border); }
nav button { font: inherit; color: var(--muted); background: none; border: none;
  border-bottom: 2px solid transparent; padding: 6px 12px; cursor: pointer; }
nav button.on { color: var(--text); border-bottom-color: var(--accent); font-weight: 600; }
.view { padding: 20px 16px; }
.view[hidden] { display: none; }
.empty { color: var(--muted); }

/* tree */
#tree { overflow-x: auto; }
ul.tree, ul.tree ul { list-style: none; margin: 0; padding: 0; }
ul.tree ul { margin-left: 16px; padding-left: 14px; border-left: 1px solid var(--line); }
ul.tree li { position: relative; padding: 4px 0; }
ul.tree ul > li::before { content: ""; position: absolute; left: -14px; top: 18px;
  width: 13px; border-top: 1px solid var(--line); }
.node { display: inline-block; border: 1px solid var(--helper-b); background: var(--helper);
  border-radius: 6px; padding: 4px 10px; white-space: nowrap; }
.node b { font-weight: 600; }
.node .tb { color: var(--muted); margin-left: 4px; }
.node .c { display: block; font-size: 12px; color: var(--muted);
  font-family: ui-monospace, Consolas, monospace; }
.node.scan { background: var(--scan); border-color: var(--scan-b); }
.node.join { background: var(--join); border-color: var(--join-b); }
.node.rw { background: var(--rw); border-color: var(--rw-b); }
.node.sub { background: var(--sub); border-color: var(--sub-b); }
.node.changed { background: var(--chg); border-color: var(--chg-b); }
.node.reused { border-style: dashed; }
.badge { display: inline-block; font-size: 10px; padding: 0 5px; margin-left: 6px;
  border-radius: 8px; background: var(--accent-bg); color: var(--accent); vertical-align: 1px; }

/* System-R DP table */
.summary { font-size: 14px; margin-bottom: 4px; }
.summary b { font-variant-numeric: tabular-nums; }
.explain { font-size: 13px; color: var(--muted); margin-bottom: 16px; max-width: 900px; }
.grid { display: flex; gap: 14px; overflow-x: auto; align-items: flex-start; padding-bottom: 8px; }
.level { flex: none; width: 320px; }
.level h3 { font-size: 13px; margin: 0 0 8px; color: var(--muted); font-weight: 600;
  text-transform: uppercase; letter-spacing: .04em; }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 10px; margin-bottom: 8px; cursor: pointer; }
.card.current { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-bg); }
.card.building { border-style: dashed; }
.card.src { border-color: var(--win); }
.card .set { font-weight: 600; }
.card .set span { color: var(--muted); font-weight: 400; font-size: 12px; margin-left: 6px; }
.card .win { font-size: 13px; margin-top: 3px; }
.card .win .cost { font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--muted); }
.card .from { font-size: 12px; color: var(--muted); }
.card .stats { font-size: 12px; margin-top: 4px; color: var(--muted); font-variant-numeric: tabular-nums; }
.card .stats .k { color: var(--kept); }
.bar { height: 4px; border-radius: 2px; background: var(--border); margin-top: 5px; overflow: hidden; display: flex; }
.bar i { display: block; height: 100%; background: var(--kept); }
.detail { margin-top: 8px; max-height: 280px; overflow: auto; border-top: 1px solid var(--border); padding-top: 6px; }
.detail .tries { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
table.paths { width: 100%; border-collapse: collapse; font-size: 12px; }
table.paths td { padding: 2px 4px; border-bottom: 1px solid var(--border); vertical-align: top; white-space: nowrap; }
table.paths td.num { font-family: ui-monospace, Consolas, monospace; text-align: right; white-space: nowrap; }
table.paths tr.pruned td { color: var(--pruned); }
table.paths tr.kept td.res { color: var(--kept); }
table.paths tr.winner td { font-weight: 600; }
table.paths tr.winner td.res { color: var(--win); }
.tag { font-size: 10px; border: 1px solid var(--border); border-radius: 6px; padding: 0 4px; margin-left: 3px; color: var(--muted); }
</style>
</head>
<body>
<nav>
  <button id="tab-tree" class="on">Plan tree</button>
  <button id="tab-dp">System-R DP</button>
</nav>
<section id="view-tree" class="view"><div id="tree"><div class="empty">Waiting for a tree…</div></div></section>
<section id="view-dp" class="view" hidden><div id="dp"><div class="empty">Waiting for a query with a join…</div></div></section>
<script>
const SCANS = ["SeqScan","IndexScan","IndexOnlyScan","BitmapHeapScan"];
const JOINS = ["NestLoop","MergeJoin","HashJoin"];
let tab = "tree", lastTreeKey = "", lastDpKey = "", lastData = null;
const open = new Set();
let hoverSrc = [];

try { if (localStorage.getItem("opt-tab") === "dp") tab = "dp"; } catch (e) {}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

/* ---------- plan tree tab ---------- */
function nodeBox(n, kind, same) {
  const box = el("span", "node");
  if (kind === "rewrite") {
    if (n.name === "Table") box.classList.add("scan");
    else if (n.name === "Subquery") box.classList.add("sub");
    else box.classList.add("rw");
    if (n.changed && !same) box.classList.add("changed");
  } else {
    if (SCANS.includes(n.name)) box.classList.add("scan");
    else if (JOINS.includes(n.name)) box.classList.add("join");
    if (n.reused_from) box.classList.add("reused");
  }
  box.appendChild(el("b", "", n.name));
  const extra = n.tables || n.detail;
  if (extra) box.appendChild(el("span", "tb", "(" + extra + ")"));
  if (n.reused_from) box.appendChild(el("span", "badge", "reused from level " + n.reused_from));
  if (kind === "rewrite" && n.changed && !same) box.appendChild(el("span", "badge", "new"));
  if (n.rows !== undefined)
    box.appendChild(el("span", "c", "rows=" + n.rows + "  cost=" + n.startup + ".." + n.total));
  return box;
}
function treeList(n, kind, same) {
  const li = el("li");
  li.appendChild(nodeBox(n, kind, same));
  if (n.children && n.children.length) {
    const ul = el("ul");
    n.children.forEach(c => ul.appendChild(treeList(c, kind, same)));
    li.appendChild(ul);
  }
  return li;
}
function renderTree(data) {
  let step = null, tree = null;
  for (let qi = data.queries.length - 1; qi >= 0 && !tree; qi--) {
    const steps = data.queries[qi].steps;
    for (let si = steps.length - 1; si >= 0 && !tree; si--)
      if (steps[si].trees.length) { step = steps[si]; tree = steps[si].trees[steps[si].trees.length - 1]; }
  }
  if (!tree) return;
  const key = JSON.stringify(tree);
  if (key === lastTreeKey) return;
  lastTreeKey = key;
  const box = document.getElementById("tree");
  box.innerHTML = "";
  const ul = el("ul", "tree");
  ul.appendChild(treeList(tree.root, step.kind === "rewrite" ? "rewrite" : "path", !!tree.same_as_before));
  box.appendChild(ul);
}

/* ---------- System-R DP tab ---------- */
function fmt(n) { return Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }); }

function card(s) {
  const c = el("div", "card");
  c.dataset.key = s.key;
  if (s.current) c.classList.add("current");
  if (!s.done) c.classList.add("building");
  if (hoverSrc.includes(s.key)) c.classList.add("src");

  const set = el("div", "set", "{" + s.key + "}");
  set.appendChild(el("span", "", s.done ? "" : (s.current ? "building now" : "in progress")));
  c.appendChild(set);

  if (s.winner) {
    const w = el("div", "win");
    w.appendChild(el("b", "", "★ " + s.winner.type + " "));
    w.appendChild(el("span", "cost", "cost " + fmt(s.winner.total) + "  rows " + fmt(s.winner.rows)));
    c.appendChild(w);
    if (s.winner.outer && s.winner.inner)
      c.appendChild(el("div", "from", "= {" + s.winner.outer + "} ⋈ {" + s.winner.inner + "}  (best plans from lower levels)"));
  }
  const st = el("div", "stats");
  if (s.size > 1) st.appendChild(document.createTextNode(s.tries.length + " pair(s) tried · "));
  st.appendChild(document.createTextNode(s.offered.length + (s.offered.length === 1 ? " plan" : " plans") + " offered · "));
  st.appendChild(el("span", "k", s.kept + " kept"));
  st.appendChild(document.createTextNode(" · " + s.pruned + " pruned"));
  c.appendChild(st);
  const bar = el("div", "bar"), fill = el("i");
  fill.style.width = (s.offered.length ? Math.round(100 * s.kept / s.offered.length) : 0) + "%";
  bar.appendChild(fill); c.appendChild(bar);

  if (open.has(s.key)) {
    const d = el("div", "detail");
    if (s.tries.length) d.appendChild(el("div", "tries", "Pairs tried: " + s.tries.join(",  ")));
    d.appendChild(el("div", "tries", "★ winner · ✓ accepted when offered (a better plan may drop it later) · ✗ pruned · −n = dropped n older plans"));
    const t = el("table", "paths");
    s.offered.forEach((o, i) => {
      const tr = el("tr", o.winner ? "winner" : (o.kept ? "kept" : "pruned"));
      tr.appendChild(el("td", "num", String(i + 1)));
      const name = el("td", "", o.type);
      if (o.sorted) name.appendChild(el("span", "tag", "sorted"));
      if (o.param) name.appendChild(el("span", "tag", "param"));
      tr.appendChild(name);
      tr.appendChild(el("td", "", o.outer ? "{" + o.outer + "} ⋈ {" + o.inner + "}" : ""));
      tr.appendChild(el("td", "num", fmt(o.total)));
      let res = o.winner ? "★" : (o.kept ? "✓" : "✗");
      if (o.removed > 0) res += " −" + o.removed;
      tr.appendChild(el("td", "res", res));
      t.appendChild(tr);
    });
    d.appendChild(t);
    c.appendChild(d);
  }
  c.addEventListener("click", ev => {
    if (ev.target.closest(".detail")) return;
    open.has(s.key) ? open.delete(s.key) : open.add(s.key);
    lastDpKey = ""; renderDp(lastData);
  });
  c.addEventListener("mouseenter", () => {
    hoverSrc = s.winner && s.winner.outer ? [s.winner.outer, s.winner.inner] : [];
    document.querySelectorAll(".card").forEach(x => x.classList.toggle("src", hoverSrc.includes(x.dataset.key)));
  });
  c.addEventListener("mouseleave", () => {
    hoverSrc = [];
    document.querySelectorAll(".card.src").forEach(x => x.classList.remove("src"));
  });
  return c;
}

function renderDp(data) {
  if (!data) return;
  const q = data.queries.slice().reverse().find(x => x.dp);
  const box = document.getElementById("dp");
  if (!q) return;
  const dp = q.dp;
  const key = JSON.stringify(dp) + "|" + [...open].join(",");
  if (key === lastDpKey) return;
  lastDpKey = key;
  const sx = box.querySelector(".grid") ? box.querySelector(".grid").scrollLeft : null;
  box.innerHTML = "";

  if (dp.method === "GEQO") {
    box.appendChild(el("div", "summary", "This query used GEQO (genetic algorithm) for " + dp.levels_needed +
      " tables, so there is no System-R DP table: join orders were sampled and evolved, not enumerated level by level."));
    box.appendChild(el("div", "explain", "Run it with a higher geqo_threshold (RESET geqo_threshold) to see the DP table."));
    return;
  }
  const t = dp.totals;
  const sum = el("div", "summary");
  sum.innerHTML = "";
  [["Tables ", dp.tables.length], [" · table sets ", t.sets], [" · plans offered ", t.offered],
   [" · pruned ", t.pruned]].forEach(([label, v]) => {
    sum.appendChild(document.createTextNode(label)); sum.appendChild(el("b", "", fmt(v)));
  });
  box.appendChild(sum);
  box.appendChild(el("div", "explain",
    "Each column is one DP level: all sets of k tables. Every plan offered for a set is compared on cost and sort order; " +
    "dominated plans are pruned, so only a few survive. A set at level k is built only from the surviving plans of smaller sets " +
    "(hover a card to see which). Click a card for every plan considered."));

  const grid = el("div", "grid");
  dp.levels.forEach(L => {
    const col = el("div", "level");
    col.appendChild(el("h3", "", "Level " + L.level + " · " + L.sets.length + " set" + (L.sets.length > 1 ? "s" : "")));
    L.sets.forEach(s => col.appendChild(card(s)));
    grid.appendChild(col);
  });
  box.appendChild(grid);
  if (sx !== null) grid.scrollLeft = sx;
  const cur = grid.querySelector(".card.current");
  if (cur) cur.scrollIntoView({ block: "nearest", inline: "nearest" });
}

/* ---------- tabs + polling ---------- */
function setTab(t) {
  tab = t;
  try { localStorage.setItem("opt-tab", t); } catch (e) {}
  document.getElementById("tab-tree").classList.toggle("on", t === "tree");
  document.getElementById("tab-dp").classList.toggle("on", t === "dp");
  document.getElementById("view-tree").hidden = t !== "tree";
  document.getElementById("view-dp").hidden = t !== "dp";
  lastTreeKey = ""; lastDpKey = "";
  if (lastData) { renderTree(lastData); renderDp(lastData); }
}
document.getElementById("tab-tree").addEventListener("click", () => setTab("tree"));
document.getElementById("tab-dp").addEventListener("click", () => setTab("dp"));

async function poll() {
  let data;
  try {
    const r = await fetch("/data", { cache: "no-store" });
    data = await r.json();
  } catch (e) { return; }
  if (!data.queries || !data.queries.length) return;
  lastData = data;
  if (tab === "tree") renderTree(data); else renderDp(data);
}
setTab(tab);
poll();
setInterval(poll, 1000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    log_path = None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/data":
            queries, err = get_queries(self.log_path)
            body = json.dumps({"error": err} if err else {"queries": queries})
            self._send(200, "application/json", body)
        elif url.path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", PAGE)
        else:
            self._send(404, "text/plain", "not found")

    def _send(self, code, ctype, body):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass                                # keep the terminal quiet


def main():
    ap = argparse.ArgumentParser(description="Live view of [OPT]/[TREE] optimizer logs")
    ap.add_argument("--log", default=os.path.expanduser("~/pg.log"))
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--dump", action="store_true",
                    help="print the parsed steps of the latest query and exit")
    args = ap.parse_args()

    if args.dump:
        queries, err = get_queries(args.log)
        print(json.dumps(err if err else queries[-1:], indent=2))
        return

    Handler.log_path = args.log
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("Reading %s" % args.log)
    print("Open http://localhost:%d in your browser (Ctrl+C to stop)" % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
