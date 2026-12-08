"""Generate a dependency-free HTML viewer for a desktop-agent JSONL trace.

Usage:
    python -m desktop_agent.trace_viewer path/to/run.jsonl
    python -m desktop_agent.trace_viewer path/to/run.jsonl --open
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional


def _load_events(trace_path: Path) -> List[Dict[str, Any]]:
    events = []
    with trace_path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                events.append(
                    {
                        "sequence": line_number,
                        "phase": "TRACE",
                        "event": "invalid_jsonl_line",
                        "data": {"line": line.rstrip()},
                    }
                )
    return events


def _find_screenshot_path(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "screenshot_path" and isinstance(nested, str):
                return nested
            found = _find_screenshot_path(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_screenshot_path(nested)
            if found:
                return found
    return None


def _attach_screenshot(event: Dict[str, Any]) -> None:
    path = _find_screenshot_path(event.get("data", {}))
    if not path or not os.path.isfile(path):
        return
    try:
        mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        encoded = base64.b64encode(Path(path).read_bytes()).decode("ascii")
        event.setdefault("data", {})["screenshot_data_uri"] = (
            f"data:{mime_type};base64,{encoded}"
        )
    except OSError:
        return


def build_html(events: List[Dict[str, Any]], title: str = "Desktop Agent Trace") -> str:
    """Return a self-contained HTML trace viewer."""
    for event in events:
        _attach_screenshot(event)
    payload = json.dumps(events, ensure_ascii=False).replace("<", "\\u003c")
    safe_title = html.escape(title)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
:root {{ color-scheme: dark; --bg:#0f172a; --panel:#111827; --muted:#94a3b8; --text:#e5e7eb; --accent:#38bdf8; --ok:#34d399; --bad:#fb7185; }}
* {{ box-sizing:border-box; }} body {{ margin:0; font-family:Inter,Segoe UI,Arial,sans-serif; background:var(--bg); color:var(--text); }}
header {{ position:sticky; top:0; z-index:2; padding:20px 28px; background:rgba(15,23,42,.96); border-bottom:1px solid #243044; }}
h1 {{ margin:0 0 10px; font-size:22px; }} .summary {{ color:var(--muted); font-size:13px; }}
main {{ max-width:1100px; margin:0 auto; padding:24px 18px 60px; }}
.toolbar {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:18px; }} button {{ border:1px solid #334155; border-radius:8px; background:#1e293b; color:var(--text); padding:8px 12px; cursor:pointer; }} button.active {{ border-color:var(--accent); color:var(--accent); }}
.event {{ display:grid; grid-template-columns:145px 1fr; gap:16px; margin:0 0 12px; }} .time {{ color:var(--muted); font-size:12px; padding-top:15px; text-align:right; }}
.card {{ background:var(--panel); border:1px solid #253248; border-left:4px solid var(--accent); border-radius:10px; padding:14px 16px; }}
.card.tool_call_completed {{ border-left-color:var(--ok); }} .card.tool_call_failed, .card.error {{ border-left-color:var(--bad); }}
.heading {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; }} .phase {{ color:var(--accent); font-size:11px; letter-spacing:.08em; font-weight:700; }} .name {{ font-weight:700; }}
pre {{ white-space:pre-wrap; overflow:auto; margin:12px 0 0; padding:12px; background:#0b1220; border-radius:7px; color:#cbd5e1; font-size:12px; }}
img {{ display:block; max-width:100%; max-height:500px; margin-top:12px; border-radius:7px; border:1px solid #334155; }} .hidden {{ display:none; }}
</style>
</head>
<body>
<header><h1>{safe_title}</h1><div class="summary" id="summary"></div></header>
<main><div class="toolbar" id="filters"></div><section id="timeline"></section></main>
<script>
const events = {payload};
const phases = ['ALL', ...new Set(events.map(e => e.phase || 'UNKNOWN'))];
const filters = document.getElementById('filters');
const timeline = document.getElementById('timeline');
let selected = 'ALL';
function renderFilters() {{
  filters.innerHTML = '';
  phases.forEach(phase => {{
    const button = document.createElement('button'); button.textContent = phase; button.className = phase === selected ? 'active' : '';
    button.onclick = () => {{ selected = phase; renderFilters(); renderTimeline(); }}; filters.appendChild(button);
  }});
}}
function renderTimeline() {{
  timeline.innerHTML = '';
  events.filter(e => selected === 'ALL' || e.phase === selected).forEach(event => {{
    const wrapper = document.createElement('article'); wrapper.className = 'event';
    const time = document.createElement('div'); time.className = 'time'; time.textContent = event.timestamp || '';
    const card = document.createElement('div'); card.className = 'card ' + (event.event || '');
    const heading = document.createElement('div'); heading.className = 'heading';
    const phase = document.createElement('span'); phase.className = 'phase'; phase.textContent = event.phase || 'UNKNOWN';
    const name = document.createElement('span'); name.className = 'name'; name.textContent = event.event || 'event';
    heading.append(phase, name); card.appendChild(heading);
    const data = {{...(event.data || {{}})}}; const screenshot = data.screenshot_data_uri; delete data.screenshot_data_uri;
    const details = document.createElement('pre'); details.textContent = JSON.stringify(data, null, 2); card.appendChild(details);
    if (screenshot) {{ const image = document.createElement('img'); image.src = screenshot; image.alt = 'Desktop screenshot'; card.appendChild(image); }}
    wrapper.append(time, card); timeline.appendChild(wrapper);
  }});
}}
document.getElementById('summary').textContent = `${{events.length}} events · run ${{events[0]?.run_id || 'unknown'}}`;
renderFilters(); renderTimeline();
</script>
</body></html>"""


def write_html(trace_path: str, output_path: Optional[str] = None) -> Path:
    """Render a JSONL trace into a self-contained HTML file."""
    source = Path(trace_path).resolve()
    destination = Path(output_path).resolve() if output_path else source.with_suffix(".html")
    destination.write_text(
        build_html(_load_events(source), title=f"Desktop Agent Trace · {source.name}"),
        encoding="utf-8",
    )
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace_path", help="Path to a desktop-agent .jsonl trace")
    parser.add_argument("--output", help="Optional output HTML path")
    parser.add_argument("--open", action="store_true", help="Open the generated HTML")
    args = parser.parse_args()
    output_path = write_html(args.trace_path, args.output)
    print(output_path)
    if args.open:
        webbrowser.open(output_path.as_uri())


if __name__ == "__main__":
    main()
