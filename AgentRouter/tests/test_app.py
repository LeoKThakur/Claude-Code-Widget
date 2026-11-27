import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('app', Path(__file__).resolve().parents[1] / 'app.py')
a = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(a)

class DashboardTests(unittest.TestCase):
    def test_manual_expiry_and_comparison(self):
        now=time.time()
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'limits.json'
            path.write_text(json.dumps({'claude':{'observed_at':now,'used_percent':75,'resets_at':now+3600},
                                        'codex':{'observed_at':now-901,'used_percent':10,'resets_at':now+3600}}))
            with patch.object(a,'LIMIT_FILE',path):
                r=a.manual_limits(now)
                self.assertEqual(r['claude']['used_percent'],75)
                self.assertNotIn('codex',r)
                self.assertEqual(r['claude']['source'],'manual')
    def test_render_escapes_local_content(self):
        zero={'output':0,'total':0}
        p={'detected':True,'limit':{'available':False,'reason':'unknown'},'today':{'tokens':zero},
           'now':{'status':'idle','project':'<script>alert(1)</script>'}}
        body=a.render({'providers':{'claude':p,'codex':p},'detected':['claude','codex'],
                       'recommendation':{'provider':None,'reason':'unknown'}},'csrf-token').decode()
        self.assertNotIn('<script>alert(1)</script>',body)
        self.assertIn('&lt;script&gt;',body)
        self.assertIn('csrf-token',body)

if __name__=='__main__': unittest.main()
