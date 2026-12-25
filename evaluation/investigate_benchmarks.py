"""Read existing benchmark evidence and render an investigation appendix."""
import collections
import json
from pathlib import Path
from datetime import datetime

base = Path(__file__).resolve().parents[1]
def read(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}

def events(path):
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out

fixtures = {}
for p in (base/'data/benchmark_runs').glob('*/_run.json'):
    fixtures[p.parent.name] = read(p)
groups = collections.defaultdict(list)
for p in (base/'data/main-runs').glob('*/result.json'):
    r = read(p)
    obj = r.get('objective', '') or ''
    matches = [v for k,v in fixtures.items() if k in obj]
    if matches:
        groups[matches[0]['id']].append((p, r))
    else:
        for tid, title in [('T01','18 packs with 24 labels'),('T03','125 × 48'),('T03','125 * 48')]:
            if title in obj:
                groups[tid].append((p,r)); break

incomplete = collections.defaultdict(list)
for p in (base/'data/main-runs').glob('*/trace.jsonl'):
    if (p.parent/'result.json').is_file():
        continue
    head = events(p)[:3]
    objective = next((e.get('data', {}).get('content', '') for e in head if e.get('event') == 'message_received'), '')
    for run_id, fixture in fixtures.items():
        if run_id in objective:
            incomplete[fixture['id']].append(p)
            break

def stamp(e):
    try:
        return datetime.fromisoformat(e['timestamp'])
    except (KeyError, ValueError):
        return None

def compact(obj, limit=1600):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s[:limit] + (' … [see trace]' if len(s)>limit else '')

lines = ['# Atlas benchmark investigation', '', 'Evidence from existing local results and traces. No benchmark was rerun. Matching uses the fixture run ID in the objective, with explicit text matching for the two tasks without paths. Unmatched sessions may exist. Timing is the span of recorded events, including any idle time. Trace content is truncated in excerpts. Raw paths identify the original records.', '', '## Task evidence', '']
for n in range(1,21):
    tid = f'T{n:02}'
    runs = sorted(groups[tid], key=lambda x:x[0].stat().st_mtime, reverse=True)
    lines.extend([f'### {tid}', ''])
    if not runs:
        traces = incomplete[tid]
        lines.extend(['No matched completed result found.', ''])
        for trace in traces:
            lines.append(f'- Incomplete trace `{trace.relative_to(base)}`')
        lines.append('')
        continue
    for p,r in runs:
        ev = events(p.parent/'trace.jsonl')
        times = [stamp(e) for e in ev if stamp(e)]
        duration = (max(times)-min(times)).total_seconds() if times else None
        counts = collections.Counter((e.get('phase'),e.get('event')) for e in ev)
        usage = collections.Counter()
        worker_paths = set()
        for e in ev:
            d=e.get('data') or {}
            if e.get('event') == 'response_received':
                for k,v in (d.get('usage') or {}).items():
                    if isinstance(v,(int,float)): usage[k]+=v
            if d.get('trace_path') and e.get('phase') == 'WORKER': worker_paths.add(d['trace_path'])
        lines.extend([f'#### {p.parent.name}', '', f'- Result `{p.relative_to(base)}`', f'- Status {r.get("status")} with {r.get("steps_completed")}/{r.get("steps_total")} steps, {r.get("steps_failed")} failed.', f'- Trace span {duration} seconds. Main LLM requests {counts[("LLM","request_started")]}. Main usage fields {compact(dict(usage))}.', f'- Errors {compact(r.get("errors"))}', f'- Objective {r.get("objective")}', f'- Answer {compact(r.get("answer"))}', f'- Outcome {compact(r.get("outcome"))}', f'- Event counts {compact({str(k):v for k,v in counts.items()},6000)}', ''])
        lines.extend(['Planning, evaluation, recovery and dispatch events', ''])
        for e in ev:
            if e.get('phase') in ('PLANNING','EVALUATION','SCHEDULER','REPLAN','HITL') and e.get('event') not in ('request_started','response_received'):
                lines.append(f'- {e.get("timestamp")} {e.get("phase")}/{e.get("event")} `{compact(e.get("data"))}`')
        lines.extend(['', 'Worker traces', ''])
        for wp in sorted(worker_paths):
            path=Path(wp)
            we=events(path) if path.is_file() else []
            wc=collections.Counter((e.get('phase'),e.get('event')) for e in we)
            wu=collections.Counter()
            for e in we:
                if e.get('event')=='response_received':
                    for k,v in ((e.get('data') or {}).get('usage') or {}).items():
                        if isinstance(v,(int,float)): wu[k]+=v
            lines.append(f'- `{wp}` with {len(we)} events, {wc[("LLM","request_started")]} LLM requests, usage `{compact(dict(wu))}`')
            for e in we:
                d=e.get('data') or {}
                if (e.get('phase')=='TOOL' and d.get('success') is False) or 'error' in str(e.get('event','')).lower():
                    lines.append(f'  - {e.get("timestamp")} {e.get("event")} `{compact(d)}`')
        lines.append('')

for tid, runs in sorted(groups.items()):
    for p,r in runs:
        ev=events(p.parent/'trace.jsonl')
        ts=[stamp(e) for e in ev if stamp(e)]
        c=collections.Counter(e.get('event') for e in ev)
        print(tid, p.parent.name[:8], r.get('status'), str(round((max(ts)-min(ts)).total_seconds(),1)) if ts else '?', 'calls', c['request_started'], 'replans', c['replanned'], 'rejects', c['objective_rejected'], 'errors',str(r.get('errors'))[:120])
dest=base/'developer_files/docs/atlas_20_investigation_evidence.md'
dest.write_text('\n'.join(lines), encoding='utf-8')
print('Matched', {k:len(v) for k,v in sorted(groups.items())}, 'report', dest)
