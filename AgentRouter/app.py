#!/usr/bin/env python3
"""Local-only Claude/Codex usage dashboard and conservative task picker."""
import argparse
import html
import importlib.util
import json
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('usage', ROOT / 'backend/claude_usage.py')
usage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(usage)
LIMIT_FILE = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'agent-usage-router' / 'limits.json'


def manual_limits(now):
    try:
        data = json.loads(LIMIT_FILE.read_text())
    except (OSError, ValueError):
        return {}
    result = {}
    for name in ('claude', 'codex'):
        reading = data.get(name, {})
        ts, reset, used = reading.get('observed_at'), reading.get('resets_at'), reading.get('used_percent')
        if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (ts, reset, used)) and 0 <= used <= 100 and ts <= now + 60 and now-ts <= 900 and reset > now:
            result[name] = {'available': True, 'source': 'manual', 'observed_at': ts,
                            'used_percent': used, 'windows': {'manual': {'used_percent': used,
                            'remaining_percent': round(100-used, 1), 'resets_at': reset}}}
    return result


def snapshot():
    # Collectors update their own local state and emit stdout. Never pass user tasks to a shell.
    import contextlib, io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        usage.main(['--cache-dir', str(Path(os.environ.get('XDG_CACHE_HOME', str(Path.home() / '.cache'))) / 'agent-usage-router')])
    snap = json.loads(out.getvalue())
    for name, reading in manual_limits(time.time()).items():
        if not snap['providers'][name]['limit'].get('available'):
            snap['providers'][name]['limit'] = reading
    snap['recommendation'] = usage.recommend(snap['providers'])
    return snap


def render(s, csrf):
    def esc(v): return html.escape(str(v), quote=True)
    cards = []
    for name in ('claude', 'codex'):
        p = s['providers'][name]; limit = p['limit']; t = p['today']['tokens']
        state = 'Detected' if p['detected'] else 'Not detected'
        quota = (str(round(limit['used_percent'], 1)) + '% used · ' +
                 str(round(100-limit['used_percent'], 1)) + '% remaining') if limit.get('available') else 'Quota unknown'
        source = limit.get('source', 'local transcript' if limit.get('available') else limit.get('reason', ''))
        cards.append(f'<article><header><span class="dot {name}"></span><h2>{esc(name.title())}</h2><small>{state}</small></header>'
                     f'<div class="big">{esc(quota)}</div><p>{esc(source)}</p>'
                     f'<div class="stats"><span>{t["output"]:,}<small>output tokens today</small></span>'
                     f'<span>{t["total"]:,}<small>all tokens incl. cache</small></span></div>'
                     f'<p class="activity">{esc(p["now"].get("status", "idle"))} · {esc(p["now"].get("project") or "No current project")}</p></article>')
    rec = s['recommendation']; pick = rec['provider'] or 'No safe pick yet'
    detected = ', '.join(s['detected']) or 'none'
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent Router</title><style>
:root{{color-scheme:dark;font-family:system-ui,sans-serif;background:#181919;color:#f5f0e9}}
*{{box-sizing:border-box}}body{{max-width:980px;margin:5vh auto;padding:0 22px}}h1{{font-size:32px;margin-bottom:5px}}
.lede,small,p{{color:#aca8a2}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px;margin:26px 0}}
article,.decision,.setting{{background:#262321;border:1px solid #413b36;border-radius:22px;padding:22px;box-shadow:0 14px 45px #0003}}
header{{display:flex;gap:12px;align-items:center}}header h2{{margin:0;flex:1}}.dot{{width:12px;height:12px;border-radius:50%}}.claude{{background:#de8b64}}.codex{{background:#79c3ab}}
.big{{font-size:23px;font-weight:750;margin-top:23px}}.stats{{display:flex;gap:30px;margin-top:22px}}.stats span{{font-size:19px;font-weight:650}}.stats small{{display:block;font-size:12px;font-weight:400}}
.activity{{margin-bottom:0;border-top:1px solid #48413c;padding-top:16px}}.decision{{border-color:#7b6955}}.decision strong{{font-size:26px;color:#edb389}}.setting{{margin-top:18px}}
input,select,button{{font:inherit;background:#37312d;color:#faf5ee;border:1px solid #6a5b50;border-radius:9px;padding:9px;margin:5px}}button{{background:#bf7652;cursor:pointer;border:0}}
label{{display:inline-block;margin:6px}}.notice{{font-size:13px;line-height:1.5}}code{{color:#edb389}}
</style><body><h1>Agent Router</h1><div class="lede">Local Claude Code + Codex activity · detected: {esc(detected)}</div>
<div class="grid">{''.join(cards)}</div><section class="decision"><small>TASK PICK</small><div><strong>{esc(pick.title())}</strong></div><p>{esc(rec['reason'])}</p><small>Only chooses from fresh comparable quota readings. This dashboard does not launch either CLI.</small></section>
<section class="setting"><h2>Enter a quota reading</h2><p class="notice">If your CLI shows usage and reset time, enter them here. Manual readings expire after 15 minutes or their reset time. Do not estimate a percentage from token totals.</p>
<form action="/limit" method="post"><input type="hidden" name="csrf" value="{esc(csrf)}"><label>Agent <select name="agent"><option>claude</option><option>codex</option></select></label>
<label>Used % <input type="number" name="used" min="0" max="100" step="0.1" required></label>
<label>Reset (local time) <input type="datetime-local" name="reset" required></label><button>Save reading</button></form></section>
<p class="notice">Refreshes every 15 seconds. Local-only server; no transcript text or credentials are sent over the network. Tokens from the two CLIs are shown separately because their accounting differs.</p>
<script>setTimeout(()=>location.reload(),15000)</script></body></html>'''.encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/':
            self.send_error(404); return
        try:
            body = render(snapshot(), self.server.csrf)
        except Exception as exc:
            self.send_error(500, str(exc)); return
        self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Cache-Control','no-store'); self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'self'")
        self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        if self.path != '/limit' or int(self.headers.get('Content-Length','0')) > 4096:
            self.send_error(400); return
        origin = self.headers.get('Origin','')
        if origin and origin != 'http://127.0.0.1:'+str(self.server.server_port):
            self.send_error(403); return
        f = parse_qs(self.rfile.read(int(self.headers.get('Content-Length','0'))).decode())
        if f.get('csrf',[''])[0] != self.server.csrf:
            self.send_error(403); return
        try:
            name=f['agent'][0]; used=float(f['used'][0]); reset=__import__('datetime').datetime.fromisoformat(f['reset'][0]).timestamp()
            if name not in ('claude','codex') or not 0 <= used <= 100 or reset <= time.time() or reset > time.time()+8*86400:
                raise ValueError('invalid limit')
        except (KeyError,ValueError,IndexError):
            self.send_error(400); return
        try:
            data=json.loads(LIMIT_FILE.read_text())
        except (OSError,ValueError):
            data={}
        data[name]={'used_percent':used,'resets_at':reset,'observed_at':time.time()}
        usage.atomic_write(str(LIMIT_FILE),json.dumps(data))
        self.send_response(303); self.send_header('Location','/'); self.end_headers()
    def log_message(self, format, *args):
        pass


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port',type=int,default=8765)
    args=ap.parse_args()
    server=ThreadingHTTPServer(('127.0.0.1',args.port), Handler)
    server.csrf=secrets.token_urlsafe(24)
    print('Agent Router at http://127.0.0.1:'+str(server.server_port),flush=True)
    server.serve_forever()

if __name__=='__main__': main()
