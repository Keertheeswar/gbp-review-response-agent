"""Build eval/dashboard.html: unit tests + lint + golden-set evaluation(s) on one page (stdlib only).

    python scripts/dashboard.py --title "Review Intelligence Agent" --report eval/report.json [--report eval/semeval/report.json]

Runs pytest (JUnit XML) and ruff itself, so the page always reflects the current code.
"""

from __future__ import annotations

import argparse
import html
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = """body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:1100px;color:#1f2937;background:#f8fafc}
h1{margin-bottom:.2rem}h2{margin-top:2rem;border-bottom:1px solid #e5e7eb;padding-bottom:.3rem}
.cards{display:flex;flex-wrap:wrap;gap:1rem}.card{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:1rem 1.2rem;min-width:150px}
.card b{display:block;font-size:1.6rem}.ok{color:#15803d}.bad{color:#b91c1c}.muted{color:#6b7280;font-size:.9rem}
table{border-collapse:collapse;width:100%;background:#fff;font-size:.92rem}th,td{border:1px solid #e5e7eb;padding:.35rem .6rem;text-align:left;vertical-align:top}th{background:#f1f5f9}
details{margin:.6rem 0}"""


def run_tests() -> tuple[list[tuple[str, str, str]], str]:
    """Return (cases, summary line). Each case: (name, status, message)."""
    junit = ROOT / "eval" / "pytest.xml"
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", f"--junitxml={junit}"], cwd=ROOT, capture_output=True, text=True)
    cases = []
    for case in ET.parse(junit).getroot().iter("testcase"):
        failure = case.find("failure") if case.find("failure") is not None else case.find("error")
        skipped = case.find("skipped")
        status = "failed" if failure is not None else "skipped" if skipped is not None else "passed"
        cases.append((f"{case.get('classname', '')}::{case.get('name', '')}", status, (failure.get("message", "") if failure is not None else "")[:300]))
    return cases, proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else proc.stderr.strip()[-300:]


def run_lint() -> tuple[bool, str]:
    proc = subprocess.run([sys.executable, "-m", "ruff", "check", "."], cwd=ROOT, capture_output=True, text=True)
    return proc.returncode == 0, (proc.stdout or proc.stderr).strip()


def card(label: str, value: object, good: bool | None = None) -> str:
    cls = "" if good is None else " ok" if good else " bad"
    shown = f"{value:.1%}" if isinstance(value, float) else html.escape(str(value))
    return f'<div class="card"><span class="muted">{html.escape(label)}</span><b class="{cls.strip()}">{shown}</b></div>'


def eval_section(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    metrics = data.get("metrics", {})
    cards = "".join(card(k.replace("_", " "), v, (v >= 0.8) if isinstance(v, float) else None) for k, v in metrics.items())
    rows = data.get("rows", [])
    keys = list(dict.fromkeys(k for row in rows for k in row))  # union of keys, first-seen order (rows may differ)
    table = "<tr>" + "".join(f"<th>{html.escape(k.replace('_', ' '))}</th>" for k in keys) + "</tr>"
    for row in rows:
        table += "<tr>" + "".join(f"<td>{html.escape(_cell(row.get(k, '')))}</td>" for k in keys) + "</tr>"
    misses = "".join(f"<li>{html.escape(m)}</li>" for m in data.get("misses", []))
    return (f"<h2>Golden-set evaluation: <code>{html.escape(str(path.relative_to(ROOT)))}</code></h2>"
            f'<p class="muted">Scored {html.escape(str(data.get("source", "")))}</p><div class="cards">{cards}</div>'
            f"<details open><summary>Per review</summary><table>{table}</table></details>"
            f"<details><summary>Misses ({len(data.get('misses', []))})</summary><ul>{misses or '<li>none</li>'}</ul></details>")


def _cell(value: object) -> str:
    return "; ".join(map(str, value)) if isinstance(value, list) else "" if value is None else str(value)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default=ROOT.name)
    parser.add_argument("--report", action="append", type=Path, default=[], help="eval report.json (repeatable)")
    parser.add_argument("--out", type=Path, default=ROOT / "eval" / "dashboard.html")
    args = parser.parse_args()

    cases, summary = run_tests()
    lint_ok, lint_text = run_lint()
    passed = sum(1 for _, s, _ in cases if s == "passed")
    failed = sum(1 for _, s, _ in cases if s == "failed")
    test_rows = "".join(f'<tr><td>{html.escape(n)}</td><td class="{"ok" if s == "passed" else "bad"}">{s}</td><td>{html.escape(m)}</td></tr>' for n, s, m in cases)
    parts = [
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(args.title)} — quality dashboard</title><style>{CSS}</style></head><body>",
        f"<h1>{html.escape(args.title)} — quality dashboard</h1><p class='muted'>Generated {datetime.now():%Y-%m-%d %H:%M} by scripts/dashboard.py</p>",
        "<h2>Unit tests and lint</h2><div class='cards'>",
        card("tests passed", passed, failed == 0), card("tests failed", failed, failed == 0), card("ruff lint", "clean" if lint_ok else "issues", lint_ok),
        f"</div><p class='muted'>{html.escape(summary)}</p>",
        f"<details><summary>All test cases ({len(cases)})</summary><table><tr><th>Test</th><th>Result</th><th>Message</th></tr>{test_rows}</table></details>",
        "" if lint_ok else f"<pre>{html.escape(lint_text)}</pre>",
    ]
    parts += [eval_section(ROOT / p if not p.is_absolute() else p) for p in args.report if (ROOT / p if not p.is_absolute() else p).exists()]
    parts.append("</body></html>")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(parts), encoding="utf-8")
    print(f"tests {passed} passed / {failed} failed; lint {'clean' if lint_ok else 'issues'}; dashboard -> {args.out}")


if __name__ == "__main__":
    main()
