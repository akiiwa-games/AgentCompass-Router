// Narrow local SDK adapter. stdin JSON only; stdout contains metadata, never prompts or credentials.
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { randomUUID, createHash } from 'node:crypto';
import { execFile, spawn } from 'node:child_process';
import { setTimeout as pause } from 'node:timers/promises';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

const WATCH_LIMIT_MS = 7 * 24 * 60 * 60 * 1000;
const CREATE_LIMIT_MS = 2 * 60 * 1000;
const POLL_MS = 5000;
// `relaunched`: AgentCompass relaunched the brief after this attempt failed; the new attempt's watcher reports.
// `canceled`: the parent released the brief while its retry was scheduled; the parent did that, so nothing is said.
// `resumed`: the parent resumed the failed worker itself; that turn's own completion is the notification.
// `delivery_failed` only stops this process when the send window ends. It is not a delivery: the pending text and
// its message id stay on the receipt, and a later notifyEnd sends them. `continued` with `continued_by` is not a
// decision either: the watcher saw a later dispatch of this parent take the worker, and the registry decides whether
// that turn landed (continuedClaim). `undelivered`: Paseo never confirmed a send and the parent's timeline never showed
// the notice under any of its ids; nothing more is sent. The other statuses are a decision to stop.
// An error the bridge's own code throws (a refused input, a local record it cannot read or write). It is marked by its
// type so `hostFailureClass` never reads it as a daemon's answer, and never by its words.
export class BridgeError extends Error {
  constructor(message, options) { super(message, options); this.name = 'BridgeError'; }
}
const DONE = new Set(['delivered', 'parent_unavailable', 'delivery_failed', 'creation_failed', 'relaunched', 'canceled', 'resumed', 'continued',
  'undelivered']);
const CREATE_FAILED = 'creation failed';
const WORKER_REMOVED = 'worker removed before it was observed';
const AGENT_REMOVED_ERROR = 'Previously created agent no longer exists';
const SUPERSEDED = 'superseded by a later dispatch';
const WATCH_EXPIRED = 'notification watch expired; check worker status';
const UNDELIVERED = 'turn not delivered';
// dispatch_registry.RUN_LEASE: past it, a resume whose turn has not landed can be released.
const RUN_LEASE_MS = 10 * 60 * 1000;
const WORKSPACE_LOOKUP_MS = 5000;
// A stopped watcher notices its marker within one poll.
const WATCHER_STOP_MS = 2 * POLL_MS;
// Bounds the synchronous step between a contender creating `.lock` or `.lock.recovery` and finishing that step
// (writing its PID or completing stale-lock reclamation); older leftovers are treated as abandoned.
const LOCK_STEP_LIMIT_MS = 2000;
// A provider that keeps retrying one request is stuck only once nothing but its retry notices has happened in the turn
// for the whole RETRY_STUCK_MS window (and it retried at least RETRY_STUCK_ATTEMPTS times). Fast retries do not shorten
// the window, and one long retry-after cannot end it early: a minute of provider overload must not stop a working
// worker. opencode never gives up by itself (opencode-agent.ts appendOpenCodeSessionStatus), so without this its worker
// stays `running` forever.
const RETRY_STUCK_ATTEMPTS = Number(process.env.AGENTCOMPASS_RETRY_STUCK_ATTEMPTS) || 1;
const RETRY_STUCK_MS = (Number(process.env.AGENTCOMPASS_RETRY_STUCK_SECONDS) || 300) * 1000;
const RETRY_TIMELINE_LIMIT = 40;
const RETRY_MESSAGE_LIMIT = 2000;

// `text` cut to at most `limit` UTF-16 units without splitting a character: a cut that would end between the two halves
// of a surrogate pair ends before the pair, so no lone surrogate reaches the router (which cannot store one).
export function cutText(text, limit) {
  if (text.length <= limit) return text;
  const last = text.charCodeAt(limit - 1);
  return text.slice(0, last >= 0xd800 && last <= 0xdbff ? limit - 1 : limit);
}
const RETRY_STUCK = 'provider retry stuck';
// Terminal sightings AgentCompass may retry or relaunch by itself (dispatch_fallback.py decides, from the registry and the
// classifier's scope; this list only says which sightings to hand over before telling the parent anything).
const FALLBACK_REASONS = new Set(['error', RETRY_STUCK, CREATE_FAILED]);
const FALLBACK_TEXT_LIMIT = 6000;
// The final fallback results after which nothing runs the brief: the notice carries the outcome's own text
// (dispatch_fallback.NOTHING_RUNS, the same list).
const NOTHING_RUNS = new Set(['blocked', 'owner_named', 'older_profile', 'worker_named', 'retry_expired', 'not_relaunched']);
// A watcher's fallback step that is not over: running, waiting on another observer, or a retry scheduled.
const FALLBACK_OPEN = new Set(['running', 'scheduled', 'waiting']);
// A final reply at or under this length is in the one end notice. A longer one is written beside the receipt
// and the notice carries a summary plus that path, so the parent does not call another tool to read it.
export const REPORT_INLINE_LIMIT = 8000;
export const REPORT_SUMMARY_LIMIT = 1500;
// A scheduled same-model retry keeps its watcher at least this long past the retry time, to see the retry start.
const RETRY_WATCH_MS = 30 * 60 * 1000;

// The command dispatch_flow.bridge_env hands down: `agentcompass dispatch --dispatch-action fallback`. Absent, nothing
// is relaunched and the parent is told as before.
export function fallbackArgv(env = process.env) {
  try {
    const argv = JSON.parse(env.AGENTCOMPASS_FALLBACK_ARGV ?? '');
    return Array.isArray(argv) && argv.length && argv.every(a => typeof a === 'string' && a) ? argv : null;
  } catch { return null; }
}

// `agentcompass dispatch --dispatch-action abandon`, handed down beside the fallback step: it closes a failed attempt
// whose step ended twice without an answer (dispatch_fallback.abandon). Absent, such an attempt is told as unavailable.
export function abandonArgv(env = process.env) {
  try {
    const argv = JSON.parse(env.AGENTCOMPASS_ABANDON_ARGV ?? '');
    return Array.isArray(argv) && argv.length && argv.every(a => typeof a === 'string' && a) ? argv : null;
  } catch { return null; }
}

// The command dispatch_flow.bridge_env always hands down: `agentcompass dispatch --dispatch-action settle`.
// Absent (an old parent that did not pass it), the watcher still exits and the next reservation read settles from disk.
export function settleArgv(env = process.env) {
  try {
    const argv = JSON.parse(env.AGENTCOMPASS_SETTLE_ARGV ?? '');
    return Array.isArray(argv) && argv.length && argv.every(a => typeof a === 'string' && a) ? argv : null;
  } catch { return null; }
}

// Write the registry's terminal state before this watcher exits. Same spawn as a fallback, different argv.
export function settleBeforeExit(record, argv = settleArgv()) {
  if (!record?.dispatch_id) return Promise.resolve(null);
  return runFallback(record.dispatch_id, argv);
}

// Run the fallback step for one failed attempt and read its JSON answer; null when it cannot be run or read.
export function runFallback(dispatchId, argv = fallbackArgv()) {
  if (!argv) return Promise.resolve(null);
  return new Promise(resolve => {
    let out = '';
    let child;
    try {
      child = spawn(argv[0], [...argv.slice(1), '--dispatch-id', dispatchId],
        {windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'], env: process.env});
    } catch { resolve(null); return; }
    child.stdout.on('data', chunk => { out += chunk; });
    child.once('error', () => resolve(null));
    child.once('close', () => {
      try { const value = JSON.parse(out); resolve(value && typeof value === 'object' ? value : null); }
      catch { resolve(null); }
    });
  });
}

// Read the router's session telemetry at notification time, never Paseo's window counters.
export function continuationVerdict(agentId, env = process.env, dispatchId = null) {
  const unknown = "Continuation: unknown (verdict_unavailable).\nA redo or correction of this worker's task goes back to it while the verdict says same worker.";
  let argv;
  try { argv = JSON.parse(env.AGENTCOMPASS_CONTINUATION_ARGV ?? ''); } catch { return Promise.resolve(unknown); }
  if (!Array.isArray(argv) || !argv.length || !argv.every(a => typeof a === 'string' && a)) return Promise.resolve(unknown);
  return new Promise(resolve => {
    let output = '', child;
    const args = [...argv.slice(1), agentId ?? '', ...(dispatchId ? [dispatchId] : [])];
    try { child = spawn(argv[0], args, {windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'], env}); }
    catch { resolve(unknown); return; }
    // The verdict reads only; the watcher settles the saved failure after it delivers the notice.
    const timer = setTimeout(() => child.kill(), 10000);
    child.stdout.on('data', chunk => { if (output.length < 4096) output += chunk; });
    child.once('error', () => {clearTimeout(timer); resolve(unknown);});
    child.once('close', code => {clearTimeout(timer); resolve(code === 0 && output.startsWith('Continuation: ') ? output.trim() : unknown);});
  });
}

const defaultFallback = (record, action = 'fallback') =>
  runFallback(record.dispatch_id, action === 'abandon' ? abandonArgv() : fallbackArgv());

// What dispatch_fallback.write_attempts_file left for a relaunched attempt: the parent's dispatch id and the attempts.
export function attemptsNote(file) {
  try {
    const note = JSON.parse(fs.readFileSync(`${file}.attempts`, 'utf8'));
    return note && typeof note === 'object' ? note : null;
  } catch { return null; }
}

function fallbackRecord(outcome) {
  const keep = {action: typeof outcome?.action === 'string' ? outcome.action : 'unavailable'};
  for (const key of ['dispatch_id', 'root_dispatch_id', 'result'])
    if (typeof outcome?.[key] === 'string') keep[key] = outcome[key];
  if (typeof outcome?.text === 'string') keep.text = cutText(outcome.text, FALLBACK_TEXT_LIMIT);
  if (Array.isArray(outcome?.lines)) keep.lines = outcome.lines.filter(l => typeof l === 'string').slice(0, 64);
  return keep;
}

export function notificationFile(dispatchId) {
  if (!/^[a-zA-Z0-9_-]{1,128}$/.test(dispatchId)) throw new BridgeError('invalid_dispatch_id');
  return path.join(process.env.ROUTER_STATE_DIR ?? path.join(os.homedir(), '.agent-compass'),
    'paseo-notifications', `${dispatchId}.json`);
}

const RETRYABLE_FS_CODES = new Set(['EPERM', 'EACCES', 'EBUSY']);
const SLEEP_CELL = new Int32Array(new SharedArrayBuffer(4));

// Windows denies `rename` while a reader holds the file open without FILE_SHARE_DELETE, and `readFile` during a replace.
function retryBusySync(fn, attempts = 5, pauseMs = 20) {
  for (let attempt = 0; attempt < attempts - 1; attempt++) {
    try { return fn(); }
    catch (error) {
      if (!RETRYABLE_FS_CODES.has(error?.code)) throw error;
      Atomics.wait(SLEEP_CELL, 0, 0, pauseMs);
    }
  }
  return fn();
}

function readRecord(file) {
  try { return JSON.parse(retryBusySync(() => fs.readFileSync(file, 'utf8'))); }
  catch (error) {
    if (error.code === 'ENOENT') return null;
    throw new BridgeError('record_unreadable', {cause: error});
  }
}

function saveRecord(file, record) {
  const temp = `${file}.${process.pid}.tmp`;
  try {
    fs.writeFileSync(temp, JSON.stringify(record), {mode: 0o600});
    retryBusySync(() => fs.renameSync(temp, file));
  } catch (error) {
    throw new BridgeError('record_unwritable', {cause: error});
  } finally {
    if (fs.existsSync(temp)) {
      try { fs.rmSync(temp, {force: true}); } catch {}
    }
  }
}

function alive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (error) { return error.code === 'EPERM'; }
}

// A live PID says nothing of whose process it is: the OS reuses PIDs. A process is this bridge's by its command line.
const BRIDGE_SCRIPT = 'paseo_dispatch_bridge.mjs';
const bridgeScript = arg => path.basename(String(arg).replace(/\\/g, '/')) === BRIDGE_SCRIPT;

// A Windows command line split as CommandLineToArgvW does: whitespace outside quotes separates; backslashes are literal
// unless they precede a quote, where each pair is one backslash and an odd one escapes the quote.
function parseWindowsCommandLine(line) {
  const args = [];
  let current = '', started = false, quoted = false;
  for (let i = 0; i < line.length;) {
    const c = line[i];
    if (!quoted && /\s/.test(c)) {
      if (started) { args.push(current); current = ''; started = false; }
      i++;
      continue;
    }
    started = true;
    if (c === '\\') {
      let count = 0;
      while (line[i] === '\\') { count++; i++; }
      if (line[i] !== '"') { current += '\\'.repeat(count); continue; }
      current += '\\'.repeat(count >> 1);
      if (count % 2) { current += '"'; i++; }
      continue;
    }
    if (c === '"') quoted = !quoted; else current += c;
    i++;
  }
  if (started) args.push(current);
  return args;
}

// The command line of a watcher of `dispatchId`, as `ensureNotification` starts it: the bridge script, then
// `--watch <dispatchId>`. The same test as tray/services.py `_is_bridge_watcher_cmdline` and
// dispatch_registry `_is_bridge_watcher_cmdline`.
export function isBridgeWatcherArgv(argv, dispatchId) {
  if (!Array.isArray(argv)) return false;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] !== '--watch' || !argv.slice(0, i).some(bridgeScript)) continue;
    return argv[i + 1] === dispatchId;
  }
  return false;
}

function isBridgeProcessArgv(argv) {
  return Array.isArray(argv) && argv.some(bridgeScript);
}

// The command line of a live process, or null when it is not alive or cannot be read.
async function processArgv(pid) {
  if (!Number.isInteger(pid) || pid <= 0 || !alive(pid)) return null;
  if (pid === process.pid) return process.argv;
  try {
    if (process.platform === 'linux') {
      const argv = fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').split('\0');
      while (argv.length && !argv[argv.length - 1]) argv.pop();
      return argv.length ? argv : null;
    }
    if (process.platform === 'win32') {
      const shell = process.env.SystemRoot
        ? path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe') : 'powershell.exe';
      const {stdout} = await execFileAsync(shell, ['-NoProfile', '-NonInteractive', '-Command',
        `(Get-CimInstance Win32_Process -Filter "ProcessId=${pid}").CommandLine`],
      {encoding: 'utf8', timeout: 5000, windowsHide: true});
      const line = stdout.trim();
      return line ? parseWindowsCommandLine(line) : null;
    }
    const {stdout} = await execFileAsync('ps', ['-ww', '-o', 'args=', '-p', String(pid)],
      {encoding: 'utf8', timeout: 5000});
    const line = stdout.trim();
    return line ? line.split(/\s+/) : null;
  } catch { return null; }
}

// The PID a watcher wrote into its `.lock`, or 0.
function lockOwnerPid(file) {
  try {
    const raw = retryBusySync(() => fs.readFileSync(`${file}.lock`, 'utf8')).trim();
    const pid = Number(raw);
    return Number.isInteger(pid) && pid > 0 ? pid : 0;
  } catch { return 0; }
}

// Whether the receipt's watcher is running: the PID it names is alive, holds the receipt's `.lock`, and is a bridge
// process watching this dispatch (`--watch <id>`). A reused PID, or a process left in a stale lock, holds nothing.
async function watcherAlive(file, record) {
  const pid = record?.pid;
  if (!Number.isInteger(pid) || pid <= 0 || !alive(pid) || lockOwnerPid(file) !== pid) return false;
  return isBridgeWatcherArgv(await processArgv(pid), record.dispatch_id);
}

// A catch-up that is sending a notice names itself on the receipt (`catchup`): {id, pid, started_at}. Until it settles
// the notice, nobody else sends it or decides it. Its own process knows it by `activeCatchups`; another process
// believes it within CATCHUP_CLAIM_MS of its start while its PID is a live bridge process. A catch-up is one send and at
// most a few timeline reads: one older than that has died or hung.
const activeCatchups = new Set();
const CATCHUP_CLAIM_MS = 3 * 60 * 1000;

function catchupActiveSync(claim, now = Date.now()) {
  if (!claim || typeof claim !== 'object' || typeof claim.id !== 'string' || !Number.isInteger(claim.pid)) return false;
  if (claim.pid === process.pid) return activeCatchups.has(claim.id);
  if (!(Number.isFinite(claim.started_at) && now - claim.started_at <= CATCHUP_CLAIM_MS && alive(claim.pid))) return false;
  if (process.platform !== 'linux') return true;
  try { return fs.readFileSync(`/proc/${claim.pid}/cmdline`, 'utf8').includes(BRIDGE_SCRIPT); }
  catch { return false; }
}

async function catchupActive(claim, now = Date.now()) {
  if (!catchupActiveSync(claim, now)) return false;
  if (claim.pid === process.pid) return true;
  return isBridgeProcessArgv(await processArgv(claim.pid));
}

export function notificationReceipt(file) {
  const record = readRecord(file);
  if (!record) return {status: 'unavailable', state_file: file};
  return {status: !DONE.has(record.status) && !alive(record.pid) ? 'stopped' : record.status,
    pid: record.pid, state_file: file, deadline: record.deadline,
    ...(record.terminal ? {terminal: record.terminal} : {})};
}

// A single persisted record and exclusive process lock own each dispatch. The
// child outlives roll, but always exits at its deadline or after final delivery.
export async function ensureNotification(input) {
  const file = notificationFile(input.dispatch_id);
  fs.mkdirSync(path.dirname(file), {recursive: true});
  const existing = readRecord(file);
  if (existing && existing.parent_id !== input.parent_id) throw new BridgeError('notification_parent_mismatch');
  if (existing && (DONE.has(existing.status) || alive(existing.pid))) return notificationReceipt(file);
  const args = [fileURLToPath(import.meta.url), '--watch', input.dispatch_id, input.parent_id,
    input.agent_id && input.agent_id !== input.dispatch_id ? input.agent_id : '', input.create_deadline ?? ''];
  const child = spawn(process.execPath, args, {detached: true, windowsHide: true,
    stdio: ['ignore', 'ignore', 'ignore', 'ipc'], env: process.env});
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new BridgeError('notification_start_timeout')), 10000);
      child.once('error', error => {clearTimeout(timer); reject(error);});
      child.once('exit', () => {clearTimeout(timer); reject(new BridgeError('notification_start_failed'));});
      child.once('message', value => {
        clearTimeout(timer);
        if (value.ready) resolve(); else reject(new BridgeError('notification_start_failed'));
      });
    });
  } catch (error) {
    child.kill();
    throw error;
  } finally {
    if (child.connected) child.disconnect();
    child.unref();
  }
  // A concurrent starter can acknowledge its existing lock before the owner
  // finishes loading dependencies. Only a published ready record is sufficient.
  for (let attempt = 0; attempt < 100; attempt++) {
    const receipt = notificationReceipt(file);
    if (receipt.status === 'watching' || DONE.has(receipt.status)) return receipt;
    await pause(100);
  }
  throw new BridgeError('notification_not_ready');
}

// The first user-message time at or after this launch is this turn's own prompt. A later one is the parent
// continuing the same worker. A timestamp from the previous turn is not a baseline.
function noteUserMessage(record, agent) {
  const created = record.created_at ?? (record.creation_deadline ?? 0) - CREATE_LIMIT_MS;
  if (typeof agent?.lastUserMessageAt !== 'string') return;
  const at = Date.parse(agent.lastUserMessageAt);
  if (!Number.isFinite(at) || !(record.started || at >= created)) return;
  if (!record.user_message_at) record.user_message_at = agent.lastUserMessageAt;
  else if (at > Date.parse(record.user_message_at)) record.continued = true;
}

// The worker's labels bind it to a later dispatch. The label is a later one only when this dispatch's own labels were
// on the worker: a create carries them from its first moment, a resume only once it was seen bound (`record.seen`).
// Returns the later dispatch id, or null. The labels say only that a later dispatch began: whose it is and whether its
// turn landed are the registry's facts, so this is a claim (`continuedClaim`), never a decision not to send.
function isResumedRecord(record) {
  return Boolean(record?.agent_id && record.agent_id !== record.dispatch_id && !record.created_agent);
}

function deliveredUnlabeledResume(agent, record) {
  if (!agent || agent.archivedAt || agent.status !== 'running') return false;
  const created = record.created_at ?? (record.resume_deadline ?? record.creation_deadline ?? 0) - CREATE_LIMIT_MS;
  const sent = typeof agent.lastUserMessageAt === 'string' ? Date.parse(agent.lastUserMessageAt) : NaN;
  // A turn that started at or past resume_deadline is not this resume's send (nothing of it can arrive by then): it is
  // the worker's later turn, which a watcher started after the deadline must not take for this dispatch's.
  return sent >= created && !(Number.isFinite(record.resume_deadline) && sent >= record.resume_deadline);
}

function continuingDispatch(agent, record) {
  const label = agent?.labels?.['router.dispatch_id'];
  if (typeof label !== 'string' || !label || label === record.dispatch_id) return null;
  if (Object.prototype.hasOwnProperty.call(record, 'bound_unlabeled_from') && label === record.bound_unlabeled_from)
    return null;
  return record.seen || !isResumedRecord(record) ? label : null;
}

// The watcher stops at a later dispatch on its worker: that dispatch has its own watcher. Its receipt keeps the pending
// notice and says `continued` with `continued_by`, a claim the registry checks (dispatch_registry.due_end_notices): a
// later turn of this parent that landed is `continued`; one still on its way waits; otherwise (it ended without
// landing, or is not this parent's) a catch-up sends this notice (`notifyEnd`). A failed read claims nothing.
async function continuedClaim(client, record) {
  let agent;
  try { agent = (await client.fetchAgent(record.agent_id ?? record.dispatch_id))?.agent; }
  catch { return null; }
  return continuingDispatch(agent, record);
}

// One more read at the send point: a parent reply after this turn's own prompt (notifyOnFinish) owns the end message.
// A failed read is not a continuation; a continuation already stored stays stored.
async function noteContinuation(client, record) {
  if (!record || record.continued || !client || typeof client.fetchAgent !== 'function') return;
  try { noteUserMessage(record, (await client.fetchAgent(record.agent_id ?? record.dispatch_id))?.agent); }
  catch { /* a failed read is not a continuation */ }
}

// The message id of one notice. Attempt 0 is the id every observer computes for this notice; attempt n is the id
// derived for the n-th send after Paseo answered `agent_request_outcome_unknown` and the parent's timeline did not hold
// the notice. Derived, never random: two observers at the same attempt send under one id, and Paseo's receipt of that
// id makes it one message.
function noticeMessageId(dispatchId, key, attempt = 0) {
  const base = `router-finish:${dispatchId}:${key}`;
  return createHash('sha256').update(attempt > 0 ? `${base}:after-unknown:${attempt}` : base).digest('hex');
}

// Paseo's answer to a message id whose receipt is still `pending` (docs/hub.md, server message-receipts): the provider
// may have accepted the prompt before the daemon recorded success, and the caller inspects the agent before choosing a
// new message id. The SDK raises it as a plain Error whose message is the daemon's error token, matched whole.
const OUTCOME_UNKNOWN = 'agent_request_outcome_unknown';
const outcomeUnknown = error => error?.message === OUTCOME_UNKNOWN;
const KEY_CONFLICT = 'agent_request_key_conflict';
const keyConflict = error => error?.message === KEY_CONFLICT;
// The classes of a failed send (`hostFailureClass`) that do not say whether the daemon took the message.
const SEND_OUTCOME_UNKNOWN = new Set(['timeout', 'connection_lost', 'invalid_response']);
const TIMELINE_PAGE = 200;
// After Paseo answers that an id's outcome is unknown and the parent's timeline does not hold the notice, the next id is
// derived no sooner than this after the previous one was first sent: 15 minutes after id 0, 60 after id 1. A parent whose
// turns are rejected for a while (its provider down, its account signed out) is tried again at 15 and 75 minutes, so one
// unreachable for an hour gets the notice when it recovers. The third id answered unknown and not in the timeline is the
// end: nothing more is sent, the receipt says `undelivered`, and the parent's own next router call names the notice
// (dispatch_flow.name_undelivered). Past an hour and a quarter of rejected turns another blind send says nothing new,
// and that call is the first sign the parent takes turns again.
const RESEND_AFTER_MS = Object.freeze([15 * 60 * 1000, 60 * 60 * 1000]);
const NOTICE_IDS = RESEND_AFTER_MS.length + 1;
// How far back sendNotice looks for its id: past the whole resend schedule its callers keep (dispatch_flow.deliver_notice).
const NOTICE_LOOKBACK_MS = 2 * RESEND_AFTER_MS.reduce((total, wait) => total + wait, 0);

// Whether nobody can receive a notice: Paseo has no such agent, or it is archived (a message would unarchive it).
// `closed` only says the session is not loaded now (idle, a daemon restart, a failed reload): Paseo loads it for the
// message (server agent-prompt.ts sendPreparedPromptToAgent).
const parentGone = parent => !parent || Boolean(parent.archivedAt);
// The text Paseo opens its own timeline row with when a turn fails, a turn that failed to start included
// (agent-manager.ts SYSTEM_ERROR_PREFIX, appendSystemErrorTimelineMessage). Compared in memory only, never stored.
const SYSTEM_ERROR_PREFIX = '[System Error]';

// Whether a timeline row is the error row Paseo writes right after a prompt whose turn failed to start: an assistant
// message outside any turn that opens with Paseo's own prefix. A replay from provider history writes no such row.
function rejectionRow(entry) {
  const item = entry?.item;
  return item?.type === 'assistant_message' && !entry.turnId && typeof item.text === 'string'
    && item.text.startsWith(SYSTEM_ERROR_PREFIX);
}

// Use `queue` when the connected Paseo host advertises `features.nonAgentMessageQueue` (v0.18.2+):
// it delivers immediately when the parent is idle and queues behind an active turn without steering
// or falling back to interrupt/turn-replacement. On older hosts, `@getpaseo/client` rejects `queue`
// without `sourceAgentId`, so omit `activeTurnBehavior` and let the host apply its default.
export function parentNoticeSendOptions(client, messageId) {
  const supportsQueue = client?.getLastServerInfoMessage?.()?.features?.nonAgentMessageQueue === true;
  return {messageId, ...(supportsQueue ? {activeTurnBehavior: 'queue'} : {})};
}

// Paseo projects native subscription notifications into the parent canonical timeline as completed
// `tool_call` entries (`agent-messages/envelope.js`), with first line `Agent <id> (<title>) finished.`
// (or `Agent <id> finished.` when untitled) and replies truncated past 4000 chars (`notification.js`).
const NATIVE_TRUNCATED_RE = /\n\[truncated \d+ chars; use get_agent_activity for the full response\]\s*(?:<\/agent-response>)?\s*$/;
const NATIVE_LOOKBACK_PAGES = 5;
const AC_ONLY_VERDICT_RE = /^Continuation: (?:rotate|roll)\b[^\n]*/m;
const AUTH_LINE_RE = /^Inference authentication: [^\n]+/m;
const INLINE_REPLY_MARKER_RE = /(?:^|\n)Final reply:\n/;
const FULL_TEXT_MARKER_RE = /(?:^|\n)Final reply is \d+ characters\. (Full text: [^\n]+)/;
const ATTEMPTS_BLOCK_RE = /^Attempts:\n(?:- [^\n]*\n?)+/m;

export function isNativeFinishedForWorker(entry, workerId) {
  const item = entry?.item;
  if (!workerId || item?.type !== 'tool_call' || item?.name !== 'agent_finished' || item?.status !== 'completed')
    return false;
  const text = item?.detail?.type === 'plain_text' && typeof item.detail.text === 'string' ? item.detail.text : '';
  if (!text) return false;
  const head = text.split('\n', 1)[0].trim();
  return head === `Agent ${workerId} finished.`
    || (head.startsWith(`Agent ${workerId} (`) && head.endsWith(') finished.'));
}

function nativeFinishedTruncated(entry) {
  const text = entry?.item?.detail?.text;
  return typeof text === 'string' && NATIVE_TRUNCATED_RE.test(text);
}

// Earliest timestamp a native `agent_finished` for this turn can carry. Uses `user_message_at`
// (which `noteUserMessage` bounds to >= launch time on resumed workers), or `created_at` for newly
// created workers only — never `terminal.at`, because Paseo's native notification can land before
// the watcher's next poll. Resumed workers without `user_message_at` lack a reliable turn lower
// bound, so native suppression is disabled for them.
function nativeTurnSince(record) {
  const userMsgAt = typeof record?.user_message_at === 'string' ? Date.parse(record.user_message_at) : NaN;
  if (Number.isFinite(userMsgAt)) return userMsgAt;
  if (isResumedRecord(record)) return null;
  const createdAt = typeof record?.created_at === 'number' ? record.created_at : Date.parse(record?.created_at ?? '');
  return Number.isFinite(createdAt) ? createdAt : null;
}

function nativeTarget(record) {
  if (record?.pending?.key !== 'terminal' || record.pending.conflicted === true || record.pending.addendum === true)
    return null;
  if (record.terminal?.reason !== 'finished' || NOTHING_RUNS.has(record.fallback?.result)) return null;
  const workerId = record.agent_id ?? record.dispatch_id;
  const since = nativeTurnSince(record);
  if (!workerId || !Number.isFinite(since)) return null;
  return {workerId, since, maxPages: NATIVE_LOOKBACK_PAGES};
}

// Split an AC terminal notice into its metadata header and its `reportSection` reply/file pointer
// using the earliest boundary marker, so text inside the worker's reply (or long-reply summary) is
// never scanned for AC metadata.
function splitNoticePayload(text) {
  const inlineMatch = INLINE_REPLY_MARKER_RE.exec(text);
  const fullTextMatch = FULL_TEXT_MARKER_RE.exec(text);
  const inlineAt = inlineMatch ? inlineMatch.index + (inlineMatch[0].startsWith('\n') ? 1 : 0) : -1;
  const fullAt = fullTextMatch ? fullTextMatch.index + (fullTextMatch[0].startsWith('\n') ? 1 : 0) : -1;
  if (inlineAt >= 0 && (fullAt < 0 || inlineAt < fullAt)) {
    return {header: text.slice(0, inlineAt), inlineReply: text.slice(inlineAt), fullTextLine: null};
  }
  if (fullAt >= 0) {
    return {header: text.slice(0, fullAt), inlineReply: null, fullTextLine: fullTextMatch[1].trim()};
  }
  return {header: text, inlineReply: null, fullTextLine: null};
}

// Extract only AC-provided information that Paseo's native `agent_finished` does not carry:
// non-`same worker` continuation verdicts (`rotate`/`roll`), inference authentication notices,
// multi-attempt summaries, and full-text handoffs when the reply exceeds native's 4000-char limit.
// Metadata regexes scan only the AC header before the worker reply body.
// Returns null when native `agent_finished` already covers the whole outcome.
export function extractAcOnlyAddendum(record, pendingText, nativeTruncated = false) {
  const text = typeof pendingText === 'string' ? pendingText : '';
  const {header, inlineReply, fullTextLine} = splitNoticePayload(text);
  const parts = [];
  const verdict = AC_ONLY_VERDICT_RE.exec(header);
  if (verdict) parts.push(verdict[0].trim());
  const auth = AUTH_LINE_RE.exec(header);
  if (auth) parts.push(auth[0].trim());
  const attempts = ATTEMPTS_BLOCK_RE.exec(header);
  if (attempts) parts.push(attempts[0].trim());
  if (fullTextLine) {
    parts.push(`Native notification truncated the reply.\n${fullTextLine}`);
  } else if (nativeTruncated) {
    parts.push(inlineReply
      ? `Native notification truncated the reply.\n${inlineReply.trim()}`
      : 'Native notification truncated the reply; use get_agent_activity for the full response.');
  }
  if (!parts.length) return null;
  const targetId = record.agent_id ?? record.dispatch_id;
  const dispatchLine = /^Dispatch: [^\n]+/m.exec(header)?.[0] ?? `Dispatch: ${record.dispatch_id}`;
  const attemptLine = /^Attempt dispatch: [^\n]+/m.exec(header)?.[0];
  return `[AgentCompass worker addendum]\n${dispatchLine}\n` +
    (attemptLine ? `${attemptLine}\n` : '') +
    `Worker: ${targetId}\nNative notification: agent_finished already delivered\n` +
    parts.join('\n') + '\n';
}

// The id of the parent's timeline row that is this notice, or null. Paseo records a message sent without a source
// under the id it was sent with (`clientMessageId`, and `messageId`), so the ids say which notice it is and no text of
// the parent's conversation is kept: a row under one of these ids is compared with the expected text in memory. The ids
// hash this dispatch id and notice key, so another dispatch's notice, and a resume prompt (whose id is a dispatch id),
// never match. A matching row was accepted unless Paseo rejected it: a
// prompt whose turn failed to start is recorded with no `turnId` and followed at once by Paseo's error row
// (agent-manager.ts recordSubmittedPrompt `rejected`, then turn_failed). A rejected prompt never reaches provider
// history, and a timeline Paseo rebuilt from that history after a restart has no `turnId` on any row and no error rows,
// so a row there counts. When `native` is supplied, an accepted native Paseo `agent_finished` tool_call for the same
// worker at or after `native.since` (bounded to `native.maxPages` tail pages) is returned only if no AC row matched
// (so a key conflict on AC's own id is never masked). Paged back from the newest; the page that reaches rows older
// than `since` is the last read. A page that cannot be read throws, and nothing is decided. An accepted row is the
// delivery only when its text is this notice's (`exact`); under another text the id is taken, and this notice was not
// delivered.
async function noticeInTimeline(client, parentId, ids, since, text, native = null,
  {nativeOnly = false, prior = null} = {}) {
  const expectedById = new Map();
  for (const id of ids) expectedById.set(id, text);
  if (prior?.ids?.length && typeof prior.text === 'string') {
    for (const id of prior.ids) expectedById.set(id, prior.text);
  }
  let taken = null;
  let nativeMatch = null;
  let cursor = null;
  let newer = null;   // the first row of the newer page: the row after this page's last
  let pages = 0;
  for (;;) {
    const page = await client.fetchAgentTimeline(parentId, {direction: cursor ? 'before' : 'tail',
      ...(cursor ? {cursor} : {}), limit: TIMELINE_PAGE, projection: 'canonical'});
    pages++;
    const entries = page?.entries ?? [];
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i], item = entry?.item;
      const next = i + 1 < entries.length ? entries[i + 1] : newer;
      const rejected = !(typeof entry.turnId === 'string' && entry.turnId) && rejectionRow(next);
      if (item?.type === 'user_message' && expectedById.size) {
        const id = expectedById.has(item.clientMessageId) ? item.clientMessageId
          : expectedById.has(item.messageId) ? item.messageId : null;
        if (!id || rejected) continue;
        if (item.text === expectedById.get(id)) return {id, exact: true};
        taken ??= {id, exact: false};
      } else if (native && !nativeMatch && pages <= native.maxPages && isNativeFinishedForWorker(entry, native.workerId)) {
        const rowAt = Date.parse(entry?.timestamp ?? '');
        if (!Number.isFinite(rowAt) || rowAt < native.since || rejected) continue;
        nativeMatch = {id: typeof item.callId === 'string' && item.callId ? item.callId : 'native:agent_finished',
          exact: true, native: true, truncated: nativeFinishedTruncated(entry)};
      }
    }
    if (nativeOnly && nativeMatch) return nativeMatch;
    if (entries.length) newer = entries[0];
    const oldest = Date.parse(entries[0]?.timestamp ?? '');
    const nativeOpen = Boolean(native && !nativeMatch && pages < native.maxPages);
    const stopAt = nativeOnly ? native.since : (nativeOpen ? Math.min(since, native.since) : since);
    if (!page?.hasOlder || !page.startCursor || (nativeOnly && pages >= native.maxPages)
        || (Number.isFinite(oldest) && oldest < stopAt)) {
      return taken ?? nativeMatch;
    }
    cursor = page.startCursor;
  }
}

// How far back a notice can be in the parent's timeline: its first save (`saved_at`). A pending notice saved before
// that field existed (v0.7.4) is no older than the terminal sighting that composed it (`terminal.at`), else than its
// receipt (`created_at`).
function noticeSince(record, now) {
  for (const value of [record.pending?.saved_at, record.terminal?.at, record.created_at]) {
    const at = typeof value === 'number' ? value : Date.parse(value ?? '');
    if (Number.isFinite(at)) return at;
  }
  return now;
}

// A fingerprint conflict is definitive for this id. Look once for an accepted matching
// payload; never create another id on conflict, even if the timeline is unavailable.
async function conflictedNotice(client, parentId, ids, since, text, messageId, prior = null) {
  const found = await noticeInTimeline(client, parentId, ids, since, text, null, {prior}).catch(() => null);
  return found?.exact ? {outcome: 'found', messageId: found.id} : {outcome: 'undelivered', messageId};
}

// The one send of a notice, for the watcher's step and the catch-up alike. `record.pending` holds the text, its key,
// its attempt, `saved_at` (its first save, before its first send) and `sent_at` (when the current id was first sent),
// saved before every send. Returns the outcome and the id it ended on: `sent`; or, after Paseo answered that an earlier
// send of this notice has an unknown outcome, `found` (the parent's timeline holds it: it was delivered), `waiting` (it
// does not, and the next id is not due yet, RESEND_AFTER_MS: nothing is sent, and nothing is read until it is due),
// `resent` (sent once under the next derived id), or `undelivered` (its ids are used: nothing is sent). Any other
// failure, a timeline that cannot be read included, throws with the pending notice kept, and the next read starts here.
async function deliverNotice(client, record, persist, now = Date.now()) {
  const pending = record.pending;
  const attempt = Number.isInteger(pending.attempt) && pending.attempt > 0 ? pending.attempt : 0;
  const idKey = () => (pending.addendum === true ? 'terminal-addendum' : pending.key);
  pending.messageId = noticeMessageId(record.dispatch_id, idKey(), attempt);
  const usedIds = () => Array.from({length: attempt + 1}, (_, n) => noticeMessageId(record.dispatch_id, idKey(), n));
  // Paseo already answered a key conflict for this notice (`conflicted`, saved before it was looked up): nothing is
  // sent again, by this observer or any other; only an accepted row of its text says it was delivered.
  if (pending.conflicted === true)
    return conflictedNotice(client, record.parent_id, usedIds(), noticeSince(record, now), pending.text,
      pending.messageId, pending.prior_notice ?? null);
  const conflicted = () => {
    pending.conflicted = true;
    delete pending.unknown;
    persist();
  };
  const firstSend = typeof pending.sent_at !== 'string' || !Number.isFinite(Date.parse(pending.sent_at));
  if (firstSend)
    pending.sent_at = new Date(now).toISOString();
  let nextAt = Date.parse(pending.sent_at) + (RESEND_AFTER_MS[attempt] ?? 0);
  if (pending.unknown === true && now < nextAt) return {outcome: 'waiting', messageId: pending.messageId};
  let native = nativeTarget(record);
  const send = () => client.sendMessage(record.parent_id, pending.text,
    parentNoticeSendOptions(client, pending.messageId));
  // Before sending a clean `finished` notice, check if Paseo's native `agent_finished` already landed
  // for this worker and turn. On a flaky timeline read, proceed with a queued send rather than stalling.
  if (native && attempt === 0 && typeof client.fetchAgentTimeline === 'function') {
    const existing = await noticeInTimeline(client, record.parent_id, firstSend ? [] : usedIds(),
      noticeSince(record, now), pending.text, native, {nativeOnly: firstSend}).catch(() => null);
    if (existing?.native) {
      const addendum = extractAcOnlyAddendum(record, pending.text, existing.truncated);
      if (!addendum) return {outcome: 'native', messageId: pending.messageId, nativeCallId: existing.id};
      if (!firstSend) pending.prior_notice = {ids: usedIds(), text: pending.text};
      record.native_call_id = existing.id;
      pending.addendum = true;
      pending.text = addendum;
      pending.messageId = noticeMessageId(record.dispatch_id, idKey(), attempt);
      pending.sent_at = new Date(now).toISOString();
      delete pending.unknown;
      nextAt = Date.parse(pending.sent_at) + (RESEND_AFTER_MS[attempt] ?? 0);
      native = null;
    } else if (existing) {
      return existing.exact ? {outcome: 'found', messageId: existing.id}
        : {outcome: 'undelivered', messageId: pending.messageId};
    }
  }
  persist();
  try {
    await send();
    return {outcome: 'sent', messageId: pending.messageId,
      ...(record.native_call_id ? {nativeCallId: record.native_call_id} : {})};
  } catch (error) {
    if (keyConflict(error)) {
      conflicted();
      return conflictedNotice(client, record.parent_id, usedIds(), noticeSince(record, now), pending.text,
        pending.messageId, pending.prior_notice ?? null);
    }
    if (!outcomeUnknown(error)) throw error;
  }
  const ids = usedIds();
  const prior = pending.prior_notice ?? null;
  const found = await noticeInTimeline(client, record.parent_id, ids, noticeSince(record, now), pending.text,
    native, {prior});
  if (found?.native) {
    const addendum = extractAcOnlyAddendum(record, pending.text, found.truncated);
    if (!addendum) return {outcome: 'native', messageId: pending.messageId, nativeCallId: found.id};
    if (attempt + 1 >= NOTICE_IDS) return {outcome: 'undelivered', messageId: pending.messageId};
    if (now < nextAt) {
      pending.unknown = true;
      persist();
      return {outcome: 'waiting', messageId: pending.messageId};
    }
    pending.prior_notice = {ids, text: pending.text};
    record.native_call_id = found.id;
    pending.addendum = true;
    pending.text = addendum;
    pending.attempt = attempt + 1;
    pending.messageId = noticeMessageId(record.dispatch_id, idKey(), pending.attempt);
    pending.sent_at = new Date(now).toISOString();
    delete pending.unknown;
    persist();
    try { await send(); }
    catch (error) {
      if (!keyConflict(error)) throw error;
      conflicted();
      return conflictedNotice(client, record.parent_id, usedIds(),
        noticeSince(record, now), pending.text, pending.messageId, pending.prior_notice ?? null);
    }
    return {outcome: 'resent', messageId: pending.messageId, nativeCallId: found.id};
  }
  if (found) return found.exact ? {outcome: 'found', messageId: found.id}
    : {outcome: 'undelivered', messageId: pending.messageId};
  if (attempt + 1 >= NOTICE_IDS) return {outcome: 'undelivered', messageId: pending.messageId};
  if (now < nextAt) {
    pending.unknown = true;
    persist();
    return {outcome: 'waiting', messageId: pending.messageId};
  }
  pending.attempt = attempt + 1;
  pending.messageId = noticeMessageId(record.dispatch_id, idKey(), pending.attempt);
  pending.sent_at = new Date(now).toISOString();
  delete pending.unknown;
  persist();
  try { await send(); }
  catch (error) {
    if (!keyConflict(error)) throw error;
    conflicted();
    return conflictedNotice(client, record.parent_id, [...ids, pending.messageId],
      noticeSince(record, now), pending.text, pending.messageId, pending.prior_notice ?? null);
  }
  return {outcome: 'resent', messageId: pending.messageId};
}

// Record how a terminal notice's send ended. `delivered` for a send, a find, a native dedup or a resend; `undelivered`
// keeps the pending text off the receipt's next sends (nothing more is sent) and the next catch-up records it on the row.
function settleTerminal(record, result, owner = 'watcher') {
  record.delivery_owner = owner;
  record.delivery_message_id = result.messageId;
  if (result.outcome !== 'sent') record.delivery_outcome = result.outcome;
  if (result.nativeCallId) record.native_call_id = result.nativeCallId;
  record.pending = null;
  if (result.outcome === 'undelivered') {
    record.status = 'undelivered';
    return;
  }
  if (!record.delivered.includes('terminal')) record.delivered.push('terminal');
  record.status = 'delivered';
}

// What a catch-up answers for a receipt that already ended. A delivery carries the id it ended on and, when the
// watcher resolved an unknown outcome, how (`delivery_outcome`); `undelivered` is reported as such.
function alreadyNotice(record, delivered) {
  const id = record.delivery_message_id ? {message_id: record.delivery_message_id} : {};
  const owner = record.delivery_owner ? {delivery_owner: record.delivery_owner} : {};
  if (record.status === 'undelivered') return {ok: true, sent: false, error: 'notice_undelivered', ...owner, ...id};
  if (record.status === 'delivered' || delivered.includes('terminal'))
    return {ok: true, sent: false, already: true, evidence: 'delivered',
      ...owner, ...(record.delivery_outcome ? {delivery_outcome: record.delivery_outcome} : {}), ...id};
  return {ok: true, sent: false, already: true, evidence: 'skipped', skipped: record.status};
}

// `creation` is the daemon's durable record for a created worker: an object, null when the daemon never admitted the
// request, undefined when it was not read. Nothing is sent while a create can still succeed, however long it takes.
// No agent means the daemon answered that it has none, in memory or in storage: a host that cannot answer throws.
export function notificationEvents(agent, record, now, creation) {
  if (!agent) {
    if (record.seen || record.agent_id) return [{key: 'terminal', reason: 'worker unavailable'}];
    if ((creation?.phase === 'completed' && !creation.agent_id) || (creation?.phase === 'failed' && creation.agent_created))
      return [{key: 'terminal', reason: WORKER_REMOVED}];
    return creation?.phase === 'failed' || (creation === null && now >= record.creation_deadline)
      ? [{key: 'terminal', reason: CREATE_FAILED}] : [];
  }
  const label = agent.labels?.['router.dispatch_id'];
  const matchesUnlabeled = Object.prototype.hasOwnProperty.call(record, 'bound_unlabeled_from')
    && (label ?? '') === record.bound_unlabeled_from;
  // Seen under its own labels, so these are not a relabel that has yet to land: a later dispatch took this worker.
  if (record.seen && label && label !== record.dispatch_id && !matchesUnlabeled)
    return [{key: 'terminal', reason: SUPERSEDED}];
  if (isResumedRecord(record) && label !== record.dispatch_id && !matchesUnlabeled) {
    // Not bound to this dispatch yet, so its state is the previous turn's unless Paseo shows a running turn that
    // started at or after this dispatch's send. Past resume_deadline no relabel can arrive.
    if (agent.archivedAt) return [{key: 'terminal', reason: 'worker unavailable'}];
    if (deliveredUnlabeledResume(agent, record)) {
      record.bound_unlabeled_from = label ?? '';
    } else {
      return Number.isFinite(record.resume_deadline) && now >= record.resume_deadline
        ? [{key: 'terminal', reason: CREATE_FAILED}] : [];
    }
  }
  const nowIso = new Date(now).toISOString();
  if (!record.bound_agent && agent.id) record.bound_agent = {id: agent.id, at: nowIso};
  if (agent.status === 'running') {
    record.started = true;
    if (record.bound_agent && !record.bound_agent.started_at) record.bound_agent.started_at = nowIso;
  }
  record.seen = true;
  noteUserMessage(record, agent);
  // The watcher stopped a turn its provider kept retrying: the stop's idle or canceled state is not a finish.
  if (record.terminal?.failure_code === RETRY_STUCK_CODE) return [{key: 'terminal', reason: RETRY_STUCK}];
  const created = record.created_at ?? (record.creation_deadline ?? 0) - CREATE_LIMIT_MS;
  const resumed = isResumedRecord(record);
  const turnSeen = record.started || (typeof agent.lastUserMessageAt === 'string'
    && Date.parse(agent.lastUserMessageAt) >= created);
  const staleClosed = agent.status === 'closed' && resumed && !turnSeen && !agent.archivedAt;
  if (!staleClosed && (agent.status === 'error' || agent.attentionReason === 'error' || agent.providerUnavailable))
    return [{key: 'terminal', reason: 'error'}];
  if (agent.archivedAt || (agent.status === 'closed' && (!resumed || turnSeen))) return [{key: 'terminal', reason: 'closed'}];
  if (!staleClosed && agent.pendingPermissions?.length) return agent.pendingPermissions.map(p =>
    ({key: `permission:${p.id}`, reason: 'needs permission'}));
  if (!staleClosed && agent.attentionReason === 'permission') return [{key: 'permission', reason: 'needs permission'}];
  // A resumed worker is relabeled before its turn is sent: until the turn is seen running or its message lands,
  // idle/finished is still the previous turn's.
  if (agent.status === 'idle' && (resumed ? turnSeen : (agent.attentionReason === 'finished' || record.started)))
    return [{key: 'terminal', reason: 'finished'}];
  // Its lease is not renewed from here, so the parent can end it. A turn that lands later still reports its finish.
  if (resumed && !turnSeen && now - created >= RUN_LEASE_MS) return [{key: 'undelivered', reason: UNDELIVERED}];
  return [];
}

// Paseo renders a provider's own retry notice (opencode `session.status` retry, pi `auto_retry_start`) as a timeline
// `error` item in this one fixed template of its own (opencode-agent.ts, pi/agent.ts), and omp's as a status-line tool
// call with structured metadata. Reading Paseo's template recovers the attempt and the provider's message verbatim; what
// the message means is decided by the router's classifier (provider_retry.py), never here.
const RETRY_TEMPLATE = /^Provider retry \(attempt (\d+)\)(?:: ([\s\S]*))?$/;
export const RETRY_STUCK_CODE = 'provider_retry_stuck';
// A worker whose turn ended in error carries the provider's own error text (agent.lastError, from the provider's
// turn_failed). opencode 2.x fails a free model at once this way ("Free usage limit reached. ..."); the router's classifier
// decides whether it blocks the model, the account, or nothing (provider_retry.py).
export const TURN_FAILED_CODE = 'provider_turn_failed';

// Paseo clears lastError when a turn starts, so it is this dispatch's unless this is a resumed worker whose turn has not
// started yet: then the error is the previous turn's, and says nothing about this one.
function turnIsCurrent(agent, record) {
  if (!isResumedRecord(record)) return true;
  const created = record.created_at ?? (record.creation_deadline ?? 0) - CREATE_LIMIT_MS;
  return Boolean(record.started || (typeof agent?.lastUserMessageAt === 'string'
    && Date.parse(agent.lastUserMessageAt) >= created));
}

export function turnFailure(agent, record) {
  if (record && !turnIsCurrent(agent, record)) return {};
  const message = typeof agent?.lastError === 'string' ? agent.lastError.trim() : '';
  return message ? {failure_code: TURN_FAILED_CODE, provider_message: cutText(message, RETRY_MESSAGE_LIMIT)} : {};
}

// Whether a finished turn ended on the model's own reply: its last item is an assistant message and nothing back to the
// turn's prompt is an error (a provider retry is one). Paseo's idle/finished state is the same after a cancel and its
// timeline marks no cancel, so this is the only sign the provider served the turn; only it lets the router lift a
// provider hold. A turn longer than the page counts when the page holds no error.
// After that reply the timeline may hold only the late close of a tool call the turn started before it: a background
// call still running at the reply that Paseo marks canceled when the session closes (a canonical row with the same
// `callId`, read from a real timeline an hour after the reply). That is not the turn's last act. A call started after
// the reply, or a close whose start is not in the entries, is.
export function endedOnReply(entries) {
  const list = entries ?? [];
  const reply = lastReplyIndex(list);
  if (reply < 0) return false;
  for (let i = reply; i >= 0; i--) {
    const type = list[i]?.item?.type;
    if (type === 'user_message') return true;
    if (type === 'error') return false;
  }
  return true;
}

// The index of the turn's last assistant message when only late closes follow it, else -1.
function lastReplyIndex(list) {
  let reply = list.length - 1;
  while (reply >= 0 && list[reply]?.item?.type === 'tool_call') reply--;
  if (list[reply]?.item?.type !== 'assistant_message') return -1;
  const started = new Set();
  for (let i = reply - 1; i >= 0 && list[i]?.item?.type !== 'user_message'; i--)
    if (list[i]?.item?.type === 'tool_call' && list[i].item.callId) started.add(list[i].item.callId);
  for (let i = reply + 1; i < list.length; i++)
    if (!list[i].item.callId || !started.has(list[i].item.callId)) return -1;
  return reply;
}

// Whether the entries end in tool calls after an assistant message whose start rows they may not hold yet: the page
// begins after this turn's prompt, so an older page can still hold them.
function closesBeyondPage(list) {
  if (list.some(entry => entry?.item?.type === 'user_message')) return false;
  let i = list.length - 1;
  while (i >= 0 && list[i]?.item?.type === 'tool_call') i--;
  return i >= 0 && i < list.length - 1 && list[i]?.item?.type === 'assistant_message' && lastReplyIndex(list) < 0;
}

// The model's last reply after the turn's prompt. A missing timeline method is no reply. A read that throws is not.
export function finalReplyText(entries) {
  const list = entries ?? [];
  let start = 0;
  for (let i = list.length - 1; i >= 0; i--) {
    if (list[i]?.item?.type === 'user_message') { start = i + 1; break; }
  }
  for (let i = list.length - 1; i >= start; i--) {
    const text = list[i]?.item?.type === 'assistant_message' ? list[i].item.text : '';
    if (typeof text === 'string' && text.trim()) return text;
  }
  return '';
}

// A terminal whose end was a provider that became unavailable. New terminals carry `provider_unavailable`. One written
// before that flag existed has it from its shape: `notificationEvents` ends a worker as `error` only for status `error`,
// attention `error` or `providerUnavailable`, so an `error` terminal seen in neither of the first two was the third.
// A terminal with no status recorded says nothing either way.
function providerUnavailableTerminal(terminal) {
  if (terminal?.provider_unavailable === true) return true;
  return terminal?.reason === 'error' && typeof terminal.status === 'string'
    && terminal.status !== 'error' && terminal.attentionReason !== 'error';
}

// What ended the worker, for the notice body when it left no final reply. The `State:` header names the same event; the
// sentence says what that event means, so a parent is never told a worker ended that did not. `unknown` is a catch-up
// for a receipt that holds no terminal: the registry has ended the dispatch, the watcher never saw how.
const WITHOUT_REPLY = 'The worker ended without a final reply.\n';
const END_UNKNOWN = 'unknown';
// What the dispatch registry ended a dispatch as (dispatch_registry._END_NOTICE_STATES; its test reads this constant).
// The Python side sends it with `notify_end` as `ended_as`, so a catch-up for a receipt that holds no terminal says
// what the registry recorded; anything else is `unknown`. It is the registry's record, not something the watch saw.
export const RECORDED_ENDS = Object.freeze(['completed', 'failed', 'canceled', 'create_failed']);
const recordedReason = state => `recorded as ${state}; the notification watch did not see the end`;
function recordedEnd(state) {
  return RECORDED_ENDS.includes(state) ? recordedReason(state) : END_UNKNOWN;
}
function endingSentence(reason, terminal, targetId) {
  const recorded = RECORDED_ENDS.find(state => reason === recordedReason(state));
  if (recorded)
    return `The dispatch registry recorded this dispatch as ${recorded}, but the notification watch did not see the end, and no final ` +
      `reply was read here. Check the worker with get_agent_status (agentId: ${targetId}).\n`;
  if (reason === 'worker unavailable') return 'Paseo no longer lists this worker (it was removed or archived); it left no final reply.\n';
  if (reason === 'closed') return 'Paseo closed this worker; it left no final reply.\n';
  if (reason === 'error') {
    if (providerUnavailableTerminal(terminal)) return "The worker's provider became unavailable; the worker left no final reply.\n";
    // The provider's message is printed above this sentence when the terminal has one.
    return terminal?.failure_code === TURN_FAILED_CODE ? 'The worker left no final reply.\n'
      : "The worker's turn ended in an error and the provider gave no message; it left no final reply.\n";
  }
  if (reason === 'finished') return 'The worker finished its turn without a final reply.\n';
  if (reason === WATCH_EXPIRED)
    return 'The notification watch expired before this worker was seen to end; check it with get_agent_status. It left no final reply that was read.\n';
  if (reason === NOT_LANDED_STATE) return "This dispatch's turn left no final reply.\n";
  if (reason === END_UNKNOWN)
    return 'This dispatch ended, but the notification watch did not see how: whether it finished, failed or was canceled is not known here. ' +
      `Check the worker with get_agent_status (agentId: ${targetId}).\n`;
  return WITHOUT_REPLY;
}

// The state a catch-up names for a record the watcher ended as superseded, sent only once the registry found no later
// turn of this parent that landed (dispatch_registry.due_end_notices): this dispatch's own end, as the body says.
const NOT_LANDED_STATE = 'ended; no later turn of this parent landed on this worker';
const NOT_LANDED = "A later dispatch took this worker's labels, but AgentCompass recorded no turn of it from this " +
  "parent that landed on this worker, so this is this dispatch's own end.\n";

export function reportSection(dispatchId, text, whenEmpty = WITHOUT_REPLY) {
  if (!text) return whenEmpty;
  if (text.length <= REPORT_INLINE_LIMIT) return `Final reply:\n${text}\n`;
  const file = path.join(path.dirname(notificationFile(dispatchId)), `${dispatchId}.report.txt`);
  fs.mkdirSync(path.dirname(file), {recursive: true});
  fs.writeFileSync(file, text, {mode: 0o600});
  return `Final reply is ${text.length} characters. Full text: ${file}\nSummary:\n${cutText(text, REPORT_SUMMARY_LIMIT)}\n`;
}

// The tail of the worker's timeline.
async function loadTimeline(client, agentId) {
  if (!client || typeof client.fetchAgentTimeline !== 'function') return [];
  let page;
  try {
    page = await client.fetchAgentTimeline(agentId, {direction: 'tail', limit: RETRY_TIMELINE_LIMIT, projection: 'canonical'});
  } catch (error) {
    const unread = new Error('timeline_unavailable');
    unread.code = 'timeline_unavailable';
    unread.cause = error;
    throw unread;
  }
  return page?.entries ?? [];
}

async function loadFinalReply(client, agentId) {
  return finalReplyText(await loadTimeline(client, agentId));
}

async function noticeBody(client, record, event) {
  const targetId = record.agent_id ?? record.dispatch_id;
  if (event.reason === CREATE_FAILED)
    return isResumedRecord(record)
      ? 'Paseo never bound this resumed turn to the worker within its send window, so no turn can start from this dispatch; it is safe to roll again.'
      : 'Paseo created no worker for this dispatch and none can appear later; it is safe to roll this brief again.';
  if (event.reason === WORKER_REMOVED)
    return 'Paseo created this worker and it was removed before this dispatch observed it. It may have done part of the work: check that before rolling this brief again.';
  if (event.reason === RETRY_STUCK) return retryStuckText(record.terminal, targetId);
  if (event.reason === UNDELIVERED)
    return `This worker carries this dispatch's labels, but its turn has not landed within the lease. Check it with get_agent_status ` +
      `(agentId: ${targetId}). If it should not do this work any more, release this dispatch. A finish is still reported if the turn lands.`;
  if (event.key !== 'terminal') return 'A permission is waiting. Use get_agent_status for the request.\n';
  const classifier = record.terminal?.failure_code === TURN_FAILED_CODE
    ? `The worker's turn ended with this error: ${record.terminal.provider_message}\nAgentCompass's classifier ` +
      'reads it: when it is the provider refusing the model or the account, that is held out of dispatch; an ' +
      "error of the worker's own work or of this task's input holds nothing.\n" : '';
  // Sent only by a catch-up: the registry found no turn of the later dispatch that landed (dispatch_registry
  // .due_end_notices), so the worker's latest reply is still this dispatch's.
  const notLanded = event.reason === NOT_LANDED_STATE ? NOT_LANDED : '';
  return classifier + notLanded + reportSection(record.dispatch_id, await loadFinalReply(client, targetId),
    endingSentence(event.reason, record.terminal, targetId));
}

// One text for the watcher's send and for a catch-up send. The final reply is in it; the parent is not sent to read it elsewhere.
export async function composeNotice(client, record, event) {
  const targetId = record.agent_id ?? record.dispatch_id;
  const note = attemptsNote(notificationFile(record.dispatch_id));
  const root = record.fallback?.root_dispatch_id ?? note?.root_dispatch_id;
  const attempts = record.fallback?.lines ?? note?.lines;
  const final = event.key === 'terminal' && NOTHING_RUNS.has(record.fallback?.result)
    && record.fallback?.text;
  const attemptsText = !final && Array.isArray(attempts) && attempts.length > 1 && event.key === 'terminal'
    ? `Attempts:\n${attempts.map(line => `- ${line}`).join('\n')}\n` : '';
  let body;
  try {
    body = final ? record.fallback.text : attemptsText + await noticeBody(client, record, event);
  } catch (error) {
    if (error?.code === 'timeline_unavailable') return null;
    throw error;
  }
  return `[AgentCompass worker notification]\nDispatch: ${root ?? record.dispatch_id}\n` +
    (root && root !== record.dispatch_id ? `Attempt dispatch: ${record.dispatch_id}\n` : '') +
    `Worker: ${targetId}\nState: ${final ? record.fallback.result : event.reason}\n` +
    await continuationVerdict(targetId, process.env,
      record.terminal?.failure_code === TURN_FAILED_CODE && event.key === 'terminal' ? record.dispatch_id : null) + '\n' + body;
}

// The tail page, and older pages back to this turn's prompt only while the tail ends in tool calls whose start rows
// are not in it yet (endedOnReply).
async function turnReplied(client, agentId) {
  try {
    let page = await client.fetchAgentTimeline(agentId, {direction: 'tail', limit: RETRY_TIMELINE_LIMIT, projection: 'canonical'});
    let entries = page?.entries ?? [];
    while (closesBeyondPage(entries) && page?.hasOlder && page.startCursor) {
      page = await client.fetchAgentTimeline(agentId, {direction: 'before', cursor: page.startCursor,
        limit: TIMELINE_PAGE, projection: 'canonical'});
      entries = [...(page?.entries ?? []), ...entries];
    }
    return endedOnReply(entries);
  } catch { return false; }
}

export function providerRetry(entry) {
  const item = entry?.item, at = Date.parse(entry?.timestamp ?? '');
  if (!item || !Number.isFinite(at)) return null;
  if (item.type === 'error' && typeof item.message === 'string') {
    const found = RETRY_TEMPLATE.exec(item.message);
    return found ? {attempt: Number(found[1]), message: found[2] ?? null, next: null, at} : null;
  }
  const meta = item.metadata;
  if (item.type === 'tool_call' && meta?.source === 'omp_auto_retry_start' && Number.isInteger(meta.attempt)) {
    const delay = Number(meta.delayMs);
    return {attempt: meta.attempt, message: typeof item.detail?.text === 'string' ? item.detail.text : null,
      next: Number.isFinite(delay) && delay >= 0 ? new Date(at + delay).toISOString() : null, at};
  }
  return null;
}

// The retries at the end of the turn's timeline, newest first, back to the first item that is anything else. Any such
// item (text, reasoning, a tool call, the turn's prompt) is progress, or the start of this turn.
export function retryStreak(entries) {
  const streak = [];
  for (let i = (entries ?? []).length - 1; i >= 0; i--) {
    const retry = providerRetry(entries[i]);
    if (!retry) break;
    streak.push(retry);
  }
  return streak.length ? {newest: streak[0], oldest: streak[streak.length - 1], count: streak.length} : null;
}

export function retryIsStuck(streak, now) {
  if (!streak) return false;
  return now - streak.oldest.at >= RETRY_STUCK_MS && Math.max(streak.newest.attempt, streak.count) >= RETRY_STUCK_ATTEMPTS;
}

// Whether the turn did anything before it started retrying: back from the retries to the turn's prompt, any other item
// is work. A page that ends before the prompt with older items beyond it is taken as having worked.
export function workedBeforeRetrying(entries, streak, hasOlder) {
  for (let i = (entries ?? []).length - (streak?.count ?? 0) - 1; i >= 0; i--) {
    if (entries[i]?.item?.type === 'user_message') return false;
    if (entries[i]?.item) return true;
  }
  return Boolean(hasOlder);
}

// The terminal record of a worker stuck in provider retry, or null. A timeline that cannot be read says nothing.
export async function stuckProviderRetry(client, agentId, now) {
  let page;
  try {
    page = await client.fetchAgentTimeline(agentId, {direction: 'tail', limit: RETRY_TIMELINE_LIMIT, projection: 'canonical'});
  } catch { return null; }
  const streak = retryStreak(page?.entries);
  if (!retryIsStuck(streak, now)) return null;
  const message = streak.newest.message ?? streak.oldest.message;
  return {reason: RETRY_STUCK, failure_code: RETRY_STUCK_CODE,
    partial_work: workedBeforeRetrying(page.entries, streak, page.hasOlder),
    provider_message: typeof message === 'string' ? cutText(message, RETRY_MESSAGE_LIMIT) : null,
    next: streak.newest.next, attempts: Math.max(streak.newest.attempt, streak.count),
    retrying_since: new Date(streak.oldest.at).toISOString(), at: new Date(now).toISOString()};
}

function retryStuckText(terminal, targetId) {
  const head = `Its provider kept retrying one request without progress (${terminal?.attempts ?? '?'} attempts since ` +
    `${terminal?.retrying_since ?? '?'}). Provider message: ${terminal?.provider_message ?? '(none)'}\n` +
    'AgentCompass holds that model (or its whole account) out of dispatch.\n';
  if (terminal?.cancelled === false)
    return head + `Stopping the worker failed, so it may still be running and may resume once the provider recovers: ` +
      `stop it with cancel_agent (agentId: ${targetId}) and check what it did before rolling this brief again.`;
  if (terminal?.partial_work)
    return head + `AgentCompass stopped the turn. The worker had already done part of the work (it is stopped, not ` +
      `removed): check its activity (get_agent_activity, agentId: ${targetId}) and its worktree before rolling this ` +
      'brief again; the router will pick another model.';
  return head + 'AgentCompass stopped the turn before the worker did any work; roll this brief again and the router ' +
    'picks another model.';
}

export function agentResumed(agent, record) {
  if (!agent || agent.archivedAt || agent.providerUnavailable || agent.attentionReason === 'error') return false;
  if (record?.terminal?.cancelled === false) return false;
  if (agent.status === 'running' || agent.status === 'initializing') return true;
  if (agent.status === 'idle' && (agent.pendingPermissions?.length || agent.attentionReason === 'permission')) return true;
  const failedAt = Date.parse(record?.terminal?.at ?? '');
  return agent.status === 'idle' && Number.isFinite(failedAt)
    && typeof agent.lastUserMessageAt === 'string' && Date.parse(agent.lastUserMessageAt) > failedAt;
}

// Records whose in-memory status moved to DONE before `persist()` succeeded: a retry poll must still persist before exiting.
const unpersistedDone = new WeakSet();
const RECEIPT_ENDED = 'notification_receipt_ended';
const terminalReceipt = record => record && (DONE.has(record.status) || record.delivered?.includes('terminal'));

const RECEIPT_CHANGED = 'notification_receipt_changed';
// A receipt no catch-up sends from any more. `delivery_failed` and a `continued` claim are still a catch-up's to send.
const endedReceipt = record => Boolean(record && (record.delivered?.includes('terminal') || (DONE.has(record.status)
  && record.status !== 'delivery_failed' && !(record.status === 'continued' && record.continued_by))));

// Runs `write` on the receipt as it is on disk, under a lock held for no await: a catch-up and a starting watcher read and
// replace it as one step. Not the watcher's `.lock`, which is held while its settle runs a catch-up. Null when another
// process holds it.
function withReceipt(file, write) {
  const gate = `${file}.write`;
  const claim = enterRecovery(gate);
  if (claim === null) return null;
  try { return {value: write(readRecord(file))}; }
  finally { leaveRecovery(gate, claim); }
}

// A starting watcher's first save. A catch-up may have written the receipt since the watcher read it (it writes only
// while no live watcher is named there), so that write is taken over. False when the receipt has ended.
export async function takeReceipt(file, record) {
  for (;;) {
    const taken = withReceipt(file, current => {
      // The receipt as it is on disk, a catch-up's claim and its pending notice (with a conflict it recorded) included.
      Object.assign(record, current);
      if (!current?.catchup) delete record.catchup;
      record.pid = process.pid;
      if (terminalReceipt(current)) return false;
      if (fs.existsSync(`${file}.creation-failed`)) record.status = 'creation_failed';
      saveRecord(file, record);
      return true;
    });
    if (taken) return taken.value;
    await pause(20);
  }
}

// A watcher owns its in-memory record only until the receipt has ended elsewhere.
function retainTerminalReceipt(record, read) {
  const current = read?.();
  if (!terminalReceipt(current)) return false;
  Object.assign(record, current);
  return true;
}

// This small step is also used by tests with an SDK fake. Persist the pending
// message before sending: a lost acknowledgment retries the same messageId.
export async function notificationStep(client, record, persist, now = Date.now(),
  fallback = fallbackArgv() ? defaultFallback : null, read = null) {
  if (retainTerminalReceipt(record, read)) return true;
  // A catch-up that is sending or deciding this notice holds it: nothing here sends or decides it until it settles. A
  // key conflict it recorded stays recorded.
  const disk = read?.();
  const inflight = disk ? disk.catchup : record.catchup;
  if (await catchupActive(inflight)) return false;
  if (disk && !disk.catchup) delete record.catchup;
  if (disk?.pending?.conflicted && record.pending) record.pending.conflicted = true;
  // A notice Paseo answered with a key conflict is decided by the parent's timeline alone: no later dispatch, parent
  // state or continuation changes what was already sent under its id.
  const conflictedEnd = record.pending?.key === 'terminal' && record.pending.conflicted === true;
  const finish = update => {
    update();
    unpersistedDone.add(record);
    persist();
    unpersistedDone.delete(record);
    return true;
  };
  if (DONE.has(record.status)) {
    if (unpersistedDone.has(record)) {
      persist();
      unpersistedDone.delete(record);
    }
    return true;
  }
  const targetId = record.agent_id ?? record.dispatch_id;
  // A transient failure's same-model retry is scheduled (dispatch_fallback.Chain.schedule): wait until it is due,
  // unless the parent resumed this worker in the meantime, which retires the retry at once.
  const waiting = !record.pending && (record.fallback?.status === 'scheduled' || record.fallback?.status === 'waiting');
  let prefetched;
  if (!record.pending && record.fallback?.status === 'scheduled' && Date.parse(record.fallback.retry_at) > now) {
    prefetched = await client.fetchAgent(targetId).then(found => found?.agent, () => null);
    if (!agentResumed(prefetched, record)) return false;
  }
  let event;
  if (!record.pending) {
    const expired = now >= record.deadline;
    // Past the watch there is nothing left to decide from these, and one that cannot be read must not hold back the notice.
    let agent = prefetched !== undefined ? prefetched : expired
      ? await client.fetchAgent(targetId).then(found => found?.agent, () => null)
      : (await client.fetchAgent(targetId))?.agent;
    if (!expired && !agent && !record.agent_id && typeof client.fetchAgents === 'function') {
      const page = await client.fetchAgents({filter: {labels: {'router.dispatch_id': record.dispatch_id},
        includeArchived: true}, page: {limit: 2}});
      const entries = page?.entries ?? [];
      if (entries.length === 1) {
        const id = entries[0]?.agent?.id ?? entries[0]?.id;
        if (id) agent = (await client.fetchAgent(id))?.agent;
      }
    }
    const creation = !expired && !agent && !record.seen && !record.agent_id
      ? await creationRecord(client, record.dispatch_id) : undefined;
    // Read the record, then the agent it names: a create that got this far between the two reads is not "removed".
    if (creation?.agent_id) agent = (await client.fetchAgent(creation.agent_id))?.agent;
    if (agent?.id && !record.agent_id && agent.id !== record.dispatch_id
        && agent.labels?.['router.dispatch_id'] === record.dispatch_id) {
      record.created_agent = true;
      record.agent_id = agent.id;
    }
    const agentId = agent?.id ?? record.agent_id ?? record.dispatch_id;
    const events = expired
      ? [{key: 'terminal', reason: WATCH_EXPIRED}]
      : notificationEvents(agent, record, now, creation);
    // A running worker bound to this dispatch whose provider keeps retrying without progress is stopped here: the
    // terminal is saved before the cancel, so the stop's idle state can never read as a finish.
    const label = agent?.labels?.['router.dispatch_id'];
    const matchesUnlabeled = Object.prototype.hasOwnProperty.call(record, 'bound_unlabeled_from')
      && (label ?? '') === record.bound_unlabeled_from;
    const bound = agent && (label === record.dispatch_id || matchesUnlabeled
      || !record.agent_id || record.agent_id === record.dispatch_id);
    if (!events.length && !record.terminal && bound && agent.status === 'running') {
      const stuck = await stuckProviderRetry(client, agentId, now);
      if (stuck) {
        record.terminal = {...stuck, status: agent.status, attentionReason: agent.attentionReason ?? null};
        persist();
        // Retried once at once; a cancel that still fails is said to the parent, never reported as stopped.
        record.terminal.cancelled = await client.cancelAgent(agentId).then(() => true,
          () => client.cancelAgent(agentId).then(() => true, () => false));
        events.push({key: 'terminal', reason: RETRY_STUCK});
      }
    }
    event = events.find(event => !record.delivered.includes(event.key) && !record.skipped_notices?.includes(event.key));
    // The first terminal sighting is the outcome. The registry reads it, because Paseo later closes an
    // idle finished worker or fails it on a plugin reload, and a late observation would see only that.
    if (event?.key === 'terminal' && !record.terminal)
      record.terminal = {reason: event.reason, status: agent?.status ?? null,
        attentionReason: agent?.attentionReason ?? null, at: new Date(now).toISOString(),
        ...(event.reason === CREATE_FAILED && creation?.phase === 'failed' && !creation.outcome_unknown
          ? {failure_class: creation.failure_class,
             ...(creation.failure_code ? {failure_code: creation.failure_code} : {}),
             ...(creation.provider_message ? {provider_message: creation.provider_message} : {})} : {}),
        ...(event.reason === 'error' ? turnFailure(agent, record) : {}),
        ...(event.reason === 'error' && agent?.providerUnavailable ? {provider_unavailable: true} : {}),
        ...(event.reason === 'finished' ? {replied: await turnReplied(client, agentId)} : {})};
    // A failed attempt goes to AgentCompass first: it retries or relaunches the brief, and only a final state reaches
    // the parent. The terminal is saved first, because the step reads it through the registry's observation.
    if ((waiting || (event?.key === 'terminal' && FALLBACK_REASONS.has(event.reason))) && fallback
        && record.fallback?.status !== 'done') {
      record.fallback = {status: 'running', at: new Date(now).toISOString()};
      persist();
      const step = action => Promise.resolve(fallback(record, action)).catch(() => null);
      // A step that ended without an answer (its process exited, or its output could not be read) ended its claim with
      // it (the claim names the step's process: dispatch_registry.claim_held), so the same step runs once more and
      // takes the attempt over. Twice without an answer, the attempt is closed in the registry first (`abandon`:
      // not_relaunched), so this watcher's one notice and every later observation say the same.
      let outcome = await step('fallback') ?? await step('fallback');
      if (!outcome) outcome = await step('abandon');
      if (outcome?.action === 'pending') {   // another observer is relaunching it: look again next poll
        record.fallback = {status: 'waiting', at: new Date(now).toISOString()};
        persist();
        return false;
      }
      if (outcome?.action === 'scheduled') {
        // The same model is retried after its backoff: run the step again at retry_at, which starts it (or answers
        // with what another observer already did). The parent hears nothing until a final state.
        const due = Date.parse(outcome.retry_at);
        record.fallback = {status: 'scheduled', at: new Date(now).toISOString(),
          ...(Number.isFinite(due) ? {retry_at: new Date(due).toISOString()} : {})};
        if (Number.isFinite(due)) record.deadline = Math.max(record.deadline, due + RETRY_WATCH_MS);
        persist();
        return false;
      }
      record.fallback = {status: 'done', ...fallbackRecord(outcome)};
      if (outcome?.action === 'relaunched') return finish(() => { record.status = 'relaunched'; });
      if (outcome?.action === 'final' && (outcome.result === 'canceled' || outcome.result === 'resumed')) {
        return finish(() => { record.status = outcome.result; });
      }
      if (!event && record.terminal?.reason) event = {key: 'terminal', reason: record.terminal.reason};
      persist();
    }
  }
  // A parent reply while this watcher was still running owns the end message (notifyOnFinish). Permission notices
  // are not that end. A terminal notice already composed is dropped at the send point once the continuation is known.
  if (!record.pending && event?.key === 'terminal') await noteContinuation(client, record);
  if (!record.pending && event?.key === 'terminal' && record.continued) {
    return finish(() => { record.status = 'continued'; });
  }
  // A later dispatch on the worker: stop here and leave the notice to the registry's decision (continuedClaim).
  if (!conflictedEnd && (event?.key === 'terminal' || record.pending?.key === 'terminal')) {
    const later = await continuedClaim(client, record);
    if (later) {
      return finish(() => {
        record.status = 'continued';
        record.continued_by = later;
      });
    }
  }
  if (!conflictedEnd && parentGone((await client.fetchAgent(record.parent_id))?.agent)) {
    return finish(() => { record.status = 'parent_unavailable'; });
  }
  if (!record.pending) {
    if (event) {
      // Keep the terminal available for ordinary settlement even if notice delivery fails.
      if (event.key === 'terminal' && record.terminal?.failure_code === TURN_FAILED_CODE) persist();
      const text = await composeNotice(client, record, event);
      // A timeline that could not be read is not an empty reply. Leave the record and try on the next poll.
      if (typeof text !== 'string') return false;
      record.pending = {...event, messageId: noticeMessageId(record.dispatch_id, event.key), text,
        saved_at: new Date(now).toISOString()};
    }
    persist();
  }
  if (record.pending?.key === 'terminal' && !conflictedEnd) {
    await noteContinuation(client, record);
    if (record.continued) {
      return finish(() => {
        record.pending = null;
        record.status = 'continued';
      });
    }
  }
  if (!record.pending) return false;
  const result = await deliverNotice(client, record, persist, now);
  if (result.outcome === 'waiting') return false;
  if (record.pending.key !== 'terminal') {
    if (result.outcome === 'undelivered') (record.skipped_notices ??= []).push(record.pending.key);
    else record.delivered.push(record.pending.key);
    record.pending = null;
    persist();
    return false;
  }
  return finish(() => settleTerminal(record, result, 'watcher'));
}

// The one catch-up send. The message id is derived here (noticeMessageId), never taken from the caller, and matches the
// watcher's terminal id. The answer carries the id the notice ended on; `outcome` says how a send after an earlier
// attempt's unknown outcome ended: `found` in the parent's timeline (nothing sent), `resent` under the next derived id,
// or `undelivered` (error `notice_undelivered`: its ids are used up and nothing more is sent). A receipt that claims a
// later dispatch (`continued_by`) is sent here: the registry calls this only when that dispatch did not land.
export async function notifyEnd(client, input, now = Date.now()) {
  let file;
  try { file = notificationFile(input.dispatch_id); }
  catch { return {ok: false, error: 'notification_unavailable'}; }
  const record = readRecord(file);
  if (!record) return {ok: false, error: 'notification_unavailable'};
  if (input.parent_id && record.parent_id !== input.parent_id)
    return {ok: false, error: 'notification_parent_mismatch'};
  // Until it claims the notice (`save('claim')`), every save replaces only the receipt this catch-up read or wrote last:
  // anything else wrote in between, and nothing more is sent or saved here. The claim names this catch-up on the receipt
  // (`catchup`) for its send and the look-ups after it; meanwhile a watcher may take the receipt (takeReceipt keeps the
  // claim), so an owned save needs only the claim still on it and the receipt not ended, and keeps the watcher's PID.
  let seen = JSON.stringify(record);
  const claim = {id: randomUUID(), pid: process.pid, started_at: Date.now()};
  let owned = false;
  const save = (mode = 'update') => {
    const saved = withReceipt(file, current => {
      if (owned) {
        if (!current || endedReceipt(current) || current.catchup?.id !== claim.id) return false;
        if (current.pid !== undefined) record.pid = current.pid;
      } else if (JSON.stringify(current) !== seen) return false;
      if (mode === 'claim') record.catchup = claim;
      else if (mode === 'release' || endedReceipt(record)) delete record.catchup;
      else if (owned) record.catchup = claim;
      saveRecord(file, record);
      if (mode === 'claim') {
        activeCatchups.add(claim.id);
        owned = true;
      }
      seen = JSON.stringify(record);
      return true;
    });
    if (!saved?.value) throw new BridgeError(RECEIPT_CHANGED);
  };
  try { return await catchUp(client, file, input, record, save, now); }
  catch (error) {
    if (error?.message !== RECEIPT_CHANGED) throw error;
    const current = readRecord(file);
    return endedReceipt(current) ? alreadyNotice(current, current.delivered ?? []) : {ok: false, error: 'receipt_changed'};
  } finally {
    activeCatchups.delete(claim.id);
    // A catch-up that stopped holding its claim (a send that threw) takes it off the receipt; best effort, since a
    // claim of a process that ended, or past CATCHUP_CLAIM_MS, holds nothing anyway.
    if (owned) {
      try {
        withReceipt(file, current => {
          if (current?.catchup?.id !== claim.id) return false;
          const {catchup: _released, ...rest} = current;
          saveRecord(file, rest);
          return true;
        });
      } catch { /* the claim lapses */ }
    }
  }
}

async function catchUp(client, file, input, record, save, now) {
  const delivered = Array.isArray(record.delivered) ? record.delivered : [];
  record.delivered = delivered;
  const claimed = record.status === 'continued' && typeof record.continued_by === 'string';
  // `delivery_failed` is the watcher stopping, not a delivery. Anything else in DONE was a decision not to send.
  if (record.status === 'delivered' || delivered.includes('terminal')
      || (DONE.has(record.status) && record.status !== 'delivery_failed' && !claimed))
    return alreadyNotice(record, delivered);
  // Another catch-up is sending or deciding this notice: what it ends on is the receipt's.
  if (await catchupActive(record.catchup)) return {ok: false, error: 'receipt_changed'};
  // A watcher still running this attempt's fallback holds the receipt in memory and writes it back: writing here would
  // be overwritten, and the fallback may still relaunch the brief. The registry does not ask then
  // (dispatch_registry._chain_hold); this refuses it if it does, and the notice stays due.
  if (FALLBACK_OPEN.has(record.fallback?.status) && await watcherAlive(file, record))
    return {ok: false, error: 'fallback_pending'};
  // The watcher is the only writer while it can still observe or deliver. A
  // registry terminal alone is not permission to race its pending message.
  if (!DONE.has(record.status) && await watcherAlive(file, record)) return {ok: false, error: 'watcher_pending'};
  if (claimed) {
    delete record.continued;
    delete record.continued_by;
    record.status = 'watching';
  }
  const pendingEnd = record.pending?.key === 'terminal' && typeof record.pending.text === 'string' && record.pending.text
    ? record.pending : null;
  // A notice Paseo answered with a key conflict is decided by the parent's timeline alone (deliverNotice sends nothing):
  // neither a continuation nor a parent archived since then changes what was sent under its id.
  if (pendingEnd?.conflicted !== true) {
    await noteContinuation(client, record);
    if (record.continued) {
      if (record.pending?.key === 'terminal') record.pending = null;
      record.status = 'continued';
      save('release');
      return {ok: true, sent: false, already: true, evidence: 'skipped', skipped: 'continued'};
    }
    const parent = (await client.fetchAgent(record.parent_id))?.agent;
    if (parentGone(parent)) {
      record.status = 'parent_unavailable';
      save('release');
      return {ok: true, sent: false, error: 'parent_unavailable'};
    }
    const text = pendingEnd?.text || await composeNotice(client, record, {key: 'terminal', reason: await catchUpReason(client, record, input)});
    if (typeof text !== 'string') return {ok: false, error: 'timeline_unavailable'};
    await noteContinuation(client, record);
    if (record.continued) {
      record.pending = null;
      record.status = 'continued';
      save('release');
      return {ok: true, sent: false, already: true, evidence: 'skipped', skipped: 'continued'};
    }
    record.pending = pendingEnd ?? {key: 'terminal', text, saved_at: new Date(now).toISOString()};
  }
  save('claim');
  const result = await deliverNotice(client, record, save, now);
  if (result.outcome === 'waiting') {
    save('release');
    return {ok: false, error: 'notice_resend_wait', message_id: result.messageId};
  }
  settleTerminal(record, result, 'catchup');
  save('release');
  const id = {message_id: result.messageId};
  if (result.outcome === 'undelivered') return {ok: true, sent: false, error: 'notice_undelivered', outcome: 'undelivered', ...id};
  if (result.outcome === 'found' || result.outcome === 'native')
    return {ok: true, sent: false, already: true, evidence: 'delivered', outcome: result.outcome, ...id};
  return {ok: true, sent: true, ...id, ...(result.outcome === 'resent' ? {outcome: 'resent'} : {})};
}

// One message to a parent that is not about a dispatch of its own: sent once under the caller's id, which Paseo
// records it by. When Paseo answers that the outcome of that id is unknown, the parent's timeline says whether it
// arrived. The next id, when it did not, is the caller's (dispatch_flow.deliver_notice).
export async function sendNotice(client, input, now = Date.now()) {
  if (typeof input.parent_id !== 'string' || !input.parent_id.trim() || input.parent_id === 'top-level'
      || typeof input.text !== 'string' || !input.text || typeof input.message_id !== 'string'
      || !/^[0-9a-f]{64}$/.test(input.message_id)
      || !(input.earlier_ids ?? []).every(id => /^[0-9a-f]{64}$/.test(id))) throw new BridgeError('invalid_notice');
  const ids = [input.message_id, ...(input.earlier_ids ?? [])];   // the same notice under the ids it went out with before
  const parent = (await client.fetchAgent(input.parent_id))?.agent;
  if (parentGone(parent)) return {ok: true, sent: false, error: 'parent_unavailable'};
  const lookUp = () => noticeInTimeline(client, input.parent_id, ids, now - NOTICE_LOOKBACK_MS, input.text);
  const conflict = {ok: false, sent: false, error: KEY_CONFLICT, message_id: input.message_id};
  const answer = found => found.exact ? {ok: true, sent: false, already: true, message_id: found.id} : conflict;
  // A retry (check_first) first looks for its id: an earlier attempt whose outcome the caller never learned may have landed.
  const prior = input.check_first ? await lookUp() : null;
  if (prior) return answer(prior);
  try {
    await client.sendMessage(input.parent_id, input.text, parentNoticeSendOptions(client, input.message_id));
    return {ok: true, sent: true, message_id: input.message_id};
  } catch (error) {
    if (keyConflict(error)) {
      const result = await conflictedNotice(client, input.parent_id, ids, now - NOTICE_LOOKBACK_MS, input.text, input.message_id);
      return result.outcome === 'found' ? {ok: true, sent: false, already: true, message_id: result.messageId} : conflict;
    }
    if (!outcomeUnknown(error)) throw error;
  }
  const found = await lookUp();
  return found ? answer(found) : {ok: false, sent: false, error: OUTCOME_UNKNOWN, message_id: input.message_id};
}

// The reason a catch-up states for a receipt that holds no terminal. A worker Paseo answers it no longer has is
// `worker unavailable`, as a watcher would have said; a read that fails, or a worker still listed, leaves the
// registry's recorded ending (recordedEnd).
async function catchUpReason(client, record, input) {
  if (record.terminal?.reason === SUPERSEDED) return NOT_LANDED_STATE;
  if (record.terminal?.reason) return record.terminal.reason;
  try {
    const found = await client.fetchAgent(record.agent_id ?? record.dispatch_id);
    if (!found?.agent) return 'worker unavailable';
  } catch { /* an unread worker says nothing */ }
  return recordedEnd(input.ended_as);
}

function fileAgeMs(target) {
  try { return Date.now() - fs.statSync(target).mtimeMs; }
  catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
}

// Returns `''` when a fresh `.recovery` directory was created, the `claim-<slot>` path when an abandoned `.recovery`
// directory was taken over, or `null` when another live contender owns recovery right now.
export function enterRecovery(recovery) {
  try { fs.mkdirSync(recovery); return ''; }
  catch (error) { if (error.code !== 'EEXIST') throw error; }
  const recoveryAge = fileAgeMs(recovery);
  if (recoveryAge === null) {
    try { fs.mkdirSync(recovery); return ''; }
    catch (error) { if (error.code === 'EEXIST') return null; throw error; }
  }
  if (recoveryAge < LOCK_STEP_LIMIT_MS) return null;
  // Take over an abandoned `.recovery` directory atomically: contenders seeing the same stale directory race on
  // `claim-1` (`wx`), so at most one enters lock reclamation while `recovery` stays in place blocking newcomers.
  for (let slot = 1; ; slot++) {
    const claim = path.join(recovery, `claim-${slot}`);
    try {
      const fd = fs.openSync(claim, 'wx');
      try { fs.writeFileSync(fd, String(process.pid)); }
      finally { fs.closeSync(fd); }
      try {
        const now = new Date();
        fs.utimesSync(recovery, now, now);
      } catch {}
      return claim;
    } catch (error) {
      if (error.code === 'ENOENT') return null;
      if (error.code !== 'EEXIST') throw error;
      let raw = '';
      try { raw = retryBusySync(() => fs.readFileSync(claim, 'utf8')).trim(); }
      catch (readErr) {
        if (readErr.code === 'ENOENT') return null;
        throw readErr;
      }
      const holder = raw ? Number(raw) : 0;
      if (alive(holder)) return null;
      if (!raw) {
        const claimAge = fileAgeMs(claim);
        if (claimAge === null || claimAge < LOCK_STEP_LIMIT_MS) return null;
      }
    }
  }
}

export function leaveRecovery(recovery, claim = '') {
  if (claim) {
    try { retryBusySync(() => fs.unlinkSync(claim)); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
  let names;
  try { names = retryBusySync(() => fs.readdirSync(recovery)); }
  catch (error) { if (error.code === 'ENOENT') return; throw error; }
  for (const name of names) {
    const entry = path.join(recovery, name);
    if (entry === claim) continue;
    let raw = '';
    try { raw = retryBusySync(() => fs.readFileSync(entry, 'utf8')).trim(); }
    catch (error) {
      if (error.code === 'ENOENT') continue;
      throw error;
    }
    const holder = raw ? Number(raw) : 0;
    if (alive(holder)) continue;
    if (!raw) {
      const claimAge = fileAgeMs(entry);
      if (claimAge === null || claimAge < LOCK_STEP_LIMIT_MS) continue;
    }
    try { retryBusySync(() => fs.unlinkSync(entry)); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
  try { retryBusySync(() => fs.rmdirSync(recovery)); }
  catch (error) {
    // A contender that stated a stale `.recovery` before `utimesSync` may claim a slot right after `claim` is unlinked;
    // it now owns `recovery`, reads the live PID in `.lock`, steps back, and removes `recovery` when it leaves.
    if (error.code !== 'ENOENT' && error.code !== 'ENOTEMPTY' && error.code !== 'EEXIST') throw error;
  }
}

// A follow-up already has a host completion notice; observe the turn, not its parent's mailbox. The persisted gate
// baseline is from before send_agent_prompt, and the daemon must report a newer prompt under the very same binding.
export function followupEnding(agent, watched, now = Date.now()) {
  if (!agent || agent.id !== watched.agentId || agent.archivedAt
      || agent.labels?.['router.dispatch_id'] !== watched.dispatchId
      || agent.labels?.['router.parent_id'] !== watched.parentId) return {done: true};
  const prompt = Date.parse(agent.lastUserMessageAt ?? '');
  if (!(prompt > Date.parse(watched.baseline))) return {done: false};
  if (agent.activeTurn || agent.status === 'running' || agent.status === 'initializing' || agent.attentionReason === 'permission'
      || agent.pendingPermissions?.length) return {done: false};
  const at = Date.parse(agent.attentionTimestamp ?? '');
  if (!(at >= prompt && at <= now)) return {done: false};
  if (agent.status === 'error' || agent.attentionReason === 'error') {
    const failure = turnFailure(agent);
    if (failure.failure_code) return {done: true, receipt: {
      agent_id: watched.agentId, turn_at: new Date(prompt).toISOString(),
      terminal: {reason: 'error', at: new Date(at).toISOString(), ...failure},
    }};
    return {done: true};
  }
  return {done: agent.status === 'closed' || (agent.status === 'idle' && agent.attentionReason === 'finished')};
}

// Stream completions can still identify a successful turn after attention has been cleared. Only a
// terminal carrying the same ID as a post-baseline start is authoritative on this path.
export function followupStreamEnding(message, watched, state) {
  const m = message?.payload;
  const event = m?.event;
  if (message?.type !== 'agent_stream' || m.agentId !== watched.agentId || !event?.turnId) return null;
  const at = Date.parse(m.timestamp);
  if (!(at > Date.parse(watched.baseline))) return null;
  if (!state.turnId && event.type === 'turn_started') {
    state.turnId = event.turnId;
    state.startedAt = at;
  }
  if (event.turnId !== state.turnId || at < state.startedAt) return null;
  if (event.type === 'turn_completed' || event.type === 'turn_canceled') return {done: true};
  if (event.type !== 'turn_failed') return null;
  const failure = turnFailure({lastError: event.error});
  return {done: true, ...(failure.failure_code ? {receipt: {
    agent_id: watched.agentId, turn_at: new Date(state.startedAt).toISOString(),
    terminal: {reason: 'error', at: new Date(at).toISOString(), ...failure},
  }} : {})};
}

// Claim one detached observer per worker. A stale PID can be reclaimed under the same recovery
// protocol as the dispatch watcher. This lock is in the observer, not the pre-turn gate.
export function claimFollowupWatch(file, pid = process.pid) {
  const claim = enterRecovery(file + '.recovery');
  if (claim === null) return false;
  try {
    const owner = fs.existsSync(file) ? Number(retryBusySync(() => fs.readFileSync(file, 'utf8'))) : 0;
    if (alive(owner)) return false;
    retryBusySync(() => fs.writeFileSync(file, String(pid)));
    return true;
  } finally { leaveRecovery(file + '.recovery', claim); }
}

// The bridge has no classifier subprocess. A normal router/usage pass owns the durable handoff instead.
export function saveFollowupFailure(watched, receipt, root = process.env.ROUTER_STATE_DIR ?? path.join(os.homedir(), '.agent-compass')) {
  const folder = path.join(root, 'paseo-followup-failures');
  fs.mkdirSync(folder, {recursive: true});
  const id = createHash('sha256').update(JSON.stringify([watched.dispatchId, watched.agentId, receipt.turn_at])).digest('hex');
  saveRecord(path.join(folder, id + '.json'), {...receipt, dispatch_id: watched.dispatchId});
}

async function watchFollowup(dispatchId, agentId, parentId, baseline) {
  if (!dispatchId || !agentId || !parentId || !Number.isFinite(Date.parse(baseline))) return;
  const folder = path.dirname(notificationFile(dispatchId));
  fs.mkdirSync(folder, {recursive: true});
  const lock = path.join(folder, createHash('sha256').update(agentId).digest('hex') + '.followup.lock');
  if (!claimFollowupWatch(lock)) return;
  let client, subscription;
  const watched = {dispatchId, agentId, parentId, baseline};
  try {
    const stream = {};
    let candidate, ending, started = false, firstPrompt;
    const bindClient = async () => {
      const next = await createClient();
      const nextSub = next.subscribeAgentTimeline(agentId, message => {
        if (!candidate && !ending) candidate = followupStreamEnding(message, watched, stream) ?? undefined;
      });
      client = next;
      subscription = nextSub;
    };
    await bindClient();
    const startBy = Date.now() + CREATE_LIMIT_MS;
    // A later turn is observed for at most the existing lease, not a week after missed terminal evidence.
    const finishBy = Date.now() + RUN_LEASE_MS;
    while (!ending && Date.now() < (started ? finishBy : startBy)) {
      try {
        if (!client) await bindClient();
        if (!client.isConnected) await client.connect();
        const agent = (await client.fetchAgent({agentId, timeout: POLL_MS}))?.agent;
        if (!agent || agent.archivedAt || agent.labels?.['router.dispatch_id'] !== dispatchId
            || agent.labels?.['router.parent_id'] !== parentId) break;
        const prompt = Date.parse(agent.lastUserMessageAt ?? '');
        if (prompt > Date.parse(baseline)) {
          started = true;
          if (firstPrompt === undefined) firstPrompt = prompt;
          if (firstPrompt !== prompt) break; // This observer never consumes the next prompt's outcome.
          if (!stream.turnId && agent.activeTurn?.turnId) {
            stream.turnId = agent.activeTurn.turnId;
            stream.startedAt = prompt;
          }
        }
        if (candidate && started && (!stream.startedAt || prompt <= stream.startedAt)) {
          // Deduplicate both observation paths on the same host prompt timestamp.
          if (candidate.receipt) candidate.receipt.turn_at = new Date(prompt).toISOString();
          ending = candidate;
        } else {
          const snapshot = followupEnding(agent, watched);
          if (snapshot.done) ending = snapshot;
        }
      } catch {
        /* A transport outage is not a provider failure. Drop the old client so reconnect rediscovers rotated owner pipes. */
        try { subscription?.(); } catch {}
        subscription = undefined;
        if (client) {
          await client.close().catch(() => {});
          client = undefined;
        }
      }
      if (!ending) await pause(POLL_MS);
    }
    if (ending?.receipt) saveFollowupFailure(watched, ending.receipt);
  } finally {
    try { subscription?.(); await client?.close(); }
    finally { try { fs.unlinkSync(lock); } catch { /* the next owner can reclaim a stale PID */ } }
  }
}

async function watch(dispatchId, parentId, agentId, createDeadline) {
  const file = notificationFile(dispatchId), lock = `${file}.lock`;
  fs.mkdirSync(path.dirname(file), {recursive: true});
  let lockFd;
  try {
    lockFd = fs.openSync(lock, 'wx');
    fs.writeFileSync(lockFd, String(process.pid));
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    // Serialize stale-lock reclamation too: two concurrent observers must not
    // unlink a new watcher's lock after both saw the same dead predecessor.
    const recovery = `${lock}.recovery`;
    const claim = enterRecovery(recovery);
    if (claim === null) {
      // Another starter is reclaiming `lock` right now; `ensureNotification` waits for the published ready receipt.
      process.send?.({ready: true}); return;
    }
    try {
      const raw = fs.existsSync(lock) ? retryBusySync(() => fs.readFileSync(lock, 'utf8')).trim() : '';
      const owner = raw ? Number(raw) : 0;
      if (alive(owner)) {process.send?.({ready: true}); return;}
      if (!raw && fs.existsSync(lock)) {
        const lockAge = fileAgeMs(lock);
        if (lockAge !== null && lockAge < LOCK_STEP_LIMIT_MS) {process.send?.({ready: true}); return;}
      }
      if (fs.existsSync(lock)) retryBusySync(() => fs.unlinkSync(lock));
      try { lockFd = fs.openSync(lock, 'wx'); }
      catch (inner) {
        if (inner.code !== 'EEXIST') throw inner;
        process.send?.({ready: true}); return;
      }
      fs.writeFileSync(lockFd, String(process.pid));
    } finally { leaveRecovery(recovery, claim); }
  }
  let client;
  let record;
  try {
    const parsedDeadline = Date.parse(createDeadline);
    const isResume = Boolean(agentId && agentId !== dispatchId);
    const nowMs = Date.now();
    const createdMs = isResume && Number.isFinite(parsedDeadline)
      ? Math.min(nowMs, parsedDeadline - 240_000) : nowMs;
    record = readRecord(file) ?? {dispatch_id: dispatchId, parent_id: parentId,
      ...(isResume ? {agent_id: agentId} : {}),
      ...(isResume && Number.isFinite(parsedDeadline) ? {resume_deadline: parsedDeadline} : {}),
      deadline: nowMs + WATCH_LIMIT_MS, created_at: createdMs,
      creation_deadline: parsedDeadline || nowMs + CREATE_LIMIT_MS,
      status: 'watching', delivered: [], pending: null};
    if (isResume && !record.agent_id) record.agent_id = agentId;
    if (isResume && Number.isFinite(parsedDeadline) && !Number.isFinite(record.resume_deadline))
      record.resume_deadline = parsedDeadline;
    if (record.parent_id !== parentId) throw new BridgeError('notification_parent_mismatch');
    if (DONE.has(record.status)) {process.send?.({ready: true}); return;}
    record.pid = process.pid;
    // A poll's save must not write `watching` back over the creator's stop. That stop is what lets the
    // next create retire this process before starting another watcher for the same dispatch.
    // Each save reads and replaces the receipt as one step (withReceipt): a catch-up's live claim and a key conflict it
    // recorded are kept, and a receipt that ended elsewhere is never written over.
    const persist = () => {
      for (let attempt = 0; attempt < 125; attempt++) {
        const saved = withReceipt(file, current => {
          if (terminalReceipt(current)) {
            Object.assign(record, current);
            throw new BridgeError(RECEIPT_ENDED);
          }
          if (current && catchupActiveSync(current.catchup)) record.catchup = current.catchup;
          else delete record.catchup;
          if (current?.pending?.conflicted && record.pending) record.pending.conflicted = true;
          if (fs.existsSync(`${file}.creation-failed`)) record.status = 'creation_failed';
          saveRecord(file, record);
          return true;
        });
        if (saved) return;
        Atomics.wait(SLEEP_CELL, 0, 0, 20);
      }
      throw new BridgeError('record_unwritable');
    };
    // Resolve dependencies before acknowledging readiness, never launch a worker
    // whose notifier cannot even load the SDK.
    client = await createClient();
    if (!await takeReceipt(file, record)) {process.send?.({ready: true}); return;}
    process.send?.({ready: true});
    if (process.connected) process.disconnect();
    while (Date.now() < record.deadline + CREATE_LIMIT_MS) {
      try {
        // The creator can receive an authoritative failure while we are polling.
        // Stop only this dispatch's watcher, without replacing its receipt.
        if (fs.existsSync(`${file}.creation-failed`)) {
          record.status = 'creation_failed'; persist(); return;
        }
        if (!client) client = await createClient();
        if (!client.isConnected) await client.connect();
        if (await notificationStep(client, record, persist, Date.now(), undefined, () => readRecord(file))) return;
        if (fs.existsSync(`${file}.creation-failed`)) {
          record.status = 'creation_failed'; persist(); return;
        }
      } catch (error) {
        if (error?.message === RECEIPT_ENDED) return;
        // Do not persist SDK errors: they may contain prompts or credentials.
        if (client) {
          await client.close().catch(() => {});
          client = undefined;
        }
      }
      await pause(POLL_MS);
    }
    record.status = 'delivery_failed'; persist();
  } catch (error) {
    if (error?.message !== RECEIPT_ENDED) throw error;
  } finally {
    // The receipt is already on disk. Settle while this lock is still held, then unlock even if settle fails.
    try { await settleBeforeExit(record); } catch { /* a failed settle must not keep the lock */ }
    if (client) await client.close().catch(() => {});
    fs.closeSync(lockFd);
    if (fs.existsSync(lock)) retryBusySync(() => fs.unlinkSync(lock));
  }
}

// A fixed vocabulary for a definitive create failure: the class tells the router whether the whole account (its provider
// never came up), only this model, or the request itself failed. Only a provider's or the daemon's own fields decide
// here; no word of the text is read. A failure no field names is `unknown`, and its text goes to the router as
// `provider_message` (creationFailureText), whose System-One classifier reads it (provider_retry.classify_scope).
const INACTIVE_CODES = new Set(['subscription_inactive', 'subscription_expired', 'subscription_canceled',
  'subscription_cancelled', 'plan_expired', 'plan_inactive', 'payment_required', 'payment_failed']);
const REQUEST_FAILURE_CODES = new Set([
  'directory_not_found', 'source_required', 'unknown_project', 'archived_project',
  'branch_already_checked_out', 'missing_checkout_target', 'unknown_branch',
  'workspace_not_found', 'unknown_workspace', 'invalid_request', 'invalid_argument',
]);
const MODEL_UNAVAILABLE_CODES = new Set([
  'invalid_model', 'model_not_found', 'unknown_model', 'unsupported_model', 'model_unavailable',
]);
const PROVIDER_UNAVAILABLE_CODES = new Set([
  'provider_unavailable', 'provider_disabled', 'provider_not_ready', 'not_authenticated', 'auth_failed',
]);
const PROVIDER_TIMEOUT_CODES = new Set(['provider_refresh_timeout']);
const QUOTA_CODES = new Set([
  'quota_exceeded', 'rate_limited', 'rate_limit_exceeded', 'insufficient_quota', 'usage_limit_reached',
]);

export function canonicalPath(value) {
  if (typeof value !== 'string' || !value.trim()) return null;
  const trimmed = value.trim();
  if (/^[A-Za-z]:[\\/]/.test(trimmed)) {
    const full = process.platform === 'win32' ? path.resolve(trimmed) : trimmed;
    const unified = full.replace(/\\/g, '/');
    const drive = unified.slice(0, 2).toLowerCase();
    const rest = path.posix.normalize(unified.slice(2));
    const clean = rest.length > 1 ? rest.replace(/\/+$/, '') : rest;
    return `${drive}${clean}`.toLowerCase();
  }
  const resolved = path.resolve(trimmed).replace(/\\/g, '/');
  const clean = resolved.length > 1 ? resolved.replace(/\/+$/, '') : resolved;
  return process.platform === 'win32' ? clean.toLowerCase() : clean;
}

function samePath(a, b) {
  const left = canonicalPath(a), right = canonicalPath(b);
  return Boolean(left && right && left === right);
}

function isStrictAncestorPath(ancestor, child) {
  const anc = canonicalPath(ancestor), kid = canonicalPath(child);
  if (!anc || !kid || anc === kid) return false;
  const prefix = anc.endsWith('/') ? anc : `${anc}/`;
  return kid.startsWith(prefix);
}

export function subscriptionLapsed(code, status) {
  return status === 402 || INACTIVE_CODES.has(String(code ?? '').trim().toLowerCase());
}

// Why this session is no worker's parent, from the agent record alone; null when it can be one. The daemon resolves a
// creation's caller among its loaded agents and its stored ones that are not archived (server 0.18
// `resolveCreationCaller`), so an archived parent that is not loaded is refused there with a message of no code; one
// that happens to be loaded is accepted, but an archived session runs no turn until it is unarchived, so a worker's
// notice would wake nobody. Read here, the caller learns which of the two it is and nothing is sent.
export function parentRefusal(agent) {
  if (!agent) return 'parent_agent_not_found';
  return agent.archivedAt ? 'parent_agent_archived' : null;
}

export function creationFailureClass(creation) {
  const rawCode = typeof creation?.errorCode === 'string' ? creation.errorCode.trim().toLowerCase() : '';
  // Paseo's toWorktreeWireError converts any Error without a worktree code (including "Workspace ... not found")
  // into errorCode: "unknown"; that sentinel is not a provider error code.
  const code = rawCode === 'unknown' ? '' : rawCode;
  if (creation?.failedStage === 'workspace' || (code && REQUEST_FAILURE_CODES.has(code))) return 'request_invalid';
  if (subscriptionLapsed(code, creation?.statusCode)) return 'subscription_inactive';
  if (code && PROVIDER_TIMEOUT_CODES.has(code)) return 'provider_refresh_timeout';
  if (code && PROVIDER_UNAVAILABLE_CODES.has(code)) return 'provider_unavailable';
  if (code && QUOTA_CODES.has(code)) return 'quota';
  if (code && MODEL_UNAVAILABLE_CODES.has(code)) return 'model_unavailable';
  return 'unknown';
}

// The text of a create failure no field names (`unknown`), cut like a failed turn's (turnFailure): the router's
// classifier reads it and the caller's answer quotes it. Nothing for a failure a field names.
export function creationFailureText(creation) {
  if (creationFailureClass(creation) !== 'unknown') return {};
  const text = typeof creation?.error === 'string' ? creation.error.trim() : '';
  return text ? {provider_message: cutText(text, RETRY_MESSAGE_LIMIT)} : {};
}

// The provider's own error code as the daemon recorded it (a plugin's ProviderActionError code, e.g. INVALID_MODEL).
// Paseo's generic wire fallback `errorCode: "unknown"` is stripped here so only real structured codes leave the bridge.
export function creationFailureCode(creation) {
  const code = typeof creation?.errorCode === 'string' ? creation.errorCode.trim() : '';
  if (!code || code.toLowerCase() === 'unknown') return {};
  return /^[A-Za-z][A-Za-z0-9_.:-]{0,63}$/.test(code) ? {failure_code: code} : {};
}

// The daemon owns a create across socket lifetimes and keeps its outcome under the idempotency key, so the answer the
// creating bridge was killed before receiving can still be read. Only a fixed vocabulary leaves this adapter.
export async function creationRecord(client, key) {
  const response = await client.sendCorrelatedSessionRequest({
    message: {type: 'creation.subscribe.request', kind: 'agent', idempotencyKey: key, subscribe: false},
    responseType: 'creation.subscribe.response', timeout: 10000});
  // The daemon reports a completed record whose agent is gone only as this error, never as phase `completed`.
  if (response.error === AGENT_REMOVED_ERROR) return {phase: 'completed', outcome_unknown: false, agent_id: null, agent_created: true};
  if (response.error) throw new BridgeError('creation_unobservable');
  const snapshot = response.snapshot;
  if (!snapshot) return null;
  return {phase: snapshot.phase, outcome_unknown: Boolean(snapshot.outcomeUnknown), agent_id: snapshot.agentId ?? null,
    agent_created: Boolean(snapshot.agent),
    ...(snapshot.phase === 'failed' ? {failure_class: creationFailureClass(snapshot), ...creationFailureCode(snapshot),
      ...creationFailureText(snapshot)} : {})};
}

function workspaceDirOf(workspace) {
  return workspace?.workspaceDirectory ?? workspace?.projectRootPath ?? null;
}

async function fetchAllWorkspaces(client) {
  const out = [];
  let cursor;
  do {
    const page = await client.fetchWorkspaces({page: {limit: 200, ...(cursor ? {cursor} : {})}});
    for (const workspace of page?.entries ?? []) {
      if (workspace && !workspace.archivedAt) out.push(workspace);
    }
    cursor = page?.pageInfo?.hasMore ? page.pageInfo.nextCursor : null;
  } while (cursor);
  return {ok: true, workspaces: out};
}

// Bound the SDK lookup so a stalled daemon cannot outlive the caller's bridge timeout.
async function listWorkspacesBounded(client) {
  if (typeof client.fetchWorkspaces !== 'function') return {ok: false, workspaces: [], missingMethod: true};
  let timer;
  const limit = new Promise(resolve => { timer = setTimeout(resolve, WORKSPACE_LOOKUP_MS, {ok: false, workspaces: []}); });
  try { return await Promise.race([fetchAllWorkspaces(client), limit]); }
  catch { return {ok: false, workspaces: []}; }
  finally { clearTimeout(timer); }
}

async function workspaceDirectory(client, workspaceId) {
  if (!workspaceId) return null;
  const listed = await listWorkspacesBounded(client);
  const found = listed.workspaces.find(workspace => workspace.id === workspaceId);
  return found ? workspaceDirOf(found) : null;
}

// Paseo's createSessionAgent + resolveCreateAgentIntent ignores config.cwd whenever callerAgentId is passed unless a
// matching workspaceId is also supplied (or parent.cwd already equals targetCwd with no conflicting workspaceId).
// Never send a workspaceId that is not a real Paseo workspace for that exact cwd.
export async function resolvePaseoPlacement(client, targetCwd, parentAgent, preloaded = null) {
  const requested = typeof targetCwd === 'string' && targetCwd.trim() ? targetCwd.trim() : null;
  if (!requested) {
    return {
      ok: true,
      cwd: parentAgent?.cwd,
      ...(typeof parentAgent?.workspaceId === 'string' && parentAgent.workspaceId.trim()
        ? {workspaceId: parentAgent.workspaceId}
        : {}),
    };
  }
  const listed = preloaded ?? await listWorkspacesBounded(client);
  const matches = listed.workspaces.filter(workspace => samePath(workspaceDirOf(workspace), requested));
  if (matches.length > 0) {
    const chosen = (parentAgent?.workspaceId && matches.find(workspace => workspace.id === parentAgent.workspaceId))
      ?? matches[0];
    return {ok: true, cwd: requested, workspaceId: chosen.id};
  }
  if (parentAgent?.cwd && samePath(parentAgent.cwd, requested) && !parentAgent.workspaceId) {
    return {ok: true, cwd: requested};
  }
  const enclosing = [...new Set(
    listed.workspaces.map(workspaceDirOf).filter(dir => dir && isStrictAncestorPath(dir, requested))
  )];
  return {
    ok: false,
    error: listed.ok ? 'paseo_workspace_not_found_for_directory' : 'paseo_workspaces_unreadable',
    enclosing_directories: enclosing,
  };
}

// The creator knows the outcome: stop only this dispatch's watcher, without replacing its receipt.
function stopWatcher(input, reason) {
  const file = notificationFile(input.dispatch_id);
  const record = readRecord(file);
  if (record?.parent_id !== input.parent_id) return;
  fs.writeFileSync(`${file}.creation-failed`, reason, {mode: 0o600});
  saveRecord(file, {...record, status: 'creation_failed'});
}

// A refused resume's stopped watcher followed the old worker. The create falling back from it needs a watcher of its
// own on the new one, and the old watcher must be gone first or its last save would overwrite the new record.
// The stop is the marker file: `stopWatcher` writes it before it saves the record, and no save touches it. The record's
// status is not the stop, because a poll that checked the marker before it was written saves `watching` after the
// stop's own save. Only `watching` is that race: a record already delivered, continued or otherwise ended is returned to
// the create as it was before.
async function retireRefusedResume(input) {
  const file = notificationFile(input.dispatch_id);
  const record = readRecord(file);
  if (record?.parent_id !== input.parent_id || !record.agent_id) return;
  if (record.status !== 'creation_failed' && !(record.status === 'watching' && fs.existsSync(`${file}.creation-failed`))) return;
  for (let waited = 0; alive(record.pid); waited += 100) {
    if (waited >= WATCHER_STOP_MS) throw new BridgeError('notification_start_failed');
    await pause(100);
  }
  fs.rmSync(`${file}.creation-failed`, {force: true});
  fs.rmSync(file, {force: true});
}

// A scheduled same-model retry (dispatch_fallback.Chain.schedule) on an attempt whose watcher already stopped (for
// example a create failure that `stopWatcher` ended before `roll` scheduled the retry) needs that watcher running again
// until `retry_at`, so the retry starts at `retry_at` with no caller step.
export async function reviveRetryWatch(dispatchId, parentId, retryAt) {
  const file = notificationFile(dispatchId);
  fs.mkdirSync(path.dirname(file), {recursive: true});
  const record = readRecord(file);
  if (record && record.parent_id !== parentId) throw new BridgeError('notification_parent_mismatch');
  // Never overwrite a receipt that already ended otherwise than `creation_failed`.
  if (record && DONE.has(record.status) && record.status !== 'creation_failed') return;
  if (record && fs.existsSync(`${file}.creation-failed`)) {
    for (let waited = 0; alive(record.pid); waited += 100) {
      if (waited >= WATCHER_STOP_MS) throw new BridgeError('notification_start_failed');
      await pause(100);
    }
    fs.rmSync(`${file}.creation-failed`, {force: true});
  }
  const due = Date.parse(retryAt);
  const now = Date.now();
  const nowIso = new Date(now).toISOString();
  const base = record ?? {dispatch_id: dispatchId, parent_id: parentId, created_at: now,
    creation_deadline: now + CREATE_LIMIT_MS, delivered: [], pending: null};
  const next = {...base, status: 'watching',
    deadline: Math.max(base.deadline ?? (now + WATCH_LIMIT_MS), Number.isFinite(due) ? due + RETRY_WATCH_MS : 0),
    terminal: base.terminal ?? {reason: CREATE_FAILED, status: null, attentionReason: null, at: nowIso},
    fallback: {status: 'scheduled', at: nowIso, ...(Number.isFinite(due) ? {retry_at: new Date(due).toISOString()} : {})}};
  if (!alive(base.pid)) saveRecord(file, next);
}

export function project(agent) {
  if (!agent) return null;
  const result = Object.fromEntries(['id', 'provider', 'model', 'status', 'cwd', 'updatedAt', 'createdAt',
    'lastUserMessageAt', 'attentionReason', 'archivedAt', 'providerUnavailable',
    'currentModeId', 'thinkingOptionId', 'effectiveThinkingOptionId', 'labels']
    .filter(k => agent[k] !== undefined).map(k => [k, agent[k]]));
  if (Array.isArray(agent.pendingPermissions)) result.pendingPermissionCount = agent.pendingPermissions.length;
  if (subscriptionLapsed(agent.lastErrorCode, agent.lastErrorStatus)) result.lastErrorClass = 'subscription_inactive';
  return result;
}

export function normalizeProviderModels(models) {
  if (!Array.isArray(models)) return [];
  const out = [];
  for (const item of models) {
    if (!item || typeof item !== 'object') continue;
    const id = typeof item.id === 'string' ? item.id.trim() : '';
    if (!id) continue;
    const aliases = Array.isArray(item.aliases)
      ? item.aliases.filter(a => typeof a === 'string' && a.trim()).map(a => a.trim())
      : [];
    const label = typeof item.label === 'string' && item.label.trim() ? item.label.trim() : undefined;
    // The model's own thinking options (Paseo `thinkingOptions`: `{id, label}` entries). A listed empty array is
    // kept: it says the model takes none, which differs from a provider that lists no options at all.
    const thinking = Array.isArray(item.thinkingOptions)
      ? item.thinkingOptions.map(o => typeof o === 'string' ? o : o?.id).filter(o => typeof o === 'string' && o.trim()).map(o => o.trim())
      : undefined;
    const fallback = typeof item.defaultThinkingOptionId === 'string' && item.defaultThinkingOptionId.trim()
      ? item.defaultThinkingOptionId.trim() : undefined;
    out.push({id, ...(aliases.length ? {aliases} : {}), ...(label ? {label} : {}),
      ...(thinking ? {thinkingOptionIds: thinking} : {}), ...(thinking && fallback ? {defaultThinkingOptionId: fallback} : {})});
  }
  return out;
}

export async function execute(client, input, notify = ensureNotification, emitObservation, credential = {}) {
  if (input.operation === 'create') {
    const r = input.request;
    if (typeof input.parent_id !== 'string' || !input.parent_id.trim() || input.parent_id === 'top-level')
      return {ok: false, sent: false, error: 'addressable_parent_required'};
    const parent = await client.fetchAgent(input.parent_id);
    const parentGone = parentRefusal(parent?.agent);
    if (parentGone) return {ok: false, sent: false, error: parentGone};
    const placement = await resolvePaseoPlacement(client, r.cwd, parent.agent);
    if (!placement.ok) {
      return {
        ok: false,
        sent: false,
        error: placement.error,
        failure_class: 'request_invalid',
        ...(placement.enclosing_directories?.length ? {enclosing_directories: placement.enclosing_directories} : {}),
      };
    }
    let completion_notification;
    try {
      await retireRefusedResume(input);
      completion_notification = await notify(input);
    } catch { return {ok: false, sent: false, error: 'notification_start_failed'}; }
    const slash = r.provider.indexOf('/');
    // The caller stops waiting for a create it never sent and may settle it as failed, so sending later is forbidden.
    if (input.send_by && Date.now() > Date.parse(input.send_by)) {
      stopWatcher(input, 'create_send_window_elapsed');
      return {ok: false, sent: false, error: 'create_send_window_elapsed',
        completion_notification: {...completion_notification, status: 'creation_failed'}};
    }
    let creation;
    const options = {
      provider: r.provider.slice(0, slash), model: r.provider.slice(slash + 1),
      title: r.title, cwd: placement.cwd,
      ...(placement.workspaceId ? {workspaceId: placement.workspaceId} : {}),
      callerAgentId: input.parent_id,
      modeId: r.settings?.modeId, thinkingOptionId: r.settings?.thinkingOptionId,
      featureValues: r.settings?.features, initialPrompt: r.initialPrompt, labels: r.labels,
      agentId: input.dispatch_id, idempotencyKey: input.dispatch_id,
      clientMessageId: input.dispatch_id,
      onEvent: snapshot => { creation = snapshot; },
    };
    try {
      return {ok: true, sent: true, agent: project(await client.createAgent(options)), completion_notification};
    } catch {
      if (creation?.kind === 'agent' && creation.idempotencyKey === input.dispatch_id
          && creation.phase === 'failed' && creation.outcomeUnknown === false) {
        // Only a definitive failure authorizes reservation release. Timeouts remain ambiguous. The thrown error's own
        // text is not forwarded: the creation record's is.
        stopWatcher(input, 'host_creation_failed');
        return {ok: false, sent: false, error: 'host_creation_failed', failure_class: creationFailureClass(creation),
          ...creationFailureCode(creation), ...creationFailureText(creation),
          completion_notification: {...completion_notification, status: 'creation_failed'}};
      }
      // A timeout can follow successful creation; never report definite failure here.
      return {ok: false, sent: true, error: 'create_outcome_uncertain_reconcile_by_label', completion_notification};
    }
  }
  if (input.operation === 'resume') {
    const r = input.request;
    if (typeof input.parent_id !== 'string' || !input.parent_id.trim() || input.parent_id === 'top-level')
      return {ok: false, sent: false, error: 'addressable_parent_required'};
    if (typeof input.agent_id !== 'string' || !input.agent_id.trim())
      return {ok: false, sent: false, error: 'resume_agent_required'};
    const parent = await client.fetchAgent(input.parent_id);
    const parentGone = parentRefusal(parent?.agent);
    if (parentGone) return {ok: false, sent: false, error: parentGone};
    const existing = (await client.fetchAgent(input.agent_id))?.agent;
    if (!existing || existing.archivedAt)
      return {ok: false, sent: false, error: 'worker_not_found', condition: existing ? 'archived' : 'absent'};
    const labels = existing.labels ?? {};
    const owner = labels['router.parent_id'] || labels['paseo.parent-agent-id'];
    // A refusal names what differs (directories, provider/model ids, effort ids: no prompt or credential text),
    // so a caller that named this worker learns exactly why it did not take the turn.
    if (!owner || owner !== input.parent_id)
      return {ok: false, sent: false, error: 'worker_parent_mismatch', detail: {worker: owner ?? null, requested: input.parent_id}};
    const slash = r.provider.indexOf('/');
    const provider = r.provider.slice(0, slash), model = r.provider.slice(slash + 1);
    if (existing.provider !== provider || existing.model !== model)
      return {ok: false, sent: false, error: 'worker_model_mismatch',
        detail: {worker: `${existing.provider}/${existing.model}`, requested: r.provider}};
    const effort = existing.effectiveThinkingOptionId ?? existing.thinkingOptionId;
    if ((r.settings?.modeId && existing.currentModeId && existing.currentModeId !== r.settings.modeId)
        || (r.settings?.thinkingOptionId && effort && effort !== r.settings.thinkingOptionId))
      return {ok: false, sent: false, error: 'worker_settings_mismatch',
        detail: {worker: `${existing.currentModeId ?? ''}:${effort ?? ''}`,
                 requested: `${r.settings?.modeId ?? ''}:${r.settings?.thinkingOptionId ?? ''}`}};
    // The writer rule checked the directory that was asked for, so a resumed worker must live in that directory.
    if (typeof r.cwd === 'string' && r.cwd.trim()) {
      const existingDir = existing.cwd ?? (existing.workspaceId ? await workspaceDirectory(client, existing.workspaceId) : null);
      if (!existingDir || !samePath(existingDir, r.cwd))
        return {ok: false, sent: false, error: 'worker_workspace_mismatch', detail: {worker: existingDir ?? null, requested: r.cwd}};
    }
    const alreadyBound = labels['router.dispatch_id'] === input.dispatch_id;
    const busy = alreadyBound ? null
      : existing.status === 'running' ? 'running'
      : existing.status === 'initializing' ? 'initializing'
      : existing.status === 'error' || existing.attentionReason === 'error' ? 'error'
      : existing.providerUnavailable ? 'provider_unavailable'
      : existing.pendingPermissions?.length ? 'permission_pending' : null;
    if (busy) return {ok: false, sent: false, error: 'worker_not_idle', condition: busy};
    let completion_notification;
    try { completion_notification = await notify({...input, agent_id: input.agent_id}); }
    catch { return {ok: false, sent: false, error: 'notification_start_failed'}; }
    if (alreadyBound)
      return {ok: true, sent: true, agent: project(existing), completion_notification};
    if (input.send_by && Date.now() > Date.parse(input.send_by)) {
      stopWatcher(input, 'create_send_window_elapsed');
      return {ok: false, sent: false, error: 'create_send_window_elapsed',
        completion_notification: {...completion_notification, status: 'creation_failed'}};
    }
    const sendStartedAt = Date.now();
    let sent = false, relabeled = false;
    const mergedLabels = {...labels, ...(r.labels ?? {}), 'paseo.parent-agent-id': input.parent_id};
    // Puts the worker's labels back after a resume that was not sent. Paseo merges a label patch and never removes a
    // key, and its client refuses a null name: the router's own keys this dispatch added are blanked (the parent's
    // stays, it is the worker's owner either way), and an untitled worker keeps the title it was given.
    const added = Object.keys(mergedLabels).filter(key => key.startsWith('router.') && key !== 'router.parent_id'
      && !(key in labels));
    const rollback = () => client.updateAgent(input.agent_id, {
      ...(typeof existing.title === 'string' && existing.title.trim() ? {name: existing.title} : {}),
      labels: {...Object.fromEntries(added.map(key => [key, ''])), ...labels}});
    try {
      // Bind first, then send. A send cut off by the caller's timeout leaves an agent already carrying this
      // dispatch's labels, so reconcile can observe it; sending first left it bound to the previous dispatch.
      await client.updateAgent(input.agent_id, {name: r.title, labels: mergedLabels});
      relabeled = true;
      await client.sendMessage(input.agent_id, r.initialPrompt, {messageId: input.dispatch_id});
      sent = true;
      const fetched = (await client.fetchAgent(input.agent_id))?.agent;
      const nowIso = new Date().toISOString();
      const fresh = fetched
        ? {...fetched, status: fetched.status === 'idle' ? 'running' : fetched.status,
           attentionReason: fetched.status === 'idle' ? undefined : fetched.attentionReason,
           updatedAt: fetched.updatedAt && fetched.updatedAt >= nowIso ? fetched.updatedAt : nowIso,
           labels: {...(fetched.labels ?? {}), ...mergedLabels}}
        : {...existing, status: 'running', attentionReason: undefined, updatedAt: nowIso, labels: mergedLabels};
      return {ok: true, sent: true, agent: project(fresh), completion_notification};
    } catch (error) {
      if (!sent) {
        // Before rolling back labels or reporting sent: false, inspect the worker: if sendMessage already started the
        // turn before timing out, bind and observe it instead of triggering fallback_to_create or unlabeling it.
        if (relabeled) {
          let after;
          try { after = (await client.fetchAgent(input.agent_id))?.agent; }
          catch { return {ok: false, sent: true, error: 'resume_outcome_uncertain_reconcile_by_agent', completion_notification}; }
          if (after && !after.archivedAt && after.status === 'running'
              && typeof after.lastUserMessageAt === 'string' && Date.parse(after.lastUserMessageAt) >= sendStartedAt) {
            return {ok: true, sent: true,
              agent: project({...after, labels: {...(after.labels ?? {}), ...mergedLabels}}),
              completion_notification};
          }
          // Only the daemon's own answer says the turn was refused. A request that timed out, a connection that dropped,
          // an answer that could not be read, or Paseo's "outcome unknown" leaves a turn the daemon can still take: the
          // worker stays bound to this dispatch and its watcher settles it, so nothing is created beside it.
          if (outcomeUnknown(error) || SEND_OUTCOME_UNKNOWN.has(hostFailureClass(error, true)))
            return {ok: false, sent: true, error: 'resume_outcome_uncertain_reconcile_by_agent', completion_notification};
          try { await rollback(); }
          catch { return {ok: false, sent: true, error: 'resume_outcome_uncertain_reconcile_by_agent', completion_notification}; }
        } else if (outcomeUnknown(error) || SEND_OUTCOME_UNKNOWN.has(hostFailureClass(error, true))) {
          // The relabel itself has no known outcome: no turn was sent, and the label may be on the worker. The old
          // labels go back so that a worker created in its place is the only one carrying this dispatch; when that
          // fails too, the worker stays bound and its watcher settles it.
          try { await rollback(); }
          catch { return {ok: false, sent: true, error: 'resume_outcome_uncertain_reconcile_by_agent', completion_notification}; }
        }
        stopWatcher(input, 'host_resume_failed');
        return {ok: false, sent: false, error: 'host_resume_failed', condition: hostFailureClass(error, true, credential),
          completion_notification: {...completion_notification, status: 'creation_failed'}};
      }
      return {ok: false, sent: true, error: 'resume_outcome_uncertain_reconcile_by_agent', completion_notification};
    }
  }
  if (input.operation === 'workspace_agents') {
    const targetCwd = typeof input.cwd === 'string' && input.cwd.trim() ? input.cwd.trim() : null;
    if (!targetCwd) return {ok: false, error: 'workspace_directory_required'};
    const listed = await listWorkspacesBounded(client);
    const matchingWorkspaceIds = new Set(
      listed.workspaces.filter(workspace => samePath(workspaceDirOf(workspace), targetCwd)).map(workspace => workspace.id)
    );
    const agents = [];
    let cursor;
    do {
      const page = await client.fetchAgents({filter: {statuses: ['initializing', 'running']},
        page: {limit: 200, ...(cursor ? {cursor} : {})}});
      for (const entry of page.entries ?? []) {
        const agent = entry.agent ?? entry;
        if (!agent.labels?.['router.dispatch_id']) continue;
        const inDir = agent.cwd
          ? samePath(agent.cwd, targetCwd)
          : Boolean(agent.workspaceId && matchingWorkspaceIds.has(agent.workspaceId));
        if (inDir)
          agents.push({id: agent.id, status: agent.status, dispatch_id: agent.labels['router.dispatch_id']});
      }
      cursor = page.pageInfo?.hasMore ? page.pageInfo.nextCursor : null;
    } while (cursor);
    let placement = null;
    if (typeof input.parent_id === 'string' && input.parent_id.trim() && typeof client.fetchAgent === 'function') {
      const parent = await client.fetchAgent(input.parent_id).catch(() => null);
      if (parent?.agent) placement = await resolvePaseoPlacement(client, targetCwd, parent.agent, listed);
    }
    return {
      ok: true,
      cwd: targetCwd,
      agents,
      ...(placement ? {
        placeable: placement.ok,
        ...(placement.ok ? {} : {
          error: placement.error,
          ...(placement.enclosing_directories?.length ? {enclosing_directories: placement.enclosing_directories} : {}),
        }),
      } : {}),
    };
  }
  if (input.operation === 'provider_models') {
    const cwd = typeof input.cwd === 'string' && input.cwd.trim() ? input.cwd.trim() : undefined;
    const opts = cwd ? {cwd} : {};
    // Paseo's own provider snapshot decides which providers are Paseo's: one it does not list is `unknown_provider`
    // (not a Paseo provider, e.g. a LiteLLM proxy account), which callers neither warn about nor exclude on.
    const snapByProvider = new Map();
    let snapshotRead = false;
    if (typeof client.getProvidersSnapshot === 'function') {
      try {
        const snap = await client.getProvidersSnapshot(opts);
        const list = snap?.entries ?? snap?.providers;
        if (Array.isArray(list)) {
          snapshotRead = true;
          for (const p of list) {
            if (p && typeof p.provider === 'string' && p.provider.trim()) snapByProvider.set(p.provider.trim(), p);
          }
        }
      } catch {}
    }
    const requested = Array.isArray(input.providers)
      ? [...new Set(input.providers.filter(p => typeof p === 'string' && p.trim()).map(p => p.trim()))]
      : [...snapByProvider.keys()];
    const entries = await Promise.all(requested.map(async provider => {
      const snap = snapByProvider.get(provider);
      if (snapshotRead && !snap)
        return [provider, {ok: false, status: 'unknown_provider', error: 'unknown_provider', models: []}];
      if (snap && snap.enabled === false)
        return [provider, {ok: false, status: 'disabled', error: 'provider_disabled', models: []}];
      try {
        const res = await client.listProviderModels(provider, opts);
        if (!Array.isArray(res?.models) || (typeof res.error === 'string' && res.error.trim()))
          return [provider, {ok: false, status: snap?.status && snap.status !== 'ready' ? snap.status : 'unavailable',
            error: 'model_list_unavailable', models: []}];
        if (snap && snap.status && snap.status !== 'ready' && res.models.length === 0)
          return [provider, {ok: false, status: snap.status, error: 'provider_unavailable', models: []}];
        return [provider, {ok: true, status: 'ready', models: normalizeProviderModels(res.models)}];
      } catch {
        return [provider, {ok: false, status: snap?.status && snap.status !== 'ready' ? snap.status : 'unavailable',
          error: 'model_list_unavailable', models: []}];
      }
    }));
    return {ok: true, fetched_at: new Date().toISOString(), providers: Object.fromEntries(entries)};
  }
  if (input.operation === 'notify_end') return notifyEnd(client, input);
  if (input.operation === 'send_notice') return sendNotice(client, input);
  if (input.operation === 'observe_failed') {
    const observations = {};
    // Each completed lookup reaches the caller's file independently, even if another lookup hangs.
    await Promise.all(input.targets.map(async ({dispatch_id, agent_id}) => {
      const request = {operation: 'observe', dispatch_id, agent_id};
      let reply;
      try {
        reply = await execute(client, request, notify);
      } catch (error) {
        reply = hostFailure(error, true, request, credential);
      }
      if (emitObservation) emitObservation({observations: {[dispatch_id]: reply}});
      else observations[dispatch_id] = reply;
    }));
    return {ok: true, observations};
  }
  if (input.operation !== 'observe') throw new BridgeError('unsupported_operation');
  let agent = input.agent_id ? (await client.fetchAgent(input.agent_id))?.agent : null;
  if (!agent) {
    const page = await client.fetchAgents({filter: {labels: {'router.dispatch_id': input.dispatch_id},
      includeArchived: true}, page: {limit: 2}});
    const entries = page.entries ?? [];
    if (entries.length > 1) return {ok: false, error: 'duplicate_dispatch_agents'};
    if (entries.length) {
      const entry = entries[0];
      const id = entry.agent?.id ?? entry.id;
      if (id) agent = (await client.fetchAgent(id))?.agent;
    }
  }
  if (agent && input.agent_id && agent.id === input.agent_id && !agent.archivedAt && agent.status === 'running'
      && agent.labels?.['router.dispatch_id'] !== input.dispatch_id
      && typeof input.resume_created_at === 'string' && Number.isFinite(Date.parse(input.resume_created_at))
      && typeof agent.lastUserMessageAt === 'string'
      && Date.parse(agent.lastUserMessageAt) >= Date.parse(input.resume_created_at)
      && input.expected_labels && typeof input.expected_labels === 'object'
      && typeof client.updateAgent === 'function') {
    const repaired = {...(agent.labels ?? {}), ...input.expected_labels,
      ...(typeof input.parent_id === 'string' && input.parent_id ? {'paseo.parent-agent-id': input.parent_id} : {})};
    try {
      await client.updateAgent(agent.id, {
        ...(typeof input.expected_title === 'string' && input.expected_title ? {name: input.expected_title} : {}),
        labels: repaired,
      });
      agent = {...agent, labels: repaired};
    } catch {}
  }
  // Read the record, then the agent it names: a create that completes between the two lookups is not "removed".
  const creation = !agent && !input.agent_id ? await creationRecord(client, input.dispatch_id) : undefined;
  if (creation?.agent_id) agent = (await client.fetchAgent(creation.agent_id))?.agent;
  const file = notificationFile(input.dispatch_id);
  const record = readRecord(file);
  const startMissing = !record && input.ensure_watch && typeof input.parent_id === 'string'
    && input.parent_id.trim() && input.parent_id !== 'top-level';
  const completion_notification = record ? await notify(record)
    : startMissing ? await notify({
      dispatch_id: input.dispatch_id,
      parent_id: input.parent_id,
      ...(input.agent_id ? {agent_id: input.agent_id} : {}),
      ...(input.create_deadline ? {create_deadline: input.create_deadline} : {}),
    })
    : notificationReceipt(file);
  return {ok: true, agent: project(agent), missing: Boolean(input.agent_id && !agent),
    ...(creation !== undefined ? {creation} : {}), completion_notification};
}

// The `@getpaseo/client` version setup/paseo-bridge/package.json pins. The hello names it as `appVersion`, and the
// daemon gates behaviour on that (session.js `isAppVersionAtLeast`), so it moves with the pin.
export const PASEO_CLIENT_VERSION = '0.20.0';

let cachedBootId;
function currentBootId() {
  if (cachedBootId === undefined) {
    try { cachedBootId = fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim() || null; }
    catch { cachedBootId = null; }
  }
  return cachedBootId;
}

function readJsonObject(filePath) {
  try {
    const parsed = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
  } catch { return null; }
}

function isValidOwnerEndpoint(value) {
  if (typeof value !== 'string' || !value || value.trim() !== value) return false;
  if (/[\x00-\x1f\x7f]/.test(value)) return false;
  if (process.platform === 'win32') {
    if (!value.startsWith('\\\\.\\pipe\\')) return false;
    const name = value.slice('\\\\.\\pipe\\'.length);
    if (!name || /[\\/]/.test(name) || name === '.' || name === '..' || name.includes('..')) return false;
    if (/^\d+$/.test(name)) return false;
    return true;
  }
  if (!path.posix.isAbsolute(value) || value.length <= 1) return false;
  if (value.split('/').some((seg) => seg === '.' || seg === '..')) return false;
  return true;
}

function normalizeLoopbackListen(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || /[\s\x00-\x1f\x7f/@?#]/.test(trimmed)) return null;
  const portMatch = /:(\d+)$/.exec(trimmed);
  if (!portMatch) return null;
  const port = Number(portMatch[1]);
  if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
  let parsed;
  try { parsed = new URL(`ws://${trimmed}/ws`); }
  catch { return null; }
  if (parsed.pathname !== '/ws' || parsed.search || parsed.hash || parsed.username || parsed.password) return null;
  // WHATWG URL strips the default ws: port 80 to an empty string; verify the parsed port matches the explicit one.
  if (parsed.port ? Number(parsed.port) !== port : port !== 80) return null;
  const host = parsed.hostname.toLowerCase();
  const isLoopback = host === 'localhost' || host === '[::1]'
    || /^127(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}$/.test(host);
  if (!isLoopback) return null;
  return `${host}:${port}`;
}

function parsePidLock(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  if (typeof raw.pid !== 'number' || !Number.isInteger(raw.pid) || raw.pid <= 0) return null;
  if (typeof raw.startedAt !== 'string' || typeof raw.hostname !== 'string') return null;
  const startedMs = Date.parse(raw.startedAt);
  if (!Number.isFinite(startedMs)) return null;
  if (typeof raw.uid !== 'number' || !Number.isFinite(raw.uid)) return null;
  if (raw.listen !== null && typeof raw.listen !== 'string') return null;
  if (raw.serverId !== undefined && raw.serverId !== null && typeof raw.serverId !== 'string') return null;
  if (raw.desktopManaged !== undefined && typeof raw.desktopManaged !== 'boolean') return null;
  if (raw.heartbeat !== undefined && raw.heartbeat !== true) return null;
  if (raw.ownerEndpoint !== undefined && typeof raw.ownerEndpoint !== 'string') return null;
  if (raw.bootId !== undefined && typeof raw.bootId !== 'string') return null;
  return {...raw, startedMs};
}

function parseWorkerOwnerEndpoint(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  if (typeof raw.pid !== 'number' || !Number.isInteger(raw.pid) || raw.pid <= 0) return null;
  if (typeof raw.supervisorPid !== 'number' || !Number.isInteger(raw.supervisorPid) || raw.supervisorPid <= 0) return null;
  if (typeof raw.serverId !== 'string' || !raw.serverId.trim()) return null;
  if (typeof raw.ownerEndpoint !== 'string' || !raw.ownerEndpoint.trim()) return null;
  if (typeof raw.startedAt !== 'string') return null;
  const startedMs = Date.parse(raw.startedAt);
  if (!Number.isFinite(startedMs)) return null;
  if (raw.bootId !== undefined && typeof raw.bootId !== 'string') return null;
  return {...raw, startedMs};
}

function isLiveStampedProcess(record) {
  if (!record || !Number.isFinite(record.startedMs)) return false;
  const thisBoot = currentBootId();
  if (record.bootId && thisBoot) {
    if (record.bootId !== thisBoot) return false;
  } else if (record.startedMs < Date.now() - os.uptime() * 1000 - 5000) {
    return false;
  }
  try { process.kill(record.pid, 0); return true; }
  catch (error) { return error?.code === 'EPERM'; }
}

function localDaemonHome() {
  return process.env.PASEO_HOME || path.join(os.homedir(), '.paseo');
}

function resolveLocalDaemonEndpoint(home) {
  const lock = parsePidLock(readJsonObject(path.join(home, 'paseo.pid')));
  if (lock && isLiveStampedProcess(lock)) {
    if (typeof lock.ownerEndpoint === 'string' && lock.ownerEndpoint.length > 0) {
      if (!isValidOwnerEndpoint(lock.ownerEndpoint)) throw new BridgeError('invalid_owner_endpoint');
      return {ownerEndpoint: lock.ownerEndpoint};
    }
    const lockListen = typeof lock.listen === 'string' ? lock.listen.trim() : '';
    const serverId = typeof lock.serverId === 'string' ? lock.serverId.trim() : '';
    if (lockListen && serverId) {
      const worker = parseWorkerOwnerEndpoint(readJsonObject(path.join(home, 'worker-owner-endpoint.json')));
      if (worker && worker.supervisorPid === lock.pid && worker.serverId === serverId
          && worker.startedMs >= lock.startedMs && isLiveStampedProcess(worker)) {
        if (!isValidOwnerEndpoint(worker.ownerEndpoint)) throw new BridgeError('invalid_owner_endpoint');
        return {ownerEndpoint: worker.ownerEndpoint};
      }
    }
  }
  // Legacy TCP fallback reads only config.json (defaulting to loopback 127.0.0.1:6767) and refuses non-loopback hosts.
  let listen = '127.0.0.1:6767';
  const cfg = readJsonObject(path.join(home, 'config.json'));
  if (typeof cfg?.daemon?.listen === 'string' && cfg.daemon.listen.trim()) {
    const normalized = normalizeLoopbackListen(cfg.daemon.listen);
    if (!normalized) throw new BridgeError('invalid_local_daemon_listen');
    listen = normalized;
  }
  return {listen};
}

// `credential.unreadable` is set when the local credential file cannot be read (the SDK reports that as a plain Error),
// `credential.ownerIpc` when connecting through Paseo 0.22+'s local owner pipe/socket instead of TCP+local-credential,
// and `credential.opened` when the socket's upgrade completed (a daemon answered), for `hostFailureClass`.
export async function createClient(credential = {}) {
  const setup = path.dirname(fileURLToPath(import.meta.url));
  // A checkout installs beside this file; an installed wheel installs under the state directory, because an
  // upgrade replaces site-packages (sync_host_globals.ensure_paseo_bridge_dependencies).
  const candidates = [path.join(setup, 'paseo-bridge/node_modules'),
    ...new Set([process.env.ROUTER_STATE_DIR, path.join(os.homedir(), '.agent-compass')].filter(Boolean)
      .map((state) => path.join(state, 'paseo-bridge/node_modules')))];
  const sdkRoot = process.env.ROUTER_PASEO_SDK_ROOT ?? candidates.find((dir) => fs.existsSync(dir)) ?? candidates[0];
  const require = createRequire(path.join(path.resolve(sdkRoot), '_router_dispatch.cjs'));
  let daemonClientModule, WebSocket;
  try {
    daemonClientModule = require.resolve('@getpaseo/client/internal/daemon-client');
    ({WebSocket} = require('ws'));
  } catch (cause) {
    throw new Error('Paseo bridge dependencies are missing in ' + candidates.join(' and ') + '. Run: agentcompass setup (or npm --prefix setup/paseo-bridge ci in a checkout), or set ROUTER_PASEO_SDK_ROOT.', {cause});
  }
  const {DaemonClient} = await import(pathToFileURL(daemonClientModule).href);
  // Local credential / owner IPC stays inside the adapter. No remote URL/credential forwarding.
  const home = localDaemonHome();
  const {ownerEndpoint, listen} = resolveLocalDaemonEndpoint(home);
  if (ownerEndpoint) {
    credential.ownerIpc = true;
    let activeEndpoint = ownerEndpoint;
    return new DaemonClient({url: 'ws://localhost/ws', clientId: randomUUID(),
      clientType: 'cli', appVersion: PASEO_CLIENT_VERSION, connectTimeoutMs: 10000,
      webSocketFactory: (url, config) => {
        credential.opened = false;
        const refreshed = resolveLocalDaemonEndpoint(home);
        if (refreshed.ownerEndpoint) activeEndpoint = refreshed.ownerEndpoint;
        const targetEndpoint = activeEndpoint;
        const socket = new WebSocket(url, {
          headers: config?.headers,
          protocols: config?.protocols,
          createConnection: () => net.connect(targetEndpoint),
        });
        // The upgrade completed: a daemon answered. What closes after this is the daemon's, not the network's.
        socket.on('open', () => { credential.opened = true; });
        return socket;
      },
      reconnect: {enabled: false}});
  }
  return new DaemonClient({url: `ws://${listen}/ws`, clientId: randomUUID(),
    clientType: 'cli', appVersion: PASEO_CLIENT_VERSION, connectTimeoutMs: 10000,
    localCredential: () => {
      try { return fs.readFileSync(path.join(home, 'local-credential'), 'utf8').trim(); }
      catch (error) { credential.unreadable = true; throw error; }
    },
    webSocketFactory: (url, config) => {
      credential.opened = false;
      const socket = new WebSocket(url, {headers: config?.headers, protocols: config?.protocols});
      // The upgrade completed: a daemon answered. What closes after this is the daemon's, not the network's.
      socket.on('open', () => { credential.opened = true; });
      return socket;
    },
    reconnect: {enabled: false}});
}

// The `condition` of a refusal code that merges several states: a token of a fixed vocabulary beside the unchanged
// `error` code (the Python side reads the code; a caller that prints it reads the condition). Never the SDK's or the
// host's text, a path, a token or an id: the class comes from the error's own class, code or type, from what the
// bridge observed itself (`credential.unreadable`, `credential.opened`), and from a message only where the SDK or the
// network layer wrote that exact text, never where the daemon's text could be.
// The vocabulary per code. The Python side holds what each token means and what to do about it
// (dispatch_flow.HOST_CONDITIONS, dispatch_registry.WORKER_STATES); its test reads this constant, so a token added
// here without a row there fails.
const REQUEST_CONDITIONS = ['timeout', 'connection_lost', 'daemon_error', 'invalid_response', 'authentication', 'owner_authentication', 'bridge_error'];
export const CONDITIONS = Object.freeze({
  // the first that holds, in this order
  worker_not_idle: ['running', 'initializing', 'error', 'provider_unavailable', 'permission_pending'],
  worker_not_found: ['absent', 'archived'],
  // the daemon was never connected
  host_connection_failed: ['refused', 'timeout', 'authentication', 'owner_authentication', 'credential_unreadable', 'rejected', 'unreachable', 'bridge_error'],
  // connected, then a request failed
  host_request_failed: REQUEST_CONDITIONS,
  host_resume_failed: REQUEST_CONDITIONS,
});
export function hostFailureClass(error, connected, credential = {}) {
  const message = typeof error?.message === 'string' ? error.message : '';
  if (error?.name === 'DaemonAuthenticationError') return credential.ownerIpc ? 'owner_authentication' : 'authentication';
  // The bridge's own code threw (a refused input, a record it cannot read): nothing reached the daemon.
  if (error instanceof BridgeError) return 'bridge_error';
  if (!connected) {
    // The local credential is read by the bridge's own callback (`createClient`) when the SDK connects; the SDK
    // turns that failure into a plain Error, so the callback's flag is the only sign of it.
    if (credential.unreadable) return 'credential_unreadable';
    // `Connection timed out`: @getpaseo/client daemon-client-core.js `armHandshakeTimeout`, the connect timer.
    if (message === 'Connection timed out') return 'timeout';
    // A daemon can speak before the connection is open: it accepts the upgrade and closes the handshake with a reason
    // (daemon-client-transport-utils.js describeTransportClose returns that reason as the error's message, with no
    // code or class). Its words cannot be told from a network failure's, so the bridge watches the socket instead:
    // `credential.opened` is set when the upgrade completed, and a connect that fails after it was refused by a daemon.
    if (credential.opened) return 'rejected';
    // Otherwise only the network layer spoke: `connect ECONNREFUSED host:port` is Node's own system error, relayed
    // by describeTransportError; the SDK keeps no code on it. For Owner IPC, a missing/closed named pipe or Unix
    // socket reports ENOENT rather than ECONNREFUSED.
    if (credential.ownerIpc && /\bENOENT\b/.test(message)) return 'refused';
    return /\bECONNREFUSED\b/.test(message) ? 'refused' : 'unreachable';
  }
  // `DaemonConnectionError` (daemon-client.js) carries the SDK's own code for a request that waited too long.
  if (error?.name === 'DaemonConnectionError') return error.code === 'DAEMON_REQUEST_TIMEOUT' ? 'timeout' : 'connection_lost';
  if (error?.name === 'DaemonProtocolError' || error?.code === 'invalid_response') return 'invalid_response';
  if (error?.name === 'DaemonRpcError') return 'daemon_error';
  // The SDK's own plain texts for a client that is not connected (daemon-client-core.js): `Daemon client closed`
  // (`close`), `Daemon client is closed` / `Daemon client is disposed` (`connect`), `Transport not connected (status: ...)`
  // (the send paths), and the WebSocket transport's `WebSocket not open (readyState=N)`
  // (daemon-client-websocket-transport.js). Anchored whole: the daemon's answers are also plain Errors, and its
  // words ("session is closed") are not these.
  if (/^(Daemon client (is )?(closed|disposed)|Transport not connected \(status: \w+\)|WebSocket not open \(readyState=\d+\))$/.test(message))
    return 'connection_lost';
  // A request the SDK refused to send (its own validation, a ZodError) or the bridge's own code threw: nothing
  // reached the daemon.
  if (error?.name === 'ZodError' || error instanceof TypeError || error instanceof ReferenceError
      || error instanceof RangeError || error instanceof SyntaxError) return 'bridge_error';
  // Any other plain Error is `new Error(payload.error)`: the daemon answered, whatever its text says.
  return 'daemon_error';
}

export function hostFailure(error, connected, input, credential = {}) {
  return {ok: false,
    sent: connected && (input?.operation === 'create' || input?.operation === 'resume'),
    error: connected ? 'host_request_failed' : 'host_connection_failed',
    condition: hostFailureClass(error, connected, credential)};
}

async function main() {
  if (process.argv[2] === '--probe-local') {
    // Reachability only, bounded by the Python caller. Never load the SDK or read a credential for a probe.
    const {ownerEndpoint, listen} = resolveLocalDaemonEndpoint(localDaemonHome());
    const tcp = listen && new URL(`ws://${listen}`);
    const socket = net.connect(ownerEndpoint || {host: tcp.hostname.replace(/^\[|\]$/g, ''), port: Number(tcp.port || 80)});
    socket.once('error', () => { process.exitCode = 1; });
    socket.once('connect', () => socket.destroy());
    return;
  }
  if (process.argv[2] === '--watch-followup') return watchFollowup(...process.argv.slice(3, 7));
  if (process.argv[2] === '--watch') return watch(process.argv[3], process.argv[4], process.argv[5], process.argv[6]);
  if (process.argv[2] === '--ensure-watch') {
    const [, , , dispatchId, parentId, agentId, createDeadline, mode, retryAt] = process.argv;
    if (mode === 'retrying' && retryAt) await reviveRetryWatch(dispatchId, parentId, retryAt);
    console.log(JSON.stringify(await ensureNotification({
      dispatch_id: dispatchId,
      parent_id: parentId,
      ...(agentId ? {agent_id: agentId} : {}),
      ...(createDeadline ? {create_deadline: createDeadline} : {}),
    })));
    return;
  }
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const credential = {};
  let client = null;
  let connected = false;
  try {
    client = await createClient(credential);
    await client.connect();
    connected = true;
    if (input.operation === 'observe_failed') {
      await execute(client, input, ensureNotification, record => console.log(JSON.stringify(record)), credential);
    } else {
      console.log(JSON.stringify(await execute(client, input, ensureNotification, undefined, credential)));
    }
  } catch (error) {
    if (!client && !(error instanceof BridgeError)) throw error;
    const failure = hostFailure(error, connected, input, credential);
    if (failure.sent && typeof input?.dispatch_id === 'string' && typeof input?.parent_id === 'string'
        && input.parent_id.trim() && input.parent_id !== 'top-level') {
      const note = await ensureNotification(input).catch(() => null);
      if (note) failure.completion_notification = note;
    }
    console.log(JSON.stringify(failure));
  } finally {
    if (client) await client.close();
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    const setupHint = error.message?.startsWith('Paseo bridge dependencies are missing') ? error.message : undefined;
    console.log(JSON.stringify({ok: false, sent: false, error: 'sdk_setup_failed', setupHint}));
    process.exitCode = 1;
  });
}
