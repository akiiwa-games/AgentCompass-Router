"""F15: installed Paseo adapter against a local owner socket and Windows worker creation in real jobs."""
import json
import os
import shutil
import subprocess
import sys
import uuid


# Only stand in for npm's DaemonClient and WebSocket. Exercise the installed bridge's endpoint discovery and
# createConnection against a real, private fixture pipe. Inspect the legacy URL without connecting to a daemon.
PASEO = r'''
import fs from 'node:fs';
import net from 'node:net';
import {once} from 'node:events';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
const {createClient} = await import(pathToFileURL(process.argv[2]).href);
const home = process.env.PASEO_HOME;
const sdk = path.resolve('node_modules');
process.env.ROUTER_PASEO_SDK_ROOT = sdk;
for (const dir of [home, path.join(sdk, '@getpaseo/client/internal'), path.join(sdk, 'ws')])
  fs.mkdirSync(dir, {recursive:true});
fs.writeFileSync(path.join(sdk, '@getpaseo/client/internal/daemon-client.js'),
  'exports.DaemonClient = class { constructor(options) { this.options = options; } };');
fs.writeFileSync(path.join(sdk, 'ws/index.js'),
  'exports.WebSocket = class { constructor(url, opts) { return opts.createConnection(); } };');
const endpoint = process.platform === 'win32' ? `\\\\.\\pipe\\ac-fixture-${process.pid}` : path.resolve('owner.sock');
const server = net.createServer(socket => socket.end('owner'));
server.listen(endpoint);
await once(server, 'listening');
const lock = path.join(home, 'paseo.pid');
fs.writeFileSync(lock, JSON.stringify({pid:process.pid, startedAt:new Date().toISOString(), hostname:'fixture',
  uid:0, listen:null, ownerEndpoint:endpoint}));
const {options} = await createClient();
const socket = options.webSocketFactory(options.url);
let received = '';
for await (const chunk of socket) received += chunk;
server.close();
fs.unlinkSync(lock);
fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon:{listen:'127.0.0.1:17800'}}));
const legacy = (await createClient()).options;
console.log(JSON.stringify({owner: received === 'owner' && !options.localCredential,
  legacy: legacy.url === 'ws://127.0.0.1:17800/ws' && typeof legacy.localCredential === 'function'}));
'''


# Query membership of this specific job, independent of any outer CI job or console helper processes.
WORKER = '''
import ctypes, sys
from ctypes import wintypes
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.OpenJobObjectW.restype = wintypes.HANDLE
job = kernel.OpenJobObjectW(4, False, sys.argv[1])  # JOB_OBJECT_QUERY
inside = wintypes.BOOL()
if not job or not kernel.IsProcessInJob(wintypes.HANDLE(-1), wintypes.HANDLE(job), ctypes.byref(inside)):
    raise ctypes.WinError(ctypes.get_last_error())
print('inside' if inside.value else 'outside')
'''
HOST = '''
import sys, subprocess
sys.path.insert(0, sys.argv[1])
import host_job
if sys.stdin.readline().strip() != 'start':
    sys.exit(1)
with host_job.popen_breakaway([sys.executable, '-c', sys.argv[2], sys.argv[3]],
                              creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.PIPE, text=True) as child:
    try:
        print(child.communicate(timeout=10)[0].strip())
        sys.exit(child.returncode)
    except subprocess.TimeoutExpired:
        child.kill()
        raise
'''


def windows_job(box, op, flags):
    import win32job

    name = 'ac-fixture-' + uuid.uuid4().hex
    job = win32job.CreateJobObject(None, name)
    try:
        info = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info)
        limits['BasicLimitInformation']['LimitFlags'] = flags
        win32job.SetInformationJobObject(job, info, limits)
        argv = [sys._base_executable, '-X', 'utf8', '-c', HOST, box.scripts, WORKER, name]
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              cwd=box.root, text=True, env=box.env()) as host:
            try:
                win32job.AssignProcessToJobObject(job, int(host._handle))
                out, err = host.communicate('start\n', timeout=30)
            finally:
                if host.poll() is None:
                    host.kill()
        op.log(argv, f'job {flags:#x}', subprocess.CompletedProcess(argv, host.returncode, out, err))
        return host.returncode == 0 and out.strip() == ('outside' if flags == 0x2800 else 'inside')
    finally:
        job.Close()


def verify(box):
    op = box.run.operation('F15 Paseo and host jobs', 'Local owner pipe, legacy TCP configuration and worker lifetime')
    result = box.run_command(op, [shutil.which('node') or 'node', '--input-type=module', '-',
                                  box.data / 'setup' / 'paseo_dispatch_bridge.mjs'], stdin=PASEO, timeout=30)
    if op.check('installed bridge probe exits successfully', result.returncode == 0, result.stderr[-500:]):
        checks = json.loads(result.stdout)
        op.check('a live owner endpoint works without a local credential', checks['owner'])
        op.check('without owner IPC the bridge uses configured legacy loopback and credential callback', checks['legacy'])
    if os.name == 'nt':
        op.check('0x2800 permits the installed launcher to start its worker outside the job', windows_job(box, op, 0x2800))
        op.check('0x2000 rejects breakaway but the worker starts inside the job', windows_job(box, op, 0x2000))
    else:
        box.run.not_executed('F15 Windows job breakaway and refusal', 'Windows job objects are unavailable on this platform')
