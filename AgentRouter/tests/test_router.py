import datetime as dt
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('usage', Path(__file__).resolve().parents[1] / 'backend/claude_usage.py')
u = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(u)

class RouterTests(unittest.TestCase):
    def test_detection_and_codex_usage(self):
        with tempfile.TemporaryDirectory() as root:
            claude=Path(root)/'claude'; claude.mkdir()
            codex=Path(root)/'codex'; codex.mkdir()
            now=time.time()-10
            ts=dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat()
            def event(kind,payload,offset=0):
                t=dt.datetime.fromtimestamp(now+offset,dt.timezone.utc).isoformat()
                return {'timestamp':t,'type':kind,'payload':payload}
            rl={'primary':{'used_percent':50,'window_minutes':300,'resets_at':int(time.time()+1200)},
                'secondary':{'used_percent':30,'window_minutes':10080,'resets_at':int(time.time()+86400)}}
            records=[event('session_meta',{'cwd':'/tmp/proj'}),event('turn_context',{'model':'gpt-5.1','cwd':'/tmp/proj'}),
                     event('event_msg',{'type':'task_started'}),
                     event('token_usage_record',{'response_id':'r1','usage':{'input_tokens':100,'cached_input_tokens':40,'output_tokens':20}}),
                     event('token_usage_record',{'response_id':'r1','usage':{'input_tokens':100,'cached_input_tokens':40,'output_tokens':20}}),
                     event('event_msg',{'type':'token_count','rate_limits':rl}),event('event_msg',{'type':'task_complete'},2)]
            (codex/"rollout-test.jsonl").write_text("".join(json.dumps(r)+chr(10) for r in records))
            args=['--projects-dir',str(claude),'--codex-dir',str(codex),'--cache-dir',str(Path(root)/'cache')]
            with patch.object(u.shutil, "which", side_effect=lambda n: n if n == "codex" else None):
                with redirect_stdout(io.StringIO()) as out: u.main(args)
            snap=json.loads(out.getvalue())
            self.assertEqual(snap['detected'],['codex'])
            self.assertEqual(snap['providers']['codex']['today']['tokens']['total'],120)
            self.assertEqual(snap['providers']['codex']['today']['tokens']['cache_read'],40)
            self.assertEqual(snap['recommendation']['provider'],'codex')
            self.assertTrue(snap['providers']['codex']['limit']['available'])
            self.assertEqual(snap['providers']['codex']['limit']['used_percent'],50)
            self.assertEqual(snap['now']['provider'],'codex')
    def test_no_fabricated_comparison(self):
        p={'claude':{'detected':True,'limit':{'available':False}},
           'codex':{'detected':True,'limit':{'available':True,'used_percent':90}}}
        self.assertIsNone(u.recommend(p)['provider'])
        p['claude']['limit']={'available':True,'used_percent':95}
        self.assertEqual(u.recommend(p)['provider'],'codex')
        p['claude']['limit']['used_percent']=20
        self.assertEqual(u.recommend(p)['provider'],'claude')
    def test_stale_and_expired(self):
        now=time.time()
        s={'limits':{'ts':now-1000,'primary':{'used_percent':20,'resets_at':now+100}}}
        self.assertFalse(u.public_limit(s,now)['available'])
        s['limits']['ts']=now
        s['limits']['primary']['resets_at']=now-1
        self.assertFalse(u.public_limit(s,now)['available'])

if __name__ == '__main__': unittest.main()
