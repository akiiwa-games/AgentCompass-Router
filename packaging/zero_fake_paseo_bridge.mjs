// A stand-in for setup/paseo_dispatch_bridge.mjs: the Paseo HOST, as the router's dispatch flow sees it.
// The router runs `node <this file>` with one JSON request on stdin (ROUTER_PASEO_BRIDGE points here) and reads one
// JSON answer. Unlike the real bridge it needs no daemon: agents are records under $FIXTURE_STATE/agents, and each
// created agent is a REAL process (the fixture CLI in $FIXTURE_BIN) that finishes, fails, hangs or crashes by itself.
//
// Fault injection for the tests: $FIXTURE_STATE/faults.json {"create": "reject" | "reject_unknown" | "uncertain" | "gone",
// "observe": "unavailable", "create_delay_ms": N}. `reject_unknown` refuses with a message and no field that names its
// class, as the real bridge hands such a refusal on (creationFailureText): the router's classifier reads the message.
// (each fault is consumed by the next call that matches it).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';

const STATE = process.env.FIXTURE_STATE;
const BIN = process.env.FIXTURE_BIN;
if (!STATE || !BIN) { console.log(JSON.stringify({ ok: false, sent: false, error: 'bridge_unavailable' })); process.exit(0); }

const readJson = (file, fallback) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return fallback; } };
const writeJson = (file, value) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, JSON.stringify(value, null, 1)); };
const agentFile = id => path.join(STATE, 'agents', `${id.replace(/[^\w.-]/g, '_')}.json`);
// The experience run's simulated clock (packaging/experience_sim_time.py): the real time plus the offset in $XP_CLOCK_FILE.
const simOffsetMs = () => { try { return 1000 * (Number(fs.readFileSync(process.env.XP_CLOCK_FILE, 'utf8').trim()) || 0); } catch { return 0; } };
const nowIso = () => new Date(Date.now() + simOffsetMs()).toISOString();
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
const canonicalPath = p => {
  if (typeof p !== 'string' || !p.trim()) return null;
  const resolved = path.resolve(p.trim());
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved;
};
const samePath = (a, b) => {
  const left = canonicalPath(a), right = canonicalPath(b);
  return Boolean(left && right && left === right);
};

function takeFault(kind) {
  const file = path.join(STATE, 'faults.json');
  const faults = readJson(file, {});
  const value = faults[kind];
  if (value) { delete faults[kind]; writeJson(file, faults); }
  return value;
}

function project(agent) {
  if (!agent) return null;
  const keys = ['id', 'provider', 'model', 'status', 'cwd', 'updatedAt', 'createdAt', 'attentionReason', 'archivedAt',
    'providerUnavailable', 'currentModeId', 'thinkingOptionId', 'effectiveThinkingOptionId', 'labels'];
  return Object.fromEntries(keys.filter(k => agent[k] !== undefined).map(k => [k, agent[k]]));
}

function receipt(agent, terminal) {
  const done = agent && (agent.status === 'error' || agent.status === 'closed' || (agent.status === 'idle' && agent.attentionReason === 'finished'));
  return { status: done ? 'delivered' : 'watching', delivered: done ? [agent.id] : [], pending: null,
    ...(terminal ? { terminal } : {}) };
}

function observeAgent(id) {
  const file = agentFile(id);
  const agent = readJson(file, null);
  if (!agent) return null;
  if ((agent.status === 'running' || agent.status === 'initializing') && agent.pid && !alive(agent.pid)) {
    // the process is gone without having said how it ended: that is a crash
    agent.status = 'error'; agent.attentionReason = 'error'; agent.lastError = 'worker process vanished';
    agent.updatedAt = nowIso();
    writeJson(file, agent);
  }
  return agent;
}

function create(input) {
  // A slow host: the request is logged (bridge-calls.jsonl) but nothing exists on the host yet for this long.
  const delay = Number(takeFault('create_delay_ms')) || 0;
  if (delay > 0) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, delay);
  const parents = readJson(path.join(STATE, 'parents.json'), []);
  if (typeof input.parent_id !== 'string' || !input.parent_id.trim() || input.parent_id === 'top-level')
    return { ok: false, sent: false, error: 'addressable_parent_required' };
  if (!parents.includes(input.parent_id)) return { ok: false, sent: false, error: 'parent_agent_not_found' };
  const fault = takeFault('create');
  if (fault === 'reject') return { ok: false, sent: false, error: 'host_creation_failed', failure_class: 'model_unavailable' };
  if (fault === 'reject_unknown') return { ok: false, sent: false, error: 'host_creation_failed', failure_class: 'unknown',
    provider_message: 'Fixture host: this model is not served here' };
  const existing = observeAgent(input.dispatch_id);
  if (existing) return { ok: true, sent: true, agent: project(existing), completion_notification: receipt(existing) };
  const request = input.request;
  const slash = request.provider.indexOf('/');
  const provider = request.provider.slice(0, slash), model = request.provider.slice(slash + 1);
  const now = nowIso();
  const agent = {
    id: input.dispatch_id, provider, model, title: request.title, status: 'running', createdAt: now, updatedAt: now,
    cwd: request.cwd || process.cwd(),
    labels: request.labels, currentModeId: request.settings?.modeId, thinkingOptionId: request.settings?.thinkingOptionId,
    effectiveThinkingOptionId: request.settings?.thinkingOptionId, parent_id: input.parent_id,
  };
  if (fault !== 'gone') {
    const family = fs.existsSync(path.join(BIN, `${provider}.exe`)) ? provider : 'codex';
    const promptFile = path.join(STATE, 'agents', `${input.dispatch_id}.prompt.md`);
    fs.mkdirSync(path.dirname(promptFile), { recursive: true });
    fs.writeFileSync(promptFile, request.initialPrompt);
    const out = fs.openSync(path.join(STATE, 'agents', `${input.dispatch_id}.out.txt`), 'w');
    const err = fs.openSync(path.join(STATE, 'agents', `${input.dispatch_id}.err.txt`), 'w');
    writeJson(agentFile(input.dispatch_id), agent);
    const child = spawn(path.join(BIN, `${family}.exe`), ['exec', '-m', model, '-'], {
      detached: true, windowsHide: true, stdio: [fs.openSync(promptFile, 'r'), out, err],
      env: { ...process.env, FIXTURE_AGENT_ID: input.dispatch_id, ROUTER_PARENT_AGENT_ID: input.parent_id,
        ROUTER_PARENT_ADDRESS: input.parent_id, ROUTER_PARENT_HOST: 'paseo', AGENTCOMPASS_WORKER: '1' },
    });
    agent.pid = child.pid;
    child.unref();
    writeJson(agentFile(input.dispatch_id), agent);
  } else {
    writeJson(agentFile(input.dispatch_id), agent);   // created on the host, but the answer never arrives
  }
  if (fault === 'uncertain' || fault === 'gone')
    return { ok: false, sent: true, error: 'create_outcome_uncertain_reconcile_by_label', completion_notification: receipt(agent) };
  return { ok: true, sent: true, agent: project(agent), completion_notification: receipt(agent) };
}

function resume(input) {
  const parents = readJson(path.join(STATE, 'parents.json'), []);
  if (typeof input.parent_id !== 'string' || !input.parent_id.trim() || input.parent_id === 'top-level')
    return { ok: false, sent: false, error: 'addressable_parent_required' };
  if (!parents.includes(input.parent_id)) return { ok: false, sent: false, error: 'parent_agent_not_found' };
  const fault = takeFault('resume');
  if (fault === 'reject') return { ok: false, sent: false, error: 'host_resume_failed' };
  const existing = observeAgent(input.agent_id);
  if (!existing) return { ok: false, sent: false, error: 'resume_agent_not_found' };
  const request = input.request;
  const slash = request.provider.indexOf('/');
  const provider = request.provider.slice(0, slash), model = request.provider.slice(slash + 1);
  const now = nowIso();
  existing.status = 'running';
  existing.updatedAt = now;
  delete existing.attentionReason;
  existing.labels = { ...(existing.labels || {}), ...(request.labels || {}) };
  const family = fs.existsSync(path.join(BIN, `${provider}.exe`)) ? provider : 'codex';
  const promptFile = path.join(STATE, 'agents', `${input.dispatch_id}.prompt.md`);
  fs.mkdirSync(path.dirname(promptFile), { recursive: true });
  fs.writeFileSync(promptFile, request.initialPrompt);
  const out = fs.openSync(path.join(STATE, 'agents', `${input.dispatch_id}.out.txt`), 'w');
  const err = fs.openSync(path.join(STATE, 'agents', `${input.dispatch_id}.err.txt`), 'w');
  writeJson(agentFile(existing.id), existing);
  const child = spawn(path.join(BIN, `${family}.exe`), ['exec', '-m', model, '-'], {
    detached: true, windowsHide: true, stdio: [fs.openSync(promptFile, 'r'), out, err],
    env: { ...process.env, FIXTURE_AGENT_ID: existing.id, ROUTER_PARENT_AGENT_ID: input.parent_id,
      ROUTER_PARENT_ADDRESS: input.parent_id, ROUTER_PARENT_HOST: 'paseo', AGENTCOMPASS_WORKER: '1' },
  });
  existing.pid = child.pid;
  child.unref();
  writeJson(agentFile(existing.id), existing);
  return { ok: true, sent: true, agent: project(existing), completion_notification: receipt(existing) };
}

// The watcher's terminal receipt, as the real bridge's notifier saves it (notificationFile, turnFailure): the first
// error it sees ends the dispatch, and the worker's error text reaches the router only here, as provider_message with
// its structured code. The agent snapshot (project) never carries the text.
const RETRY_MESSAGE_LIMIT = 2000;
function writeTerminal(agent, dispatchId) {
  if (!agent || agent.status !== 'error' || !/^[a-zA-Z0-9_-]{1,128}$/.test(dispatchId ?? '')) return;
  const file = path.join(process.env.ROUTER_STATE_DIR ?? path.join(os.homedir(), '.agent-compass'), 'paseo-notifications', `${dispatchId}.json`);
  const receipt = readJson(file, {});
  if (receipt.terminal) return receipt.terminal;
  const message = typeof agent.lastError === 'string' ? agent.lastError.trim() : '';
  receipt.dispatch_id = dispatchId; receipt.agent_id = agent.id; receipt.created_agent = true;
  receipt.terminal = { reason: 'error', status: agent.status, attentionReason: agent.attentionReason ?? null, at: nowIso(),
    ...(message ? { failure_code: 'provider_turn_failed', provider_message: message.slice(0, RETRY_MESSAGE_LIMIT) } : {}) };
  writeJson(file, receipt);
  return receipt.terminal;
}

function writeEndNotice(agent) {
  // One inbox message for a watched finish. The worker does not write one itself.
  if (!agent || agent.end_notice === 'sent') return;
  if (!(agent.status === 'idle' && agent.attentionReason === 'finished')) return;
  const parent = agent.parent_id;
  if (typeof parent !== 'string' || !parent) return;
  const outFile = path.join(STATE, 'agents', `${agent.id}.out.txt`);
  let body = '';
  try { body = fs.readFileSync(outFile, 'utf8'); } catch { body = ''; }
  const text = `[AgentCompass worker notification]\nWorker: ${agent.id}\nFinal reply:\n${body}\nFull text: ${outFile}\n`;
  const box = path.join(STATE, 'inbox', parent.replace(/[^\w.-]/g, '_'));
  fs.mkdirSync(box, { recursive: true });
  const n = fs.readdirSync(box).filter(name => name.endsWith('.json')).length + 1;
  writeJson(path.join(box, `${n}.json`), { to: parent, text });
  agent.end_notice = 'sent';
  writeJson(agentFile(agent.id), agent);
}

function observe(input) {
  if (takeFault('observe') === 'unavailable') return { ok: false, error: 'bridge_unavailable' };
  let agent = input.agent_id ? observeAgent(input.agent_id) : null;
  if (!agent) {
    const dir = path.join(STATE, 'agents');
    const found = fs.existsSync(dir) ? fs.readdirSync(dir).filter(f => f.endsWith('.json'))
      .map(f => readJson(path.join(dir, f), null)).filter(a => a?.labels?.['router.dispatch_id'] === input.dispatch_id) : [];
    if (found.length > 1) return { ok: false, error: 'duplicate_dispatch_agents' };
    agent = found[0] ? observeAgent(found[0].id) : null;
  }
  // Like the daemon: no record for a create that never reached this host.
  // The router reads this observation's receipt before settling the snapshot, as with notificationReceipt.
  const terminal = writeTerminal(agent, input.dispatch_id);
  writeEndNotice(agent);
  return { ok: true, agent: project(agent), missing: Boolean(input.agent_id && !agent), ...(!agent && !input.agent_id ? { creation: null } : {}),
    completion_notification: receipt(agent, terminal) };
}

function workspaceAgents(input) {
  if (!input.cwd) return { ok: false, error: 'workspace_directory_required' };
  const dir = path.join(STATE, 'agents');
  const agents = [];
  if (fs.existsSync(dir)) {
    for (const file of fs.readdirSync(dir).filter(f => f.endsWith('.json'))) {
      const a = readJson(path.join(dir, file), null);
      const latest = a?.id ? observeAgent(a.id) : null;
      if (!latest || !['running', 'initializing'].includes(latest.status)) continue;
      if (latest.labels?.['router.dispatch_id'] && samePath(latest.cwd, input.cwd)) {
        agents.push({ id: latest.id, status: latest.status, dispatch_id: latest.labels['router.dispatch_id'] });
      }
    }
  }
  return { ok: true, agents, placeable: true };
}

let raw = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { raw += chunk; });
process.stdin.on('end', () => {
  let input;
  try { input = JSON.parse(raw); } catch { console.log(JSON.stringify({ ok: false, error: 'invalid_request' })); return; }
  const log = path.join(STATE, 'bridge-calls.jsonl');
  fs.mkdirSync(STATE, { recursive: true });
  fs.appendFileSync(log, JSON.stringify({ at: nowIso(), operation: input.operation, dispatch_id: input.dispatch_id, parent_id: input.parent_id }) + '\n');
  let result;
  try {
    result = input.operation === 'create' ? create(input)
      : input.operation === 'resume' ? resume(input)
      : input.operation === 'observe' ? observe(input)
      : input.operation === 'observe_failed' ? {ok: true, observations: Object.fromEntries(
          input.targets.map(target => [target.dispatch_id, observe(target)]))}
      : input.operation === 'workspace_agents' ? workspaceAgents(input)
      : { ok: false, sent: false, error: 'unsupported_operation' };
  } catch (error) {
    result = { ok: false, sent: input.operation === 'create' || input.operation === 'resume', error: String(error.message || error) };
  }
  fs.appendFileSync(path.join(STATE, 'bridge-responses.jsonl'), JSON.stringify({ at: nowIso(), operation: input.operation, dispatch_id: input.dispatch_id,
    answer: { ok: result.ok, sent: result.sent, error: result.error, missing: result.missing, agent: result.agent ? { id: result.agent.id, status: result.agent.status, attentionReason: result.agent.attentionReason } : null } }) + String.fromCharCode(10));
  console.log(JSON.stringify(result));
});
