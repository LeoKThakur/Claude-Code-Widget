#!/usr/bin/env python3
"""Choose a CLI using fresh quota readings; execute only with explicit --execute."""
import argparse
import shutil
import subprocess
import sys
from app import snapshot


def command_for(provider, task):
    if provider == 'claude':
        return ['claude', '-p', task]
    if provider == 'codex':
        return ['codex', 'exec', task]
    raise ValueError('No provider can be selected')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('task', help='task to route; never printed in the dashboard')
    ap.add_argument('--execute', action='store_true', help='actually run the selected CLI in the current directory')
    args = ap.parse_args(argv)
    r = snapshot()['recommendation']
    if r['provider'] is None:
        print('No safe automatic choice: '+r['reason'], file=sys.stderr)
        return 2
    selected = r['provider']
    print('Selected '+selected+' ('+r['reason']+')', flush=True)
    if not args.execute:
        print('Preview only; pass --execute to run the task.', flush=True)
        return 0
    cmd = command_for(selected, args.task)
    if not shutil.which(cmd[0]):
        print('Selected CLI not found in PATH: '+cmd[0], file=sys.stderr)
        return 3
    return subprocess.run(cmd, check=False).returncode

if __name__ == '__main__': sys.exit(main())
