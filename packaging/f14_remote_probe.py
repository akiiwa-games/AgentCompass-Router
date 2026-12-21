"""F14: run the wheel's remote delivery, workspace and collection code. No remote or live bridge is used."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

scripts = Path(sys.argv[1])
sys.path[:0] = [str(scripts), str(scripts.parents[1] / 'dot-subagent' / 'scripts')]

import gemini_task  # noqa: E402
import host_placement  # noqa: E402
import roll  # noqa: E402
import route_judge  # noqa: E402
import run_dot_task  # noqa: E402
import transfer_repo  # noqa: E402
import usage_collector  # noqa: E402
import workspace_transfer  # noqa: E402


# A command-line fixture, invoked as a child by the installed Gemini adapter. Record actual argv and headless state.
TOOL = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path('calls').open('a', encoding='utf-8') as stream:
    print(json.dumps([args, os.environ.get('GEMINI_WEB_HEADLESS')]), file=stream)
running = Path('running')
if args[0] == 'run':
    out = Path(args[args.index('--out') + 1])
    out.mkdir()
    (out / 'response.md').write_bytes(b'first\r\nsecond\r\n')
    answer = {'status': 'completed', 'final': True, 'send_started': True, 'submitted': True}
    (out / 'state.json').write_text(json.dumps(answer), encoding='utf-8')
elif args[0] == 'accounts':
    answer = {'accounts': ['fixture']}
elif args[0] == 'status':
    runs = Path.cwd() / 'runs'
    runs.mkdir(exist_ok=True)
    answer = {'status': 'ok', 'runs': str(runs), 'bridge': {'running': running.exists(), 'headless': True}}
elif args[0] == 'usage':
    if '--if-running' in args:
        answer = {'status': 'bridge_stopped'}
    else:
        running.touch()
        answer = {'status': 'ok', 'bridge_started': True, 'windows': {'weekly-usage': {'percent_used': 30}}}
elif args[0] == 'stop':
    running.unlink()
    answer = {'status': 'stopped'}
else:
    raise ValueError('unexpected fixture command')
print(json.dumps(answer))
'''


def delivery(output):
    target = Path(output).resolve()
    _, run = gemini_task.prepare('gemini-app-fixture', 'Report', output_path=output)
    answer, code = gemini_task.run(run, wait=10)
    delivered = (code == 0 and answer.get('output_written') and target.read_bytes() == b'first\nsecond\n')
    # Observe the actual OS rename boundary and inject one filesystem refusal there. Never expose partial data.
    def refuse_replace(event, args):
        if event == 'os.rename' and Path(args[1]) == target:
            raise PermissionError('fixture: replace denied')

    sys.addaudithook(refuse_replace)
    preserved = False
    try:
        run_dot_task._atomic_write_output(target, 'replacement')
    except PermissionError:
        preserved = target.read_bytes() == b'first\nsecond\n' and list(target.parent.iterdir()) == [target]
    rejected = []
    for bad in ('.git/report.md', '.env', target.parent):
        try:
            host_placement.validate_output_path(bad)
        except host_placement.InvalidOutputPath:
            rejected.append(bad)
    return {'Gemini delivers the complete LF report to relative --output': bool(delivered),
            'Dot failed atomic replace preserves the report without temporary files': preserved,
            'output rejects Git metadata, sensitive names and directories': len(rejected) == 3}


def bridge():
    def calls():
        return [json.loads(line) for line in Path('calls').read_text(encoding='utf-8').splitlines()]

    def probes():
        return [(args, headless) for args, headless in calls() if args[0] == 'usage']

    account = 'gemini-app-fixture'
    usage_collector.refresh_providers([account], force=True)
    manual = probes()
    result = usage_collector.collect(force=True)
    background = probes()[len(manual):]
    runs = [args for args, _ in calls() if args[0] == 'run']
    return {'Task invokes gemini-web once with --task --model Neon':
            len(runs) == 1 and '--task' in runs[0] and runs[0][runs[0].index('--model') + 1] == 'Neon',
            'manual refresh never starts a stopped bridge': len(manual) == 1 and '--if-running' in manual[0][0],
            'background collection recovers the reading with one headless probe and closes its bridge':
            len(background) == 2 and '--if-running' in background[0][0] and '--if-running' not in background[1][0]
            and background[1][1] == '1' and not Path('running').exists()
            and result['providers'][account]['window_count'] == 1}


def repository(name):
    root = Path(name).resolve()
    root.mkdir()

    def git(*args):
        subprocess.run(['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.org', *args],
                       cwd=root, capture_output=True, check=True, timeout=15)

    git('init', '-q')
    for path in ('file.txt', '.env', 'binary.dat'):
        (root / path).write_bytes(b'before\n')
    git('add', '-f', '.')
    git('commit', '-qm', 'fixture')
    (root / 'file.txt').write_bytes(f'after-{name}\n'.encode())
    for path, data in [('.env', b'omit-this'), ('untracked.txt', b'omit-this'), ('binary.dat', b'\0omit-this')]:
        (root / path).write_bytes(data)
    return str(root)


def multi_repo():
    repos = [repository(n) for n in ('primary', 'reference')]
    parser = route_judge.build_parser()
    argv = ['roll', '--dry-run', '--task', 'Review the changes', '--workspace', repos[0],
            '--ref-workspace', repos[1], '--output', '_tmp/report.md', '--access']
    refused, code = roll._run(parser.parse_args(argv + ['write']), route_judge)
    args = parser.parse_args(argv + ['read-only'])
    # The only external fact needed to package the repositories is the fixture destination's visibility.
    os.environ['DOT_TRANSFER_REPO'] = 'fixture/transfer'

    def reach(rows):
        return transfer_repo.reach_multi(rows, run=lambda *a: (0, 'private', ''))

    state = workspace_transfer.read(args.workspace, ref_workspaces=args.ref_workspace, reach=reach)
    facts = workspace_transfer.facts(state, access=args.access)
    abilities = {'returns_files': True, 'transfer_repository': {'form': 'import'}}
    mode = workspace_transfer.transfer(abilities, facts, writing=False)
    items = [dict(alias=r['alias'], workspace=r['dir'], commit=r['commit'], held_back=r['held_back'])
             for r in [state, *state['ref_repos']]]
    built = transfer_repo.snapshot_multi(items, 'import', working_tree=True, include_diff=True)
    entries = {name: built['extra_blobs'][blob] for name, _, blob in built['entries']}
    names = ('primary', 'reference')
    patch = transfer_repo.DIFF_PATCH_NAME
    checks = {'roll and transfer both refuse --ref-workspace for writes':
            code == 1 and refused['error'] == 'ref_workspace_requires_readonly'
            and 'refused' in workspace_transfer.transfer(abilities, facts, writing=True),
            'read-only transfer mounts both changed trees and tracked patches':
            mode.get('mode') == 'transfer' and mode.get('working_tree') is True
            and all(entries[f'{n}/file.txt'].strip() == f'after-{n}'.encode()
                    and f'+after-{n}'.encode() in entries[f'{n}/{patch}'] for n in names),
            'no sensitive, binary or untracked contents in the snapshot or diffs':
            set(entries) == {f'{n}/{file}' for n in names for file in ('file.txt', patch)}
            and all(b'omit-this' not in data for data in entries.values())}
    return checks, args.output


if __name__ == '__main__':
    if not os.environ.get('AC_SANDBOX_PROXY') or not gemini_task.state_dir().resolve().is_relative_to(Path.cwd()):
        raise SystemExit('Run inside foreign_machine_check.py only')
    os.environ['GEMINI_WEB_DIR'] = str(Path.cwd())
    for tool in ('gemini_app.py', 'gemini_web.py'):
        Path(tool).write_text(TOOL, encoding='utf-8')
    transfer_checks, output = multi_repo()
    print(json.dumps({**transfer_checks, **delivery(output), **bridge()}))
