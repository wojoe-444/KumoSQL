"""Settings > Solver lists the differs and missing crosswalk records apart from the equal declarations.

Runs the shipped ``settings.js`` under node against a small fake DOM and a fake backend (as
``test_settings_compare_render.py`` does); skips without node. The backend records what each Remove button posts.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SETTINGS = Path(__file__).resolve().parent.parent / "src" / "kumosql" / "static" / "settings.js"

EQUAL = {"left": "old.orders", "right": "mart.orders", "columns": [["amt", "amount"]], "whole": False, "status": "equal",
         "explanation": None, "evidence": None, "verified_at": None, "label": "old.orders ≡ mart.orders (amt = amount)"}
DIFFERS = {"left": "old.orders", "right": "mart.orders", "columns": [["ts", "ts_est"]], "whole": False, "status": "differs",
           "explanation": "timezone_utc_vs_est", "evidence": "SELECT a.ts, b.ts_est FROM old.orders a JOIN mart.orders b USING (id)",
           "verified_at": "2026-11-20", "label": "old.orders differs from mart.orders (ts vs ts_est) [timezone_utc_vs_est]"}
MISSING = {"left": "old.weekly", "right": None, "columns": [], "whole": False, "status": "missing", "explanation": "retired",
           "evidence": None, "verified_at": None, "label": "old.weekly has no counterpart"}

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.listeners = {}; this._text = ""; this.className = ""; this.value = ""; this.checked = false; this.dataset = {}; }
  append(...kids) { for (const kid of kids) this.children.push(typeof kid === "string" ? Object.assign(new Node("#text"), { _text: kid }) : kid); }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  setAttribute(key, value) { this.attrs[key] = value; }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((kid) => kid.textContent).join(" "); }
  all() { return [this, ...this.children.flatMap((kid) => kid.all())]; }
}

const saved = JSON.parse(process.argv[3]);
const posted = [];
const replies = {
  "GET /api/prover": { enabled: true, timeout_ms: 1000, bounded_rows: 0, available: true, tables: 0, constrained: 0 },
  "GET /api/equivalences": saved,
  "POST /api/equivalences/remove": { removed: true },
};
const document = {
  createElement: (tag) => new Node(tag), createElementNS: (_, tag) => new Node(tag),
  addEventListener() {}, getElementById: () => null, documentElement: new Node("html"), body: new Node("body"),
};
const sandbox = {
  document, console, location: {}, localStorage: { getItem: () => null, setItem() {} }, setTimeout, clearTimeout,
  fetch: async (url, options = {}) => {
    const key = `${options.method || "GET"} ${url}`;
    if (options.method === "POST") posted.push({ url, body: JSON.parse(options.body) });
    const reply = replies[key];
    return { ok: Boolean(reply), json: async () => reply || { error: "no reply" } };
  },
};
sandbox.window = sandbox;
let source = fs.readFileSync(process.argv[2], "utf8");
source = source.replace(/\}\)\(\);\s*$/, "window.__renderSolver = renderSolver;\n})();");
vm.runInNewContext(source, sandbox);

(async () => {
  const body = new Node("div");
  await sandbox.__renderSolver(body);
  await new Promise((resolve) => setTimeout(resolve, 20));  // refresh() is not awaited by renderSolver
  const lists = body.all().filter((node) => node.className === "sp-list");
  const rows = (list) => list.children.filter((node) => node.className === "sp-row");
  const headings = body.all().filter((node) => node.tag === "h4").map((node) => node.textContent.trim());
  const [equal, records] = [lists[0], lists[lists.length - 1]];
  const out = {
    headings,
    equal: rows(equal).map((row) => row.children[0].textContent.trim()),
    records: rows(records).map((row) => row.all().filter((n) => n.className === "sp-row-label").map((n) => n.textContent.trim())[0]),
    hints: rows(records).map((row) => row.all().filter((n) => n.className === "sp-row-hint").map((n) => n.textContent.trim())),
    evidence: rows(records).map((row) => row.all().filter((n) => n.tag === "pre").map((n) => n.textContent.trim())),
    recordsHint: body.all().filter((node) => node.className === "sp-row-hint" && /Proofs never use|None saved/.test(node.textContent)).map((node) => node.textContent.trim()),
  };
  const removeOf = (row) => row.all().find((node) => node.tag === "button" && node.textContent.trim() === "Remove");
  if (rows(records).length) {
    await Promise.all(removeOf(rows(records)[0]).listeners.click.map((fn) => fn()));
  }
  if (rows(equal).length) {
    await Promise.all(removeOf(rows(equal)[0]).listeners.click.map((fn) => fn()));
  }
  out.posted = posted;
  console.log(JSON.stringify(out));
})();
"""


def render(tmp_path, saved):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS)
    run = subprocess.run(["node", str(harness), str(SETTINGS), json.dumps(saved)], capture_output=True, text=True,
                         timeout=60, encoding="utf-8")
    assert run.returncode == 0, run.stderr[-800:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_records_are_listed_apart_with_their_explanation_evidence_and_date(tmp_path):
    shown = render(tmp_path, {"equivalences": [EQUAL], "crosswalk": [DIFFERS, MISSING]})
    headings = shown["headings"]
    assert headings.index("Crosswalk records") == headings.index("Equivalent columns") + 1  # right below the declarations
    assert shown["equal"] == ["old.orders ≡ mart.orders (amt = amount)"]
    assert shown["records"] == ["Differs: " + DIFFERS["label"], "Missing: old.weekly has no counterpart"]
    assert shown["hints"] == [["verified 2026-11-20"], ["explained by retired"]]
    assert shown["evidence"] == [[DIFFERS["evidence"]], []]
    assert shown["recordsHint"] and shown["recordsHint"][0].startswith("Proofs never use these")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_each_remove_button_posts_exactly_its_own_entry(tmp_path):
    shown = render(tmp_path, {"equivalences": [EQUAL], "crosswalk": [DIFFERS, MISSING]})
    assert shown["posted"] == [
        {"url": "/api/equivalences/remove", "body": {"entry": DIFFERS}},
        {"url": "/api/equivalences/remove", "body": {"entry": EQUAL}},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_no_records_says_how_to_add_one_and_an_older_server_without_the_list_still_renders(tmp_path):
    none = render(tmp_path, {"equivalences": [], "crosswalk": []})
    assert none["records"] == [] and none["recordsHint"][0].startswith("None saved")
    older = render(tmp_path, {"equivalences": [EQUAL]})  # a server from before the crosswalk list
    assert older["equal"] and older["records"] == []
