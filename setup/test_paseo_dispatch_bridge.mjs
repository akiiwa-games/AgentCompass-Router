import assert from 'node:assert/strict';
import test from 'node:test';
import {createRequire} from 'node:module';
import {pathToFileURL, fileURLToPath} from 'node:url';
import path from 'node:path';
import fs from 'node:fs';
import os from 'node:os';
import http from 'node:http';
import net from 'node:net';
import {randomUUID, createHash} from 'node:crypto';
import {setTimeout as pause} from 'node:timers/promises';
import {spawn} from 'node:child_process';
import {execute, project, normalizeProviderModels, notificationStep, notificationEvents, ensureNotification, notificationReceipt,
  creationFailureClass, creationFailureCode, parentRefusal, creationRecord, creationFailureText, cutText, resolvePaseoPlacement, providerRetry, retryStreak, retryIsStuck,
  workedBeforeRetrying, endedOnReply, turnFailure, followupEnding, followupStreamEnding, claimFollowupWatch, saveFollowupFailure, RETRY_STUCK_CODE, TURN_FAILED_CODE, fallbackArgv, abandonArgv, runFallback,
  attemptsNote, notificationFile, agentResumed, settleArgv, settleBeforeExit, enterRecovery, leaveRecovery, reviveRetryWatch,
  finalReplyText, reportSection, composeNotice, notifyEnd, hostFailure, hostFailureClass, CONDITIONS, RECORDED_ENDS, takeReceipt,
  BridgeError, createClient, continuationVerdict, PASEO_CLIENT_VERSION, REPORT_INLINE_LIMIT, REPORT_SUMMARY_LIMIT, sendNotice,
  parentNoticeSendOptions, isNativeFinishedForWorker, extractAcOnlyAddendum} from './paseo_dispatch_bridge.mjs';

const notifier = async () => ({status: 'watching', pid: 123, state_file: 'fixture.json'});

// The dependencies are found where the bridge's createClient finds them: beside this checkout, else under the state
// directory an installed AgentCompass keeps them in. A worktree with no `npm --prefix setup/paseo-bridge ci` of its own
// then tests against the installed copy instead of failing on a module it cannot find.
const sdkCandidates = [fileURLToPath(new URL('./paseo-bridge/node_modules/', import.meta.url)),
  ...new Set([process.env.ROUTER_STATE_DIR, path.join(os.homedir(), '.agent-compass')].filter(Boolean)
    .map(state => path.join(state, 'paseo-bridge/node_modules')))];
const sdkRoot = process.env.ROUTER_PASEO_SDK_ROOT ?? sdkCandidates.find(dir => fs.existsSync(dir));
if (!sdkRoot) throw new Error('Paseo bridge dependencies are missing in ' + sdkCandidates.join(' and ') +
  '. Run: npm --prefix setup/paseo-bridge ci, or set ROUTER_PASEO_SDK_ROOT.');
const require = createRequire(path.join(path.resolve(sdkRoot), '_test.cjs'));
const {SessionInboundMessageSchema} = await import(pathToFileURL(require.resolve('@getpaseo/protocol/messages')).href);

// The daemon gates behaviour on the hello's `appVersion`, so the bridge names the client the manifest pins.
test('the hello names the pinned @getpaseo/client version', () => {
  const manifest = JSON.parse(fs.readFileSync(new URL('./paseo-bridge/package.json', import.meta.url), 'utf8'));
  assert.equal(PASEO_CLIENT_VERSION, manifest.dependencies['@getpaseo/client']);
});

test('SDK creation uses its documented fields, parentage and idempotency', async () => {
  let calls = 0;
  const id = '00112233-4455-4677-8899-aabbccddeeff';
  const request = {provider: 'pi/openai-codex/gpt-6-astra', title: 'fixture', initialPrompt: 'secret-prompt-canary',
    labels: {'router.dispatch_id': id}, settings: {thinkingOptionId: 'high'}};
  const fake = {
    fetchAgent: async parent => {assert.equal(parent, 'parent'); return {agent: {cwd: 'E:/fixture', workspaceId: 'workspace'}};},
    createAgent: async options => {
      calls++;
      assert.equal(options.callerAgentId, 'parent');
      assert.equal(options.idempotencyKey, id);
      assert.equal(options.clientMessageId, id);
      assert.equal(options.agentId, id);
      assert.equal(options.model, 'openai-codex/gpt-6-astra');
      const {provider, model, cwd, title, modeId, thinkingOptionId, featureValues, onEvent, ...rest} = options;
      // Validate against the installed protocol, without opening a host connection.
      SessionInboundMessageSchema.parse({type: 'agent.create.request', requestId: 'fixture-request', ...rest,
        config: {provider, model, cwd, title, modeId, thinkingOptionId, featureValues}});
      return {id, provider, model, status: 'running', labels: options.labels, lastError: 'secret-error-canary'};
    },
  };
  const result = await execute(fake, {operation: 'create', dispatch_id: id, parent_id: 'parent', request}, notifier);
  assert.equal(calls, 1);
  assert.equal(result.ok, true);
  assert(!JSON.stringify(result).includes('canary'));
});

test('SDK resume sends message, updates labels, and watches target agent id', async () => {
  const sent = [], updated = [];
  const dispatchId = '11223344-5566-4777-8899-aabbccddeeff';
  const workerId = 'existing-worker-id';
  const request = {
    provider: 'claude-lab/claude-sonnet-5-5',
    title: 'Step 1A-Rev',
    initialPrompt: 'secret-resume-canary',
    labels: {'router.dispatch_id': dispatchId, 'router.parent_id': 'parent', 'router.task_id': 'task-rev'},
    settings: {modeId: 'bypassPermissions', thinkingOptionId: 'high'},
  };
  let workerState = {
    id: workerId,
    provider: 'claude-lab',
    model: 'claude-sonnet-5-5',
    currentModeId: 'bypassPermissions',
    thinkingOptionId: 'high',
    status: 'idle',
    attentionReason: 'finished',
    updatedAt: '2026-11-03T00:00:00.000Z',
    labels: {'router.dispatch_id': 'old-dispatch', 'router.parent_id': 'parent'},
  };
  const fake = {
    fetchAgent: async id => ({agent: id === 'parent' ? {cwd: 'E:/fixture', status: 'running'} : workerState}),
    sendMessage: async (id, text, options) => {
      sent.push({id, text, options});
      workerState = {...workerState, status: 'running', attentionReason: undefined,
        lastUserMessageAt: '2026-11-03T00:01:00.000Z'};
    },
    updateAgent: async (id, patch) => {
      updated.push({id, patch});
      workerState = {...workerState, name: patch.name, labels: patch.labels};
    },
  };
  const result = await execute(fake, {
    operation: 'resume',
    dispatch_id: dispatchId,
    parent_id: 'parent',
    agent_id: workerId,
    request,
  }, notifier);
  assert.equal(result.ok, true);
  assert.equal(result.sent, true);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].id, workerId);
  assert.equal(sent[0].options.messageId, dispatchId);
  assert.equal(updated.length, 1);
  assert.equal(updated[0].id, workerId);
  assert.equal(updated[0].patch.labels['router.dispatch_id'], dispatchId);
  assert.equal(result.agent.id, workerId);
  assert.equal(result.agent.status, 'running');
  assert(!JSON.stringify(result).includes('canary'));

  // Before the resumed dispatch label is bound, stale idle/finished state from the previous turn must not fire
  const record = {dispatch_id: dispatchId, parent_id: 'parent', agent_id: workerId,
    status: 'watching', creation_deadline: 100, deadline: 1000, delivered: [], pending: null};
  assert.deepEqual(notificationEvents({
    id: workerId, status: 'idle', attentionReason: 'finished',
    labels: {'router.dispatch_id': 'old-dispatch'},
  }, record, 10), []);
  // Bound but the new turn not yet delivered: the previous turn's finish must not fire either
  assert.deepEqual(notificationEvents({
    id: workerId, status: 'idle', attentionReason: 'finished', lastUserMessageAt: '1969-12-31T23:00:00.000Z',
    labels: {'router.dispatch_id': dispatchId},
  }, {...record, creation_deadline: 0}, 10), []);
  // Once bound and finished, the one notice names the worker and carries the reply (or says there was none).
  workerState = {...workerState, status: 'idle', attentionReason: 'finished'};
  const parentMsgs = [];
  const stepClient = {
    fetchAgent: fake.fetchAgent,
    sendMessage: async (...args) => parentMsgs.push(args),
  };
  assert.equal(await notificationStep(stepClient, record, () => {}, 20), true);
  assert.equal(parentMsgs.length, 1);
  assert.match(parentMsgs[0][1], new RegExp(`Worker: ${workerId}`));
  assert.match(parentMsgs[0][1], /The worker finished its turn without a final reply/);
  assert.doesNotMatch(parentMsgs[0][1], /get_agent_activity/);
});

test('missing parent refuses creation even with a cwd', async () => {
  const request = {provider: 'claude-lab/claude-sonnet-5-5', cwd: 'E:/fixture'};
  const fake = {createAgent: async () => {throw new Error('must not create');}};
  for (const parent_id of [null, '', ' ', 'top-level']) {
    assert.deepEqual(await execute(fake, {operation: 'create', parent_id, request}),
      {ok: false, sent: false, error: 'addressable_parent_required'});
  }
});

test('observation resolves actual directory entries then fetches full state', async () => {
  const fake = {
    fetchAgents: async options => {
      assert.equal(options.filter.labels['router.dispatch_id'], 'dispatch');
      assert.equal(options.filter.includeArchived, true);
      return {entries: [{agent: {id: 'child'}, project: {}}]};
    },
    fetchAgent: async id => ({agent: {id, status: 'idle', attentionReason: 'finished'}}),
  };
  assert.equal((await execute(fake, {operation: 'observe', dispatch_id: 'dispatch'})).agent.attentionReason, 'finished');
});

test('observe_failed preserves each result even when one failed worker cannot be read', async () => {
  const fake = {fetchAgent: async id => {
    if (id === 'gone') throw new Error('unreadable');
    return {agent: {id, status: 'running'}};
  }};
  const {observations} = await execute(fake, {operation: 'observe_failed', targets: [
    {dispatch_id: 'd-first', agent_id: 'gone'}, {dispatch_id: 'd-second', agent_id: 'resumed'},
  ]});
  assert.equal(observations['d-first'].error, 'host_request_failed');
  assert.equal(observations['d-second'].agent.id, 'resumed');
  assert.equal(observations['d-second'].agent.status, 'running');
});

test('observe_failed emits a resumed worker without waiting for a slow peer', async () => {
  const slow = Promise.withResolvers();
  const fake = {fetchAgent: id => id === 'slow' ? slow.promise : {agent: {id, status: 'running'}}};
  const records = [];
  const done = execute(fake, {operation: 'observe_failed', targets: [
    {dispatch_id: 'd-slow', agent_id: 'slow'}, {dispatch_id: 'd-fast', agent_id: 'resumed'},
  ]}, notifier, result => records.push(result));
  await new Promise(resolve => setImmediate(resolve));
  slow.resolve({agent: {id: 'slow', status: 'error'}});
  assert.equal(records.length, 1);
  assert.equal(records[0].observations['d-fast'].agent.status, 'running');
  await done;
  assert.equal(records[1].observations['d-slow'].agent.status, 'error');
});

test('missing parent is a definite no-send failure; lost create reply is uncertain', async () => {
  const input = {operation: 'create', parent_id: 'parent', dispatch_id: 'dispatch',
    request: {provider: 'codex/gpt-6-astra', settings: {modeId: 'full-access'}}};
  assert.equal((await execute({fetchAgent: async () => null}, input)).sent, false);
  const result = await execute({fetchAgent: async () => ({agent: {cwd: 'E:/fixture'}}),
    createAgent: async () => {throw new Error('secret-canary');}}, input, notifier);
  assert.equal(result.sent, true);
  assert.equal(result.ok, false);
  assert(!JSON.stringify(result).includes('secret-canary'));
  assert.deepEqual(project({id: 'child', initialPrompt: 'secret-canary'}), {id: 'child'});
});

test('only a matching definitive creation failure terminates the notification and claim', async () => {
  const old = process.env.ROUTER_STATE_DIR;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-creation-failure-'));
  process.env.ROUTER_STATE_DIR = root;
  try {
    const folder = path.join(root, 'paseo-notifications'); fs.mkdirSync(folder);
    for (const [id, unknown, key, expected] of [
      ['definite', false, 'definite', false], ['unknown', true, 'unknown', true],
      ['missing', undefined, 'missing', true], ['mismatch', false, 'another', true],
    ]) {
      const file = path.join(folder, `${id}.json`);
      fs.writeFileSync(file, JSON.stringify({parent_id: 'parent', status: 'watching'}));
      const fake = {fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
        createAgent: async options => {
          options.onEvent({kind: 'agent', idempotencyKey: key, phase: 'failed', outcomeUnknown: unknown});
          throw new Error('secret-failure-canary');
        }};
      const result = await execute(fake, {operation: 'create', dispatch_id: id, parent_id: 'parent',
        request: {provider: 'pi/openai-codex/gpt-6-astra'}}, notifier);
      assert.equal(result.sent, expected);
      assert.equal(fs.existsSync(`${file}.creation-failed`), !expected);
      assert.equal(JSON.parse(fs.readFileSync(file)).status, expected ? 'watching' : 'creation_failed');
      assert(!JSON.stringify(result).includes('canary'));
    }
  } finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('notification readiness precedes creation; unavailable notifier prevents launch', async () => {
  const calls = [];
  const input = {operation: 'create', parent_id: 'parent', dispatch_id: 'dispatch',
    request: {provider: 'codex/model'}};
  const client = {fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
    createAgent: async () => {calls.push('create'); return {id: 'dispatch'};}};
  const result = await execute(client, input, async () => {calls.push('notify'); return notifier();});
  assert.deepEqual(calls, ['notify', 'create']);
  assert.equal(result.completion_notification.status, 'watching');
  calls.length = 0;
  const failed = await execute(client, input, async () => {throw new Error('cannot spawn');});
  assert.equal(failed.sent, false);
  assert.equal(failed.error, 'notification_start_failed');
  assert.equal(calls.length, 0);
});

function watchFixture() {
  const record = {dispatch_id: 'child', parent_id: 'parent', status: 'watching',
    creation_deadline: 100, deadline: 1000, delivered: [], pending: null};
  const calls = [], saved = [];
  let agent = {id: 'child', status: 'idle', attentionReason: 'finished'};
  const client = {
    fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : agent}),
    sendMessage: async (...args) => calls.push(args),
  };
  return {record, client, calls, saved, persist: () => saved.push(structuredClone(record)),
    setAgent: value => {agent = value;}};
}

test('finished and failed workers notify even without native messaging tools', async () => {
  for (const [agent, ending] of [[{status: 'idle', attentionReason: 'finished'}, /finished its turn without a final reply/],
    [{status: 'error'}, /ended in an error and the provider gave no message/], [{status: 'closed'}, /Paseo closed this worker/],
    [{status: 'running', providerUnavailable: true}, /provider became unavailable/]]) {
    const f = watchFixture();
    f.setAgent({...agent, supportsNativePaseoTools: false});
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0][0], 'parent');
    assert.match(f.calls[0][1], /Continuation: (same worker|roll|rotate|unknown)/);
    assert.match(f.calls[0][1], /redo or correction/);
    assert.match(f.calls[0][1], ending);
    assert.doesNotMatch(f.calls[0][1], /get_agent_activity/);
    assert.equal(f.calls[0][2].activeTurnBehavior, undefined);
    assert.equal(f.saved[0].pending.messageId, f.calls[0][2].messageId);
    await notificationStep(f.client, f.record, f.persist, 20);
    assert.equal(f.calls.length, 1);
  }
});

test('permissions notify once per request and do not consume the final callback', async () => {
  const f = watchFixture();
  f.client.fetchAgentTimeline = async () => ({entries: [{item: {type: 'assistant_message', text: 'SECRET-REPORT'}}]});
  f.setAgent({status: 'idle', pendingPermissions: [{id: 'approval-1'}, {id: 'approval-2'}]});
  for (let i = 0; i < 4; i++) assert.equal(await notificationStep(f.client, f.record, f.persist, 10), false);
  assert.equal(f.calls.length, 2);
  assert.match(f.calls[0][1], /needs permission/);
  assert.match(f.calls[0][1], /A permission is waiting/);
  assert.doesNotMatch(f.calls[0][1], /SECRET-REPORT/);
  assert.doesNotMatch(f.calls[0][1], /Final reply:/);
  assert.match(f.calls[0][1], /Continuation: (same worker|roll|rotate|unknown)/);
  f.setAgent({status: 'idle', attentionReason: 'finished'});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 20), true);
  assert.equal(f.calls.length, 3);
  assert.match(f.calls[2][1], /Final reply:\nSECRET-REPORT/);
});

test('a finished worker sends one notice containing the final reply after its last prompt', async () => {
  const f = watchFixture();
  f.client.fetchAgentTimeline = async () => ({entries: [
    {item: {type: 'user_message', text: 'older prompt'}},
    {item: {type: 'assistant_message', text: 'older reply'}},
    {item: {type: 'user_message', text: 'the brief'}},
    {item: {type: 'assistant_message', text: '<the report>'}},
  ]});
  assert.equal(finalReplyText([
    {item: {type: 'assistant_message', text: 'older reply'}},
    {item: {type: 'user_message', text: 'the brief'}},
    {item: {type: 'assistant_message', text: '<the report>'}},
  ]), '<the report>');
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /^\[AgentCompass worker notification\]/);
  assert.match(f.calls[0][1], /Final reply:\n<the report>/);
  assert.doesNotMatch(f.calls[0][1], /older reply/);
  assert.match(f.calls[0][1], /Continuation: (same worker|roll|rotate|unknown)/);
  assert.match(f.calls[0][1], /redo or correction/);
  assert.doesNotMatch(f.calls[0][1], /get_agent_activity/);
  await notificationStep(f.client, f.record, f.persist, 20);
  assert.equal(f.calls.length, 1);
});

test('a parent reply while the watcher is running is the one end message', async () => {
  const f = watchFixture();
  f.client.fetchAgentTimeline = async () => ({entries: [{item: {type: 'assistant_message', text: 'should not be sent'}}]});
  f.setAgent({status: 'running', lastUserMessageAt: '2026-11-12T00:00:00.000Z'});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), false);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.user_message_at, '2026-11-12T00:00:00.000Z');
  f.setAgent({status: 'idle', attentionReason: 'finished', lastUserMessageAt: '2026-11-12T00:00:01.000Z'});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 20), true);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.status, 'continued');
});

test('a delivery failure is not delivery evidence and keeps the pending notice', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-undelivered-'));
  const old = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    const file = notificationFile('case-undelivered');
    fs.mkdirSync(path.dirname(file), {recursive: true});
    fs.writeFileSync(file, JSON.stringify({
      dispatch_id: 'case-undelivered', parent_id: 'parent', status: 'delivery_failed', delivered: [],
      pending: {key: 'terminal', text: 'final answer'},
    }));
    const calls = [];
    const client = {
      fetchAgent: async () => ({agent: {status: 'idle'}}),
      sendMessage: async () => { throw new Error('still down'); },
    };
    await assert.rejects(notifyEnd(client, {dispatch_id: 'case-undelivered', parent_id: 'parent'}));
    const kept = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(kept.status, 'delivery_failed');
    assert.equal(kept.pending.text, 'final answer');
    assert.equal(typeof kept.pending.messageId, 'string');
    assert.equal(kept.pending.messageId.length > 0, true);
    assert.deepEqual(kept.delivered ?? [], []);
    client.sendMessage = async (...args) => calls.push(args);
    const sent = await notifyEnd(client, {dispatch_id: 'case-undelivered', parent_id: 'parent'});
    assert.equal(sent.sent, true);
    assert.notEqual(sent.already, true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0][1], 'final answer');
    assert.equal(calls[0][2].messageId, kept.pending.messageId);
    assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).status, 'delivered');
  } finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('a timeline read failure does not send an empty report', async () => {
  const f = watchFixture();
  f.client.fetchAgentTimeline = async () => { throw new Error('temporary unavailable'); };
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), false);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.pending, null);
  assert.notEqual(f.record.status, 'delivered');
  const body = await composeNotice(f.client, f.record, {key: 'terminal', reason: 'finished'});
  assert.equal(body, null);
});

test('a continuation does not send an already pending terminal notice', async () => {
  const f = watchFixture();
  f.record.continued = true;
  f.record.pending = {key: 'terminal', messageId: 'old-id', text: 'old final'};
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.status, 'continued');
  assert.equal(f.record.pending, null);
});

test('a long final reply is stored beside the receipt and the notice carries the path and a summary', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notice-'));
  const old = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    const text = 'R'.repeat(REPORT_INLINE_LIMIT + 50);
    const section = reportSection('child', text);
    const file = path.join(root, 'paseo-notifications', 'child.report.txt');
    assert.equal(fs.readFileSync(file, 'utf8'), text);
    assert.match(section, /Full text: /);
    assert.ok(section.includes(file));
    assert.ok(section.includes('R'.repeat(REPORT_SUMMARY_LIMIT)));
    assert.equal(section.includes(text), false);
    const f = watchFixture();
    f.client.fetchAgentTimeline = async () => ({entries: [{item: {type: 'assistant_message', text}}]});
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
    assert.equal(f.calls.length, 1);
    assert.ok(f.calls[0][1].includes(file));
    assert.match(f.calls[0][1], /Summary:/);
    assert.equal(f.calls[0][1].includes(text), false);
    const composed = await composeNotice(f.client, f.record, {key: 'terminal', reason: 'finished'});
    assert.match(composed, /\[AgentCompass worker notification\]/);
  } finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('notify_end sends one catch-up notice and a second call sends nothing', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const old = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    const file = notificationFile('child');
    fs.mkdirSync(path.dirname(file), {recursive: true});
    const calls = [];
    const client = {
      fetchAgent: async id => ({agent: {id, status: 'running'}}),
      fetchAgentTimeline: async () => { throw new Error('pending text is the notice'); },
      sendMessage: async (...args) => calls.push(args),
    };
    fs.writeFileSync(file, JSON.stringify({
      dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [],
      pending: {key: 'terminal', messageId: 'ignored', text: 'PENDING-REPLY'},
      terminal: {reason: 'finished'},
    }));
    const first = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(first.ok, true);
    assert.equal(first.sent, true);
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].slice(0, 2), ['parent', 'PENDING-REPLY']);
    const again = await execute(client, {operation: 'notify_end', dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(again.already, true);
    assert.equal(again.sent, false);
    assert.equal(calls.length, 1);
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'delivered');
    assert.equal(saved.pending, null);
    assert.ok(saved.delivered.includes('terminal'));
    const missing = await notifyEnd(client, {dispatch_id: 'no-such-dispatch', parent_id: 'parent'});
    assert.equal(missing.ok, false);
    assert.equal(missing.error, 'notification_unavailable');
  } finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('lost acknowledgment reuses the persisted message id after restart', async () => {
  const f = watchFixture();
  f.client.sendMessage = async (...args) => {f.calls.push(args); throw new Error('connection lost');};
  await assert.rejects(notificationStep(f.client, f.record, f.persist, 10));
  const recovered = structuredClone(f.saved.at(-1));
  f.client.sendMessage = async (...args) => {f.calls.push(args);};
  await notificationStep(f.client, recovered, () => {}, 20);
  assert.deepEqual(f.calls[1], f.calls[0]);
  assert.equal(recovered.status, 'delivered');
});

test('initial idle and delayed creation do not falsely finish; vanished workers do', () => {
  const {record} = watchFixture();
  assert.deepEqual(notificationEvents(null, record, 10), []);
  assert.deepEqual(notificationEvents({status: 'idle'}, record, 10), []);
  assert.deepEqual(notificationEvents({status: 'running'}, record, 10), []);
  assert.equal(notificationEvents({status: 'idle'}, record, 20)[0].reason, 'finished');
  assert.equal(notificationEvents(null, record, 30)[0].reason, 'worker unavailable');
});

test('a create only notifies once it has ended: never for slowness, whatever the deadline', () => {
  const record = {dispatch_id: 'd', creation_deadline: 100};
  for (const phase of ['accepted', 'workspace_ready', 'agent_ready', 'prompt_started'])
    assert.deepEqual(notificationEvents(null, record, 10_000, {phase}), [], phase);
  assert.deepEqual(notificationEvents(null, record, 99, null), [], 'not admitted, inside the deadline');
  assert.equal(notificationEvents(null, record, 100, null)[0].reason, 'creation failed');
  assert.equal(notificationEvents(null, record, 10, {phase: 'failed'})[0].reason, 'creation failed');
  assert.deepEqual(notificationEvents(null, record, 10_000), [], 'a record not read decides nothing');
});

test('a failed create tells the parent the brief can be rolled again', async () => {
  const f = watchFixture();
  const fetchAgent = f.client.fetchAgent;
  f.client.fetchAgent = async id => id === f.record.parent_id ? fetchAgent(id) : null;
  f.client.sendCorrelatedSessionRequest = async () => ({snapshot: {phase: 'failed', error: 'secret-sdk-canary'}});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.match(f.calls[0][1], /safe to roll this brief again/);
  assert(!f.calls[0][1].includes('get_agent_activity'));
  // The receipt carries the cut text where a failed turn's is kept, for the router; the notice does not.
  assert.equal(f.record.terminal.provider_message, 'secret-sdk-canary');
  assert(!f.calls[0][1].includes('canary'));
});

test('the creation record is read through a schema-valid one-shot request, keeping only fixed fields', async () => {
  const seen = [];
  const client = {sendCorrelatedSessionRequest: async request => {
    seen.push(request);
    SessionInboundMessageSchema.parse({...request.message, requestId: 'fixture-request'});
    return {snapshot: seen.length === 1 ? null : {phase: 'failed', outcomeUnknown: false, agentId: 'd', error: 'Timed out refreshing x secret-canary'}};
  }};
  assert.equal(await creationRecord(client, 'd'), null);
  const failed = await creationRecord(client, 'd');
  assert.deepEqual(failed, {phase: 'failed', outcome_unknown: false, agent_id: 'd', agent_created: false, failure_class: 'unknown',
    provider_message: 'Timed out refreshing x secret-canary'});
  assert.equal(seen[0].message.subscribe, false);
  await assert.rejects(creationRecord({sendCorrelatedSessionRequest: async () => ({snapshot: null, error: 'boom'})}, 'd'), /creation_unobservable/);
});

test("a definitive create failure forwards the provider's own error code, never its text", async () => {
  // 2026-11-09: the Antigravity plugin's ProviderActionError("INVALID_MODEL") reaches the daemon's creation record as errorCode.
  const refused = {kind: 'agent', idempotencyKey: 'd', phase: 'failed', outcomeUnknown: false, agentId: 'd',
    error: 'Unknown Antigravity model: gemini-4-argon-high secret-canary', errorCode: 'INVALID_MODEL'};
  const recorded = await creationRecord({sendCorrelatedSessionRequest: async () => ({snapshot: refused})}, 'd');
  assert.equal(recorded.failure_code, 'INVALID_MODEL');
  const fake = {fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
    createAgent: async options => { options.onEvent(refused); throw new Error('secret-canary'); }};
  const created = await execute(fake, {operation: 'create', dispatch_id: 'd', parent_id: 'parent',
    request: {provider: 'antigravity-resilient/gemini-4-argon-high'}}, async () => ({status: 'watching'}));
  assert.equal(created.error, 'host_creation_failed');
  assert.equal(created.failure_code, 'INVALID_MODEL');
  assert(!JSON.stringify([recorded, created]).includes('canary'));
  // Something that is not an identifier is text, and stays private.
  const prose = await creationRecord({sendCorrelatedSessionRequest: async () => ({snapshot: {...refused, errorCode: 'model is gone'}})}, 'd');
  assert.equal('failure_code' in prose, false);
});

test('observe reports the creation record when no agent exists, and finds an agent created meanwhile', async () => {
  const none = {fetchAgents: async () => ({entries: []}), fetchAgent: async () => null,
    sendCorrelatedSessionRequest: async () => ({snapshot: {phase: 'accepted', agentId: 'd'}})};
  const pending = await execute(none, {operation: 'observe', dispatch_id: 'observe-creation', agent_id: null});
  assert.deepEqual([pending.ok, pending.agent, pending.creation.phase], [true, null, 'accepted']);
  const raced = {...none, fetchAgent: async id => ({agent: {id, status: 'running', labels: {}}}),
    sendCorrelatedSessionRequest: async () => ({snapshot: {phase: 'completed', agentId: 'd'}})};
  assert.equal((await execute(raced, {operation: 'observe', dispatch_id: 'observe-creation', agent_id: null})).agent.id, 'd');
  const bound = {...none, sendCorrelatedSessionRequest: async () => assert.fail('a bound agent has no create to read')};
  assert.equal('creation' in await execute(bound, {operation: 'observe', dispatch_id: 'observe-creation', agent_id: 'gone'}), false);
});

// What the daemon answers for a completed record whose agent is gone (real run against a real record, 2026-11-07).
const agentRemoved = async () => ({snapshot: null, error: 'Previously created agent no longer exists'});

test('a worker removed before it was observed reads as a completed record with no agent, not an unreadable host', async () => {
  assert.deepEqual(await creationRecord({sendCorrelatedSessionRequest: agentRemoved}, 'd'),
    {phase: 'completed', outcome_unknown: false, agent_id: null, agent_created: true});
  const gone = {fetchAgents: async () => ({entries: []}), fetchAgent: async () => null, sendCorrelatedSessionRequest: agentRemoved};
  const observed = await execute(gone, {operation: 'observe', dispatch_id: 'observe-removed', agent_id: null});
  assert.deepEqual([observed.ok, observed.agent, observed.creation.phase, observed.creation.agent_id], [true, null, 'completed', null]);
});

test('the watcher reports a removed worker once and stops', async () => {
  const f = watchFixture();
  const fetchAgent = f.client.fetchAgent;
  f.client.fetchAgent = async id => id === f.record.parent_id ? fetchAgent(id) : null;
  f.client.sendCorrelatedSessionRequest = agentRemoved;
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /removed before this dispatch observed it/);
  assert(!f.calls[0][1].includes('get_agent_activity'));
  assert.equal(f.record.status, 'delivered');
});

test('a record that cannot be read waits inside the watch and never holds back its limit', async () => {
  const f = watchFixture();
  const fetchAgent = f.client.fetchAgent;
  f.client.fetchAgent = async id => id === f.record.parent_id ? fetchAgent(id) : null;
  f.client.sendCorrelatedSessionRequest = async () => ({snapshot: null, error: 'boom'});
  await assert.rejects(notificationStep(f.client, f.record, f.persist, 10), /creation_unobservable/);
  assert.equal(f.calls.length, 0);
  assert.equal(await notificationStep(f.client, f.record, f.persist, f.record.deadline), true);
  assert.match(f.calls[0][1], /watch expired/);
});

test('a worker that failed at its prompt and was removed is reported as removed, not as never created', async () => {
  const f = watchFixture();
  const fetchAgent = f.client.fetchAgent;
  f.client.fetchAgent = async id => id === f.record.parent_id ? fetchAgent(id) : null;
  f.client.sendCorrelatedSessionRequest = async () => ({snapshot: {phase: 'failed', outcomeUnknown: true, agentId: 'd',
    agent: {id: 'd'}, failedStage: 'prompt', error: 'secret-canary'}});
  assert.equal((await creationRecord(f.client, 'd')).agent_created, true);
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.match(f.calls[0][1], /removed before this dispatch observed it/);
  assert(!/safe to roll/.test(f.calls[0][1]));
});

test('a worker that appears between the watcher reading it and reading its record is followed, not called removed', async () => {
  const f = watchFixture();
  const alive = {id: 'child', status: 'running'};
  const reads = [];
  const parent = f.client.fetchAgent;
  f.client.fetchAgent = async id => {
    if (id === 'parent') return parent(id);
    reads.push(id);
    return reads.length === 1 ? null : {agent: alive};
  };
  f.client.sendCorrelatedSessionRequest = async () => ({snapshot: {phase: 'failed', outcomeUnknown: true,
    agentId: 'child', agent: {id: 'child'}, error: 'prompt failed'}});
  f.record.creation_deadline = 10 ** 6;
  assert.equal(await notificationStep(f.client, f.record, f.persist, 500), false);
  assert.deepEqual(reads, ['child', 'child']);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.seen, true);
  assert.equal(f.record.started, true);
});

test('a restart before any agent existed still reads as never created', () => {
  const record = {dispatch_id: 'd', delivered: [], creation_deadline: 1000};
  const restarted = {phase: 'failed', outcome_unknown: true, agent_id: 'd', agent_created: false};
  assert.deepEqual(notificationEvents(null, record, 10, restarted), [{key: 'terminal', reason: 'creation failed'}]);
});

// Dispatch 49fe279b, 2026-11-07. Claimed 11:52:15.9, watcher up 11:52:17.7 with a fixed 2 minute limit, Paseo creating it
// from 11:52:25, terminal "creation outcome unavailable" at 11:54:17.7, agent created 11:54:34, running 11:54:42.
test('a create still running when an old watcher limit passes sends nothing, and the worker is then followed to its end', async () => {
  const up = Date.parse('2026-11-07T11:52:17.693Z');
  const at = text => Date.parse(`2026-11-07T${text}Z`);
  const f = watchFixture();
  // The record as the older CLI wrote it to disk: no created_at, and creation_deadline 2 minutes after the watcher started.
  delete f.record.created_at;
  Object.assign(f.record, {deadline: up + 7 * 24 * 3600 * 1000, creation_deadline: up + 120000});
  let phase = {phase: 'accepted', agentId: 'd'};
  f.client.sendCorrelatedSessionRequest = async () => ({snapshot: phase});
  const fetchAgent = f.client.fetchAgent;
  let worker = null;
  f.client.fetchAgent = async id => id === f.record.parent_id ? fetchAgent(id) : (worker ? {agent: worker} : null);
  for (const moment of ['11:53:00.000', '11:54:17.735', '11:54:30.000'])
    assert.equal(await notificationStep(f.client, f.record, f.persist, at(moment)), false, moment);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.terminal, undefined);
  worker = {id: 'd', status: 'running', labels: {'router.dispatch_id': f.record.dispatch_id}};
  phase = {phase: 'completed', agentId: 'd', agent: worker};
  assert.equal(await notificationStep(f.client, f.record, f.persist, at('11:54:44.000')), false);
  assert.equal(f.calls.length, 0);
  worker = {...worker, status: 'idle', attentionReason: 'finished'};
  assert.equal(await notificationStep(f.client, f.record, f.persist, at('12:30:00.000')), true);
  assert.match(f.calls[0][1], /State: finished/);
});

function resumeFixture() {
  const f = watchFixture();
  // creation_deadline is what the fixed 2 minute limit was read from.
  Object.assign(f.record, {dispatch_id: 'new-dispatch', agent_id: 'worker', created_at: 0, creation_deadline: 120000, deadline: 7 * 24 * 3600 * 1000});
  const parent = f.client.fetchAgent;
  f.target = async () => null;
  f.client.fetchAgent = async id => id === f.record.parent_id ? parent(id) : f.target(id);
  return f;
}

test('a resume target that answers late, past the old 2 minute limit, sends nothing until it is read', async () => {
  const f = resumeFixture();
  const step = now => notificationStep(f.client, f.record, f.persist, now);
  f.target = async () => {throw new Error('timeout');};
  for (const now of [60000, 120000, 121000, 200000]) await assert.rejects(step(now), /timeout/);
  // Readable, and still carrying the previous dispatch: the relabel has not landed yet.
  f.target = async id => ({agent: {id, status: 'idle', attentionReason: 'finished', labels: {'router.dispatch_id': 'old-dispatch'}}});
  for (const now of [240000, 600000]) assert.equal(await step(now), false, `unbound at ${now}`);
  assert.equal(f.calls.length, 0);
  assert.equal(f.record.terminal, undefined);
  f.target = async id => ({agent: {id, status: 'running', labels: {'router.dispatch_id': 'new-dispatch'}}});
  assert.equal(await step(610000), false);
  assert.equal(f.calls.length, 0);
  f.target = async id => ({agent: {id, status: 'idle', attentionReason: 'finished', labels: {'router.dispatch_id': 'new-dispatch'}}});
  assert.equal(await step(900000), true);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /State: finished/);
});

test('a resume target the host reports gone or archived ends the watch at once, whatever the clock says', async () => {
  const record = {dispatch_id: 'new-dispatch', agent_id: 'worker', creation_deadline: 120000};
  const unavailable = [{key: 'terminal', reason: 'worker unavailable'}];
  for (const now of [10, 120000, 500000]) {
    assert.deepEqual(notificationEvents(null, record, now), unavailable, `gone at ${now}`);
    assert.deepEqual(notificationEvents({id: 'worker', archivedAt: '2026-11-07T00:00:00Z', labels: {'router.dispatch_id': 'old-dispatch'}}, record, now), unavailable, `archived at ${now}`);
  }
  const f = resumeFixture();
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.match(f.calls[0][1], /State: worker unavailable/);
});

test('an unbound resume target that is merely closed is no evidence it is gone', () => {
  const record = {dispatch_id: 'new-dispatch', agent_id: 'worker', creation_deadline: 100};
  assert.deepEqual(notificationEvents({id: 'worker', status: 'closed', labels: {'router.dispatch_id': 'old-dispatch'}}, record, 500), []);
});

test('a worker this dispatch saw, now labeled for another dispatch, was superseded, and the watcher leaves it to the registry', async () => {
  const later = {status: 'idle', labels: {'router.dispatch_id': 'later-dispatch'}};
  const resume = resumeFixture();
  resume.record.seen = true;
  resume.target = async () => ({agent: later});
  assert.equal(await notificationStep(resume.client, resume.record, resume.persist, 300000), true);
  assert.equal(resume.calls.length, 0);
  assert.equal(resume.record.status, 'continued');
  assert.equal(resume.record.continued_by, 'later-dispatch');
  assert.equal(resume.record.terminal.reason, 'superseded by a later dispatch');
  const created = {dispatch_id: 'child', creation_deadline: 100, seen: true};
  assert.deepEqual(notificationEvents(later, created, 500), [{key: 'terminal', reason: 'superseded by a later dispatch'}]);
});

test('labels of another dispatch end nothing before this dispatch saw its own, nor do missing labels after', () => {
  const bound = {id: 'worker', status: 'idle', labels: {'router.dispatch_id': 'new-dispatch'}};
  assert.deepEqual(notificationEvents({...bound, labels: {'router.dispatch_id': 'later-dispatch'}},
    {dispatch_id: 'new-dispatch', agent_id: 'worker', created_at: 0}, 500), []);
  assert.deepEqual(notificationEvents({id: 'child', status: 'running'}, {dispatch_id: 'child', creation_deadline: 100, seen: true}, 500), []);
});

test('a bound resume whose turn never lands gets one notice after the lease, keeps watching, and still reports a finish', async () => {
  const f = resumeFixture();
  const labels = {'router.dispatch_id': 'new-dispatch'};
  const before = {status: 'idle', attentionReason: 'finished', labels, lastUserMessageAt: new Date(-1000).toISOString()};
  f.target = async () => ({agent: {...before, status: 'closed', attentionReason: 'error'}});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 599000), false);
  assert.equal(f.calls.length, 0);
  assert.equal(await notificationStep(f.client, f.record, f.persist, 600000), false);
  assert.equal(await notificationStep(f.client, f.record, f.persist, 700000), false);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /State: turn not delivered/);
  assert.match(f.calls[0][1], /release/);
  assert.equal(f.record.status, 'watching');
  assert.equal(f.record.terminal, undefined);
  f.target = async () => ({agent: {...before, lastUserMessageAt: new Date(650000).toISOString()}});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 800000), true);
  assert.match(f.calls[1][1], /State: finished/);
  assert.equal(f.record.terminal.reason, 'finished');
});

test('a resume that is running, or restoring within the lease, is not called undelivered', () => {
  const record = {dispatch_id: 'new-dispatch', agent_id: 'worker', created_at: 0};
  const labels = {'router.dispatch_id': 'new-dispatch'};
  assert.deepEqual(notificationEvents({status: 'running', labels}, {...record}, 900000), []);
  assert.deepEqual(notificationEvents({status: 'initializing', labels}, {...record}, 1000), []);
  assert.deepEqual(notificationEvents({status: 'initializing', labels}, {...record}, 600000),
    [{key: 'undelivered', reason: 'turn not delivered'}]);
});

test('a resume target that never becomes readable still gets its watch-limit notice', async () => {
  const f = resumeFixture();
  f.target = async () => {throw new Error('timeout');};
  await assert.rejects(notificationStep(f.client, f.record, f.persist, f.record.deadline - 1), /timeout/);
  assert.equal(await notificationStep(f.client, f.record, f.persist, f.record.deadline), true);
  assert.match(f.calls[0][1], /watch expired/);
});

test('a resume never lands in a directory other than the one asked for', async () => {
  let notified = 0, updated = 0;
  const fake = {
    fetchAgent: async id => id === 'parent'
      ? {agent: {cwd: 'E:/fixture'}}
      : {agent: {id, provider: 'claude', model: 'x', status: 'idle', cwd: 'E:\\repo\\Y', labels: {'router.parent_id': 'parent'}}},
    updateAgent: async () => {updated++;}, sendMessage: async () => {},
  };
  const notify = async () => {notified++; return {status: 'watching'};};
  const input = {operation: 'resume', dispatch_id: 'resume-workspace', parent_id: 'parent', agent_id: 'old', request: {provider: 'claude/x', labels: {}, initialPrompt: 'p', title: 't'}};
  const elsewhere = await execute(fake, {...input, request: {...input.request, cwd: 'E:/repo/W'}}, notify);
  assert.deepEqual([elsewhere.ok, elsewhere.sent, elsewhere.error, notified, updated], [false, false, 'worker_workspace_mismatch', 0, 0]);
  // The refusal names both directories, so a caller that named the worker learns exactly why.
  assert.deepEqual(elsewhere.detail, {worker: 'E:\\repo\\Y', requested: 'E:/repo/W'});
  const otherModel = await execute(fake, {...input, request: {...input.request, provider: 'claude/z'}}, notify);
  assert.deepEqual([otherModel.error, otherModel.detail], ['worker_model_mismatch', {worker: 'claude/x', requested: 'claude/z'}]);
  assert.equal((await execute(fake, {...input, request: {...input.request, cwd: 'e:/repo/y/'}}, notify)).ok, true);
  assert.equal((await execute(fake, input, notify)).ok, true);
});

test('workspace_agents probes directory placeability across pages and reports unreadable workspace lists without leaking host IDs', async () => {
  const pages = {
    undefined: {entries: [{id: 'wks_other', projectRootPath: 'E:/other'}], pageInfo: {hasMore: true, nextCursor: 'next'}},
    next: {entries: [{id: 'wks_tree', projectRootPath: 'E:/repo', workspaceDirectory: 'E:\\repo\\tree'}], pageInfo: {hasMore: false, nextCursor: null}},
  };
  const seen = [];
  const fake = {
    fetchAgent: async () => ({agent: {cwd: 'E:/repo', workspaceId: 'wks_root'}}),
    fetchAgents: async () => ({entries: [], pageInfo: {hasMore: false}}),
    fetchWorkspaces: async options => {
      seen.push(options);
      return pages[options.page.cursor];
    },
  };
  const found = await execute(fake, {operation: 'workspace_agents', cwd: 'e:/repo/tree/', parent_id: 'parent'});
  assert.deepEqual([found.ok, found.placeable, found.cwd], [true, true, 'e:/repo/tree/']);
  assert(!JSON.stringify(found).includes('wks_'));
  SessionInboundMessageSchema.parse({type: 'fetch_workspaces_request', requestId: 'fixture-request', ...seen[0]});
  const denied = await execute({...fake, fetchWorkspaces: async () => {throw new Error('boom');}}, {operation: 'workspace_agents', cwd: 'E:/repo/tree', parent_id: 'parent'});
  assert.deepEqual([denied.ok, denied.agents, denied.placeable, denied.error], [true, [], false, 'paseo_workspaces_unreadable']);
});

test('a workspace lookup that hangs still returns running directory agents within seconds', async () => {
  const fake = {
    fetchAgents: async () => ({entries: [{agent: {id: 'a', status: 'running', cwd: 'E:/repo/tree', labels: {'router.dispatch_id': 'd'}}}],
      pageInfo: {hasMore: false}}),
    fetchWorkspaces: () => new Promise(() => {}),
  };
  const started = Date.now();
  const found = await execute(fake, {operation: 'workspace_agents', cwd: 'e:\\repo\\tree\\'});
  assert.deepEqual([found.ok, found.agents, found.cwd], [true, [{id: 'a', status: 'running', dispatch_id: 'd'}], 'e:\\repo\\tree\\']);
  assert(Date.now() - started < 10000);
});

test('project carries where the worker runs', () => {
  assert.equal(project({id: 'a', cwd: 'E:/fixture'}).cwd, 'E:/fixture');
});

test('a create past its send window is never sent', async () => {
  let created = 0;
  const fake = {fetchAgent: async () => ({agent: {cwd: 'E:/fixture'}}), createAgent: async () => {created++; return {};}};
  const request = {provider: 'claude/x', labels: {}};
  const input = {operation: 'create', dispatch_id: 'send-window', parent_id: 'parent', request};
  const late = await execute(fake, {...input, send_by: new Date(Date.now() - 1000).toISOString()}, notifier);
  assert.deepEqual([late.ok, late.sent, late.error, created], [false, false, 'create_send_window_elapsed', 0]);
  await execute(fake, {...input, send_by: new Date(Date.now() + 60000).toISOString()}, notifier);
  assert.equal(created, 1);
});

test('workspace_agents lists only router agents in that canonical directory across pages', async () => {
  const filters = [];
  const fake = {
    fetchWorkspaces: async () => ({entries: [{id: 'wks_w', workspaceDirectory: 'E:/repo/W'}], pageInfo: {hasMore: false, nextCursor: null}}),
    fetchAgents: async ({filter, page}) => {
      filters.push(filter);
      return page.cursor
        ? {entries: [{agent: {id: 'c', status: 'initializing', workspaceId: 'wks_w', labels: {'router.dispatch_id': 'dc'}}}], pageInfo: {hasMore: false, nextCursor: null}}
        : {entries: [{agent: {id: 'a', status: 'running', cwd: 'e:\\repo\\w\\', labels: {'router.dispatch_id': 'da'}}},
            {agent: {id: 'b', status: 'running', cwd: 'E:/repo/other', labels: {'router.dispatch_id': 'db'}}},
            {agent: {id: 'h', status: 'running', cwd: 'E:/repo/W', labels: {}}}], pageInfo: {hasMore: true, nextCursor: 'next'}};
    },
  };
  const result = await execute(fake, {operation: 'workspace_agents', cwd: 'E:/repo/W'});
  assert.deepEqual(result.agents.map(a => [a.id, a.dispatch_id]), [['a', 'da'], ['c', 'dc']]);
  assert.deepEqual(filters[0].statuses, ['initializing', 'running']);
  SessionInboundMessageSchema.parse({type: 'fetch_agents_request', requestId: 'fixture-request', filter: filters[0], page: {limit: 200}});
});

test('expired observation reports its limit and missing parents terminate without a send', async () => {
  const f = watchFixture();
  f.setAgent({status: 'running'});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 1001), true);
  assert.match(f.calls[0][1], /watch expired/);
  const absent = watchFixture();
  absent.client.fetchAgent = async () => null;
  absent.client.sendCorrelatedSessionRequest = async () => ({snapshot: null});
  assert.equal(await notificationStep(absent.client, absent.record, absent.persist, 10), true);
  assert.equal(absent.calls.length, 0);
  assert.equal(absent.record.status, 'parent_unavailable');
});

function fakeNotifierSdk(root) {
  const sdk = path.join(root, 'node_modules');
  fs.mkdirSync(path.join(sdk, '@getpaseo/client'), {recursive: true});
  fs.writeFileSync(path.join(sdk, '@getpaseo/client/package.json'), JSON.stringify({
    name: '@getpaseo/client', exports: {'./internal/daemon-client': './client.cjs'}}));
  fs.writeFileSync(path.join(sdk, '@getpaseo/client/client.cjs'), `
    const fs = require('node:fs');
    const path = require('node:path');
    const root = process.env.ROUTER_STATE_DIR;
    exports.DaemonClient = class {
      isConnected = false;
      async connect() {this.isConnected = true;}
      async close() {this.isConnected = false;}
      async fetchAgent(id) {
        return {agent: id === 'parent' ? {status: 'running'} :
          JSON.parse(fs.readFileSync(path.join(root, 'agent.json'), 'utf8'))};
      }
      async sendMessage(agent, text, options) {
        fs.appendFileSync(path.join(root, 'messages.jsonl'), JSON.stringify({agent, text, options}) + '\\n');
      }
    };
  `);
  fs.mkdirSync(path.join(sdk, 'ws'));
  fs.writeFileSync(path.join(sdk, 'ws/index.js'), 'exports.WebSocket = class {};');
  return sdk;
}

test('a create that falls back from a refused resume gets its own watcher, following the new worker', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const oldEnv = {...process.env};
  const pids = new Set();
  const running = pid => {try {process.kill(pid, 0); return true;} catch {return false;}};
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('notifier lifecycle deadline exceeded');
  };
  const file = path.join(root, 'paseo-notifications', 'fallback.json');
  const record = () => JSON.parse(fs.readFileSync(file, 'utf8'));
  try {
    process.env.ROUTER_PASEO_SDK_ROOT = fakeNotifierSdk(root);
    process.env.ROUTER_STATE_DIR = root;
    process.env.PASEO_HOME = root;
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'idle', labels: {'router.dispatch_id': 'before'}}));
    const request = {provider: 'claude/m', title: 't', initialPrompt: 'p', labels: {'router.dispatch_id': 'fallback'}};
    const old = {id: 'old-worker', provider: 'claude', model: 'm', status: 'idle', labels: {'router.parent_id': 'parent'}};
    const refused = await execute({
      fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : old}),
      updateAgent: async () => {},
      sendMessage: async () => {throw new Error('fixture refusal');},
    }, {operation: 'resume', dispatch_id: 'fallback', parent_id: 'parent', agent_id: 'old-worker', request});
    assert.equal(refused.error, 'host_resume_failed');
    const firstPid = record().pid;
    pids.add(firstPid);
    assert.equal(record().agent_id, 'old-worker');

    const created = await execute({
      fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
      createAgent: async options => ({id: options.agentId, provider: 'claude', model: 'm', status: 'running', labels: options.labels}),
    }, {operation: 'create', dispatch_id: 'fallback', parent_id: 'parent', request,
      create_deadline: new Date(Date.now() + 60000).toISOString()});
    assert.equal(created.ok, true);
    assert.equal(created.completion_notification.status, 'watching');
    pids.add(created.completion_notification.pid);
    assert.notEqual(created.completion_notification.pid, firstPid);
    assert.equal(running(firstPid), false);
    assert.equal(running(created.completion_notification.pid), true);
    assert.equal(record().agent_id, undefined);
    assert.equal(fs.existsSync(`${file}.creation-failed`), false);

    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'idle', attentionReason: 'finished'}));
    await until(() => record().status === 'delivered');
    const [message] = fs.readFileSync(path.join(root, 'messages.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
    assert.match(message.text, /Worker: fallback\nState: finished/);
    await until(() => !running(created.completion_notification.pid));
  } finally {
    if (fs.existsSync(file)) pids.add(record().pid);
    for (const pid of pids) if (running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('detached notifier has one owner, recovers a killed owner, and exits after delivery', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const oldEnv = {...process.env};
  const pids = new Set();
  const recordFile = path.join(root, 'paseo-notifications', 'lifecycle.json');
  const running = pid => {try {process.kill(pid, 0); return true;} catch {return false;}};
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('notifier lifecycle deadline exceeded');
  };
  try {
    process.env.ROUTER_STATE_DIR = root;
    process.env.ROUTER_PASEO_SDK_ROOT = fakeNotifierSdk(root);
    process.env.PASEO_HOME = root;
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'running'}));
    const input = {dispatch_id: 'lifecycle', parent_id: 'parent'};
    const initial = await Promise.all([ensureNotification(input), ensureNotification(input)]);
    const first = initial[0];
    pids.add(first.pid);
    for (const receipt of initial) pids.add(receipt.pid);
    assert(initial.every(receipt => receipt.pid === first.pid));
    const concurrent = await Promise.all([ensureNotification(input), ensureNotification(input)]);
    assert(concurrent.every(receipt => receipt.pid === first.pid));
    process.kill(first.pid);
    await until(() => !running(first.pid));
    const recovered = await ensureNotification(input);
    pids.add(recovered.pid);
    assert.notEqual(recovered.pid, first.pid);
    // The reclaimed lock holds the new owner's pid once, so the next observer reads a live owner.
    assert.equal(fs.readFileSync(recordFile + '.lock', 'utf8'), String(recovered.pid));
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'idle', attentionReason: 'finished'}));
    await until(() => JSON.parse(fs.readFileSync(recordFile, 'utf8')).status === 'delivered');
    await until(() => !running(recovered.pid));
    assert.equal(fs.existsSync(recordFile + '.lock'), false);
    assert.equal((await ensureNotification(input)).status, 'delivered');
    assert.equal(fs.readFileSync(path.join(root, 'messages.jsonl'), 'utf8').trim().split('\n').length, 1);
    // A definitive creation rejection must also stop its real watcher process.
    fs.writeFileSync(path.join(root, 'agent.json'), 'null');
    const rejected = await ensureNotification({dispatch_id: 'rejected', parent_id: 'parent'});
    pids.add(rejected.pid);
    const rejectedFile = path.join(root, 'paseo-notifications', 'rejected.json');
    await execute({fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
      createAgent: async options => {
        options.onEvent({kind: 'agent', idempotencyKey: 'rejected', phase: 'failed', outcomeUnknown: false});
        throw new Error('fixture rejection');
      }}, {operation: 'create', dispatch_id: 'rejected', parent_id: 'parent',
        request: {provider: 'pi/model'}}, async () => rejected);
    await until(() => !running(rejected.pid));
    assert.equal(JSON.parse(fs.readFileSync(rejectedFile)).status, 'creation_failed');
    assert.equal(fs.existsSync(rejectedFile + '.lock'), false);
    assert.equal((await ensureNotification({dispatch_id: 'rejected', parent_id: 'parent'})).status, 'creation_failed');
  } finally {
    if (fs.existsSync(recordFile)) pids.add(JSON.parse(fs.readFileSync(recordFile, 'utf8')).pid);
    for (const pid of pids) if (running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('resume binds the dispatch labels before sending, and a refused send gives the old labels back', async () => {
  const dispatchId = '22334455-6677-4888-9999-aabbccddeeff';
  const request = {provider: 'antigravity-resilient/gemini-4-argon-high', title: 'Drift round',
    initialPrompt: 'secret-resume-canary', labels: {'router.dispatch_id': dispatchId, 'router.parent_id': 'parent'},
    settings: {modeId: 'full-access'}};
  const oldLabels = {'router.dispatch_id': 'old-dispatch', 'router.parent_id': 'parent'};
  const make = (sendMessage) => {
    const calls = [];
    let worker = {id: 'worker', title: 'Old title', provider: 'antigravity-resilient', model: 'gemini-4-argon-high',
      currentModeId: 'full-access', status: 'idle', attentionReason: 'finished', labels: oldLabels};
    return {calls, client: {
      fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : worker}),
      updateAgent: async (id, patch) => { calls.push(['update', patch.labels['router.dispatch_id'], patch.name]);
        worker = {...worker, labels: patch.labels}; },
      sendMessage: async (...args) => { calls.push(['send', worker.labels['router.dispatch_id']]); return sendMessage(...args); },
    }};
  };
  const input = {operation: 'resume', dispatch_id: dispatchId, parent_id: 'parent', agent_id: 'worker', request};

  // 11-06: the send outlived the caller's 25 s timeout; the worker must already carry this dispatch's labels.
  const ok = make(async () => {});
  assert.equal((await execute(ok.client, input, notifier)).ok, true);
  assert.deepEqual(ok.calls, [['update', dispatchId, 'Drift round'], ['send', dispatchId]]);

  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-resume-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = stateDir;
  try {
    const refused = make(async () => { throw new Error('send refused'); });
    const result = await execute(refused.client, input, notifier);
    assert.deepEqual([result.ok, result.sent, result.error], [false, false, 'host_resume_failed']);
    assert.deepEqual(refused.calls, [['update', dispatchId, 'Drift round'], ['send', dispatchId],
      ['update', 'old-dispatch', 'Old title']]);
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(stateDir, {recursive: true, force: true});
  }
});

test('the notifier keeps its first terminal sighting and the receipt reports it', async () => {
  const dispatchId = '33445566-7788-4999-aaaa-bbccddeeff00';
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-terminal-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = stateDir;
  try {
    let worker = {id: dispatchId, status: 'idle', attentionReason: 'finished', labels: {'router.dispatch_id': dispatchId}};
    let parent = {status: 'closed', archivedAt: '2026-12-23T00:00:00Z'};
    const client = {fetchAgent: async id => ({agent: id === 'parent' ? parent : worker}), sendMessage: async () => {}};
    const record = {dispatch_id: dispatchId, parent_id: 'parent', status: 'watching', creation_deadline: 0,
      deadline: 10_000, delivered: [], pending: null, started: true, pid: process.pid};
    const file = path.join(stateDir, 'paseo-notifications', `${dispatchId}.json`);
    fs.mkdirSync(path.dirname(file), {recursive: true});
    const persist = () => fs.writeFileSync(file, JSON.stringify(record));
    // Even when the parent is already gone, the finish is recorded for the registry.
    assert.equal(await notificationStep(client, record, persist, 5_000), true);
    assert.equal(record.status, 'parent_unavailable');
    assert.deepEqual(record.terminal, {reason: 'finished', status: 'idle', attentionReason: 'finished',
      at: new Date(5_000).toISOString(), replied: false});   // no timeline read: not shown to have ended on a reply
    assert.deepEqual(notificationReceipt(file).terminal, record.terminal);

    // A live parent: the sighting is kept once, later lifecycle (closed after idle collection) does not replace it.
    parent = {status: 'running'};
    const second = {...record, status: 'watching', terminal: undefined, delivered: []};
    assert.equal(await notificationStep(client, second, () => {}, 6_000), true);
    worker = {...worker, status: 'closed', attentionReason: null};
    second.status = 'watching'; second.delivered = [];
    await notificationStep(client, second, () => {}, 9_000);
    assert.equal(second.terminal.reason, 'finished');
    assert.equal(second.terminal.at, new Date(6_000).toISOString());
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(stateDir, {recursive: true, force: true});
  }
});

// 2026-12-03: a loop left behind by an archived session rolled 39 times; each create reached the daemon and came back
// "Caller agent <id> not found" with no code, so every answer was host_creation_failed:unknown.
test('an archived parent is refused before anything is sent, on create and on resume, and named as archived', async () => {
  let sent = 0;
  const client = {fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture', archivedAt: '2026-12-03T08:53:00.493Z'} : {id}}),
    createAgent: async () => { sent++; return {}; }, sendAgentMessage: async () => { sent++; }};
  for (const operation of ['create', 'resume']) {
    const answer = await execute(client, {operation, dispatch_id: 'd', parent_id: 'parent', agent_id: 'worker',
      request: {provider: 'codex/m', cwd: '/fixture'}}, async () => { sent++; return {status: 'watching'}; });
    assert.deepEqual([answer.ok, answer.sent, answer.error], [false, false, 'parent_agent_archived']);
  }
  assert.equal(sent, 0);
  assert.equal(parentRefusal(undefined), 'parent_agent_not_found');
  assert.equal(parentRefusal({cwd: '/fixture'}), null);
});

test('a lapsed subscription is read from structured fields only, never from the words of the error', () => {
  // Rule: only errorCode / statusCode decide (audit F3). Text is the classifier's, in the router.
  assert.equal(creationFailureClass({error: 'whatever', errorCode: 'payment_required'}), 'subscription_inactive');
  assert.equal(creationFailureClass({error: 'whatever', statusCode: 402}), 'subscription_inactive');
  assert.equal(creationFailureClass({error: 'Your subscription has expired'}), 'unknown');
  const projected = project({id: 'x', lastError: 'Your subscription has expired', lastErrorCode: 'subscription_expired'});
  assert.equal(projected.lastErrorClass, 'subscription_inactive');
  assert.equal(JSON.stringify(projected).includes('expired'), false);
  // A tool error that mentions a lapsed subscription is not a lapse (audit F3 sample).
  assert.equal(project({id: 'x', status: 'error',
    lastError: 'Request rejected: the subscription_expired webhook test in billing_test.py failed'}).lastErrorClass, undefined);
});

test('a cut of remote text never splits a character', () => {
  // Rule (cutText): 1,999 ASCII characters then an emoji straddle the 2,000-unit limit; the cut ends before the emoji,
  // where a plain slice left a lone high surrogate the router cannot store.
  const error = 'x'.repeat(1999) + '\u{1F600}' + ' and more';
  const {provider_message: cut} = creationFailureText({phase: 'failed', errorCode: 'unknown', error});
  assert.equal(cut, 'x'.repeat(1999));
  assert.equal(cut.isWellFormed(), true);
  assert.equal(cutText('ab\u{1F600}', 4), 'ab\u{1F600}');
});

test('a create failure no field names is unknown and hands its cut text to the router, whatever its words', () => {
  // Rule (audit F1): no word of the text decides a class; these were misread as model, quota or provider failures.
  for (const error of ['Failed to start agent: unknown error (model gpt-5.5)',
    'Invalid request: initialPrompt is too long for model claude-opus-5-5',
    'Invalid thinkingOptionId "xhigh" for model gpt-5.5', 'Directory D:/work/quota-report not found',
    'Timed out refreshing Claude 2 after 120000ms; pending: models']) {
    const creation = {phase: 'failed', errorCode: 'unknown', error};
    assert.equal(creationFailureClass(creation), 'unknown', error);
    assert.deepEqual(creationFailureText(creation), {provider_message: error});
  }
  // A structured code still classifies, and then no text is handed over.
  assert.equal(creationFailureClass({errorCode: 'quota_exceeded', error: 'secret-canary'}), 'quota');
  assert.deepEqual(creationFailureText({errorCode: 'quota_exceeded', error: 'secret-canary'}), {});
  assert.equal(creationFailureText({error: 'x'.repeat(5000)}).provider_message.length, 2000);
  assert.equal(creationFailureClass(undefined), 'unknown');
});

// 2026-11-09: an opencode free-model worker sat `running` on "Provider retry (attempt 1): Free usage exceeded, subscribe
// to Go"; opencode never gives up, so the watcher must stop such a turn and say why, with the provider's own message.
const MINUTE = 60 * 1000;
const T0 = Date.parse('2026-11-09T08:00:00.000Z');
const retryEntry = (attempt, at, message = 'Free usage exceeded, subscribe to Go') =>
  ({provider: 'opencode', timestamp: new Date(at).toISOString(),
    item: {type: 'error', message: `Provider retry (attempt ${attempt}): ${message}`}});
const progress = at => ({provider: 'opencode', timestamp: new Date(at).toISOString(),
  item: {type: 'assistant_message', text: 'working'}});

test("provider retry notices are read from Paseo's own template and omp's structured status line", () => {
  assert.deepEqual(providerRetry(retryEntry(3, T0)),
    {attempt: 3, message: 'Free usage exceeded, subscribe to Go', next: null, at: T0});
  assert.deepEqual(providerRetry({timestamp: new Date(T0).toISOString(),
    item: {type: 'error', message: 'Provider retry (attempt 1)'}}), {attempt: 1, message: null, next: null, at: T0});
  assert.equal(providerRetry({timestamp: new Date(T0).toISOString(),
    item: {type: 'error', message: 'Free usage exceeded, subscribe to Go'}}), null);   // not a retry notice
  assert.equal(providerRetry(progress(T0)), null);
  assert.deepEqual(providerRetry({timestamp: new Date(T0).toISOString(), item: {type: 'tool_call', name: 'omp_auto_retry',
    detail: {type: 'plain_text', text: 'Retrying in 8s: 429 Too Many Requests'},
    metadata: {source: 'omp_auto_retry_start', attempt: 2, maxAttempts: 3, delayMs: 8000}}}),
  {attempt: 2, message: 'Retrying in 8s: 429 Too Many Requests', next: new Date(T0 + 8000).toISOString(), at: T0});
});

test('a retry streak is stuck only after the whole window without progress, and any progress resets it', () => {
  const one = retryStreak([progress(T0 - MINUTE), retryEntry(1, T0)]);
  assert.equal(one.count, 1);
  assert.equal(retryIsStuck(one, T0 + 4 * MINUTE), false);   // one long retry-after does not end the window early
  assert.equal(retryIsStuck(one, T0 + 5 * MINUTE), true);
  // Review F4: a minute of overload with fast retries (opencode backs off 2 s, 4 s, 8 s ...) is not stuck.
  const overload = retryStreak([0, 2, 6, 14, 30, 60].map((s, n) => retryEntry(n + 1, T0 + s * 1000)));
  assert.equal(retryIsStuck(overload, T0 + 61 * 1000), false);
  assert.equal(retryIsStuck(overload, T0 + 4 * MINUTE), false);
  assert.equal(retryIsStuck(overload, T0 + 5 * MINUTE), true);
  assert.equal(retryStreak([retryEntry(1, T0), retryEntry(2, T0 + MINUTE), progress(T0 + 2 * MINUTE)]), null);
  assert.equal(retryStreak([]), null);
});

function stuckFixture({entries, labels = {'router.dispatch_id': 'child'}, timelineError} = {}) {
  const f = watchFixture();
  f.record.deadline = T0 + 24 * 60 * MINUTE;
  const order = [];
  f.setAgent({id: 'child', status: 'running', labels});
  f.client.fetchAgentTimeline = async (id, options) => {
    order.push(['timeline', id, options.direction, options.projection]);
    if (timelineError) throw new Error('secret-prompt-canary');
    return {entries: entries ?? [progress(T0 - MINUTE), retryEntry(1, T0), retryEntry(2, T0 + 2 * MINUTE)]};
  };
  f.client.cancelAgent = async id => order.push(['cancel', id, f.saved.at(-1)?.terminal?.failure_code ?? null]);
  return {...f, order};
}

test('a running worker stuck in provider retry is stopped, its terminal saved first, and the parent told why', async () => {
  const f = stuckFixture();
  assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 2 * MINUTE), false);   // not past its bounds yet
  assert.equal(f.order.filter(([kind]) => kind === 'cancel').length, 0);
  assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 6 * MINUTE), true);
  // Saved before the cancel, so the stop's idle state can never read as a finish.
  assert.deepEqual(f.order.at(-1), ['cancel', 'child', RETRY_STUCK_CODE]);
  assert.deepEqual(f.order[0], ['timeline', 'child', 'tail', 'canonical']);
  assert.equal(f.record.terminal.failure_code, RETRY_STUCK_CODE);
  assert.equal(f.record.terminal.provider_message, 'Free usage exceeded, subscribe to Go');
  assert.equal(f.record.terminal.attempts, 2);
  assert.equal(f.record.terminal.retrying_since, new Date(T0).toISOString());
  assert.equal(f.record.terminal.next, null);
  assert.equal(f.record.terminal.cancelled, true);
  assert.equal(f.record.terminal.partial_work, true);   // it said "working" before it started retrying
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /State: provider retry stuck/);
  assert.match(f.calls[0][1], /Provider message: Free usage exceeded, subscribe to Go/);
  assert.match(f.calls[0][1], /already done part of the work \(it is stopped, not removed\)/);
  assert.doesNotMatch(f.calls[0][1], /before the worker did any work/);
  assert.equal(f.record.status, 'delivered');
  // After the cancel the host says idle: the outcome stays the stuck retry.
  f.setAgent({id: 'child', status: 'idle', attentionReason: 'finished', labels: {'router.dispatch_id': 'child'}});
  assert.deepEqual(notificationEvents({status: 'idle', attentionReason: 'finished',
    labels: {'router.dispatch_id': 'child'}}, f.record, T0 + 7 * MINUTE), [{key: 'terminal', reason: 'provider retry stuck'}]);
});

test('an unreadable timeline, progress after retrying, or a worker bound to another dispatch is left alone', async () => {
  for (const options of [{timelineError: true}, {entries: [retryEntry(1, T0), progress(T0 + MINUTE)]}]) {
    const f = stuckFixture(options);
    assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 60 * MINUTE), false);
    assert.equal(f.record.terminal, undefined);
    assert.equal(f.calls.length, 0);
  }
  const f = stuckFixture({labels: {'router.dispatch_id': 'previous'}});
  f.record.agent_id = 'worker';   // a resumed worker not relabelled for this dispatch yet
  assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 60 * MINUTE), false);
  assert.equal(f.order.length, 0);
});

test('a turn that retried from its prompt on is reported as having done no work', async () => {
  const prompt = {timestamp: new Date(T0 - MINUTE).toISOString(), item: {type: 'user_message', text: 'brief'}};
  const f = stuckFixture({entries: [progress(T0 - 2 * MINUTE), prompt, retryEntry(1, T0)]});
  assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 6 * MINUTE), true);
  assert.equal(f.record.terminal.partial_work, false);
  assert.match(f.calls[0][1], /before the worker did any work; roll this brief again/);
  const streak = retryStreak([retryEntry(1, T0)]);
  assert.equal(workedBeforeRetrying([retryEntry(1, T0)], streak, true), true);   // the prompt is beyond the page
  assert.equal(workedBeforeRetrying([retryEntry(1, T0)], streak, false), false);
});

test('a stop that fails is told to the parent, never reported as stopped', async () => {
  const f = stuckFixture();
  let tries = 0;
  f.client.cancelAgent = async () => {tries++; throw new Error('secret-prompt-canary');};
  assert.equal(await notificationStep(f.client, f.record, f.persist, T0 + 6 * MINUTE), true);
  assert.equal(tries, 2);   // retried once
  assert.equal(f.record.terminal.cancelled, false);
  assert.match(f.calls[0][1], /Stopping the worker failed, so it may still be running/);
  assert.match(f.calls[0][1], /cancel_agent \(agentId: child\)/);
  assert.doesNotMatch(f.calls[0][1], /secret-prompt-canary/);
});

test("a worker whose turn failed carries the provider's error text into its terminal", async () => {
  // opencode 2.2.6 (2026-11-09) fails a free model at once instead of retrying.
  const message = 'Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models.';
  const f = watchFixture();
  f.setAgent({id: 'child', status: 'error', attentionReason: 'error', lastError: message});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.record.terminal.failure_code, TURN_FAILED_CODE);
  assert.equal(f.record.terminal.provider_message, message);
  assert.match(f.calls[0][1], new RegExp(`The worker's turn ended with this error: ${message.replace(/[.]/g, '\\.')}`));
  // Review 2 R3: the bridge does not know yet whether this is the provider's doing, so it does not say so.
  assert.doesNotMatch(f.calls[0][1], /Provider error/);
  const plain = watchFixture();
  plain.setAgent({id: 'child', status: 'error'});
  await notificationStep(plain.client, plain.record, plain.persist, 10);
  assert.equal(plain.record.terminal.failure_code, undefined);   // no provider text, nothing to classify
});

test('a finished turn records whether it ended on the model reply; a cancel mid-retry or mid-tool does not', async () => {
  // Review 2 R1: Paseo's idle/finished reads the same after a cancel; only a turn ending on the reply may lift a hold.
  const prompt = {timestamp: new Date(T0).toISOString(), item: {type: 'user_message', text: 'brief'}};
  const tool = {timestamp: new Date(T0).toISOString(), item: {type: 'tool_call', name: 'shell'}};
  assert.equal(endedOnReply([prompt, tool, progress(T0 + 1000)]), true);
  assert.equal(endedOnReply([prompt, retryEntry(1, T0 + 1000)]), false);   // cancelled while retrying
  assert.equal(endedOnReply([prompt, progress(T0), retryEntry(1, T0 + 1000), progress(T0 + 2000)]), false);
  assert.equal(endedOnReply([prompt, progress(T0), tool]), false);           // cancelled in a tool call
  assert.equal(endedOnReply([prompt]), false);                                // cancelled before any reply
  assert.equal(endedOnReply([]), false);
  for (const [entries, replied] of [[[prompt, progress(T0 + 1000)], true], [[prompt, retryEntry(1, T0 + 1000)], false]]) {
    const f = watchFixture();
    f.client.fetchAgentTimeline = async () => ({entries});
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
    assert.equal(f.record.terminal.reason, 'finished');
    assert.equal(f.record.terminal.replied, replied);
  }
});

test("a resumed worker's error from its previous turn is not this dispatch's provider failure", async () => {
  // Review 2 R4: Paseo clears lastError when a turn starts; before this turn started it is the previous turn's.
  const message = 'Free usage limit reached.';
  const record = {dispatch_id: 'd2', agent_id: 'child', created_at: 5000};
  assert.deepEqual(turnFailure({lastError: message, lastUserMessageAt: new Date(4000).toISOString()}, record), {});
  assert.equal(turnFailure({lastError: message, lastUserMessageAt: new Date(6000).toISOString()}, record).failure_code,
    TURN_FAILED_CODE);
  assert.equal(turnFailure({lastError: message}, {...record, started: true}).failure_code, TURN_FAILED_CODE);
  assert.equal(turnFailure({lastError: message}, {dispatch_id: 'child', agent_id: 'child'}).failure_code, TURN_FAILED_CODE);
  const f = watchFixture();
  Object.assign(f.record, {dispatch_id: 'd2', agent_id: 'child', created_at: 5000, deadline: 60_000});
  f.setAgent({id: 'child', status: 'error', lastError: message, labels: {'router.dispatch_id': 'd2'},
    lastUserMessageAt: new Date(4000).toISOString()});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 6000), true);
  assert.equal(f.record.terminal.reason, 'error');
  assert.equal(f.record.terminal.failure_code, undefined);
  assert.doesNotMatch(f.calls[0][1], /ended with this error/);
});

test('provider_models reads live models per provider with structural ids and aliases, and reports disabled or unreadable providers', async () => {
  const fake = {
    getProvidersSnapshot: async () => ({
      providers: [
        {provider: 'antigravity-resilient', enabled: true, status: 'ready'},
        {provider: 'claude', enabled: true, status: 'ready'},
        {provider: 'codex-disabled', enabled: false, status: 'disabled'},
        {provider: 'opencode-broken', enabled: true, status: 'error'},
      ],
    }),
    listProviderModels: async provider => {
      if (provider === 'antigravity-resilient') {
        return {
          models: [
            {id: 'gemini-3.8-flash-high', label: 'Gemini 3.8 Flash (High)'},
            {id: 'claude-sonnet-4-6', label: 'Claude Sonnet 4.6 (Thinking)'},
          ],
        };
      }
      if (provider === 'claude') {
        return {
          models: [
            {id: 'claude-fable-5', aliases: ['claude-fable-5[1m]'], label: 'Fable 5'},
            {id: 'claude-opus-5-5', aliases: ['claude-opus-5-5[1m]'], label: 'Opus 5.5'},
          ],
        };
      }
      if (provider === 'opencode-broken') {
        return {models: [], error: 'secret-provider-error-canary'};
      }
      throw new Error('secret-throw-canary');
    },
  };
  const res = await execute(fake, {
    operation: 'provider_models',
    providers: ['antigravity-resilient', 'claude', 'codex-disabled', 'opencode-broken', 'missing-provider'],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.providers['antigravity-resilient'], {
    ok: true,
    status: 'ready',
    models: [
      {id: 'gemini-3.8-flash-high', label: 'Gemini 3.8 Flash (High)'},
      {id: 'claude-sonnet-4-6', label: 'Claude Sonnet 4.6 (Thinking)'},
    ],
  });
  assert.deepEqual(res.providers.claude, {
    ok: true,
    status: 'ready',
    models: [
      {id: 'claude-fable-5', aliases: ['claude-fable-5[1m]'], label: 'Fable 5'},
      {id: 'claude-opus-5-5', aliases: ['claude-opus-5-5[1m]'], label: 'Opus 5.5'},
    ],
  });
  assert.deepEqual(res.providers['codex-disabled'], {
    ok: false,
    status: 'disabled',
    error: 'provider_disabled',
    models: [],
  });
  assert.deepEqual(res.providers['opencode-broken'], {
    ok: false,
    status: 'error',
    error: 'model_list_unavailable',
    models: [],
  });
  // A provider Paseo's snapshot does not list (e.g. a LiteLLM proxy account) is not Paseo's: no models call at all.
  assert.deepEqual(res.providers['missing-provider'], {
    ok: false,
    status: 'unknown_provider',
    error: 'unknown_provider',
    models: [],
  });
  assert(!JSON.stringify(res).includes('canary'));
  assert.deepEqual(normalizeProviderModels([{id: ' m1 ', aliases: [' a1 ', '', null], label: ' L1 '}, null, {}]),
    [{id: 'm1', aliases: ['a1'], label: 'L1'}]);
});

test('provider_models keeps each model its own thinking options, an empty list included, and its default', () => {
  assert.deepEqual(normalizeProviderModels([
    {id: 'base', aliases: ['base-low', 'base-high'], thinkingOptions: [{id: 'low', label: 'Low'}, {id: ' high '}, {}],
      defaultThinkingOptionId: 'high'},
    {id: 'plain', thinkingOptions: [], defaultThinkingOptionId: null},
    {id: 'unlisted'},
  ]), [
    {id: 'base', aliases: ['base-low', 'base-high'], thinkingOptionIds: ['low', 'high'], defaultThinkingOptionId: 'high'},
    {id: 'plain', thinkingOptionIds: []},
    {id: 'unlisted'},
  ]);
});

test('provider_models cannot tell a Paseo provider apart without the snapshot, so an unread snapshot reports unavailable', async () => {
  const asked = [];
  const fake = {
    getProvidersSnapshot: async () => { throw new Error('secret-snapshot-canary'); },
    listProviderModels: async provider => {
      asked.push(provider);
      if (provider === 'claude') return {models: [{id: 'claude-opus-5-5'}]};
      throw new Error('secret-throw-canary');
    },
  };
  const res = await execute(fake, {operation: 'provider_models', providers: ['claude', 'llmproxy']});
  assert.deepEqual(asked.sort(), ['claude', 'llmproxy']);
  assert.deepEqual(res.providers.claude, {ok: true, status: 'ready', models: [{id: 'claude-opus-5-5'}]});
  assert.deepEqual(res.providers.llmproxy,
    {ok: false, status: 'unavailable', error: 'model_list_unavailable', models: []});
  assert(!JSON.stringify(res).includes('canary'));
});

// Owner requirement 2026-11-10: a failed attempt goes to AgentCompass's fallback step first; the parent hears only the
// final outcome, once, with the attempts listed.
test('a failed attempt that AgentCompass relaunched tells the parent nothing and ends this watcher', async () => {
  for (const agent of [{status: 'error'}, {status: 'running', providerUnavailable: true}]) {
    const f = watchFixture();
    f.setAgent(agent);
    const asked = [];
    const done = await notificationStep(f.client, f.record, f.persist, 10, async record => {
      asked.push(structuredClone(record));
      return {action: 'relaunched', dispatch_id: 'child-2', root_dispatch_id: 'child', lines: ['attempt 1: a', 'attempt 2: b']};
    });
    assert.equal(done, true);
    assert.equal(f.calls.length, 0);
    assert.equal(f.record.status, 'relaunched');
    // The terminal was saved before the step ran, so the registry's observation reads it.
    assert.equal(asked[0].terminal.reason, 'error');
    assert.equal(f.saved.find(s => s.fallback?.status === 'running').terminal.reason, 'error');
    assert.equal(await notificationStep(f.client, f.record, f.persist, 20, async () => assert.fail('ran twice')), true);
    assert.equal(f.calls.length, 0);
  }
});

test('a dispatch with no candidate left sends one notification listing every attempt', async () => {
  const f = watchFixture();
  f.setAgent({status: 'error'});
  const text = 'AgentCompass retried or relaunched this brief on every startable candidate and none is left:\n' +
    'attempt 1: m1 on a1 failed: worker_error; switched to m2 on a2\nattempt 2: m2 on a2 failed: worker_error';
  const outcome = {action: 'final', result: 'blocked', root_dispatch_id: 'root', text,
    lines: ['attempt 1: m1 on a1 failed: worker_error; switched to m2 on a2', 'attempt 2: m2 on a2 failed: worker_error']};
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10, async () => outcome), true);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /^\[AgentCompass worker notification\]\nDispatch: root\nAttempt dispatch: child\n/);
  assert.match(f.calls[0][1], /State: blocked\n/);
  assert.match(f.calls[0][1], /switched to m2 on a2/);
  assert(!/roll this brief again/.test(f.calls[0][1]));
  await notificationStep(f.client, f.record, f.persist, 20, async () => assert.fail('ran twice'));
  assert.equal(f.calls.length, 1);
});

test('a relaunch that could not be started sends one notification with its own text, not the failed worker\'s', async () => {
  const f = watchFixture();
  f.setAgent({status: 'error'});
  const text = 'AgentCompass could not start the next attempt of this brief after its failure, so nothing is running it:\n' +
    'attempt 1: m1 on a1 failed: worker_error; switched to m2 on a2\nattempt 2: m2 on a2 failed: not_prepared (x)\n' +
    'The brief did not start. Roll it again to route it afresh (nothing holds it now), or tell the user.';
  const outcome = {action: 'final', result: 'not_relaunched', root_dispatch_id: 'root', text,
    lines: ['attempt 1: m1 on a1 failed: worker_error; switched to m2 on a2', 'attempt 2: m2 on a2 failed: not_prepared (x)']};
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10, async () => outcome), true);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0][1], /State: not_relaunched\n/);
  assert.match(f.calls[0][1], /The brief did not start/);
  await notificationStep(f.client, f.record, f.persist, 20, async () => assert.fail('ran twice'));
  assert.equal(f.calls.length, 1);
});

test('a failure the fallback step declines or cannot read is reported as before', async () => {
  for (const outcome of [null, {action: 'disabled'}, {action: 'final', result: 'declined', lines: ['attempt 1: x']}]) {
    const f = watchFixture();
    f.setAgent({status: 'error'});
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10, async () => outcome), true);
    assert.equal(f.calls.length, 1);
    assert.match(f.calls[0][1], /State: error\n/);
    assert.match(f.calls[0][1], /ended in an error and the provider gave no message; it left no final reply/);
    assert.doesNotMatch(f.calls[0][1], /get_agent_activity/);
  }
  // A finish never goes to the fallback step.
  const f = watchFixture();
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10, async () => assert.fail('finish')), true);
  assert.equal(f.calls.length, 1);
});

// A fallback step whose process ends without an answer ended its claim with it (dispatch_registry.claim_held): the
// watcher runs the same step once more, and when that ends the same way it closes the attempt first
// (`--dispatch-action abandon`, dispatch_fallback.abandon), so its one notice says what the registry says.
test('a fallback step that ends without an answer runs once more, then the attempt is closed and told once', async () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-abandon-'));
  const saved = {fallback: process.env.AGENTCOMPASS_FALLBACK_ARGV, abandon: process.env.AGENTCOMPASS_ABANDON_ARGV};
  try {
    const runs = path.join(folder, 'runs.txt'), dies = path.join(folder, 'dies.mjs'), closes = path.join(folder, 'closes.mjs');
    const text = 'AgentCompass hit an internal error of its own while starting the next attempt of this brief after its ' +
      'failure, so nothing is running it:\nattempt 1: m1 on a1 failed: worker_error\nthe next attempt could not be ' +
      'chosen: step_stopped (the step that relaunches it ended twice without an answer)';
    fs.writeFileSync(dies, `import fs from 'node:fs'; fs.appendFileSync(${JSON.stringify(runs)}, 'fallback,'); process.exit(3);`);
    fs.writeFileSync(closes, `import fs from 'node:fs'; fs.appendFileSync(${JSON.stringify(runs)}, 'abandon,'); ` +
      `console.log(JSON.stringify(${JSON.stringify({action: 'final', result: 'not_relaunched', root_dispatch_id: 'root',
        text, lines: ['attempt 1: m1 on a1 failed: worker_error']})}));`);
    process.env.AGENTCOMPASS_FALLBACK_ARGV = JSON.stringify([process.execPath, dies]);
    process.env.AGENTCOMPASS_ABANDON_ARGV = JSON.stringify([process.execPath, closes]);
    const f = watchFixture();
    f.setAgent({status: 'error'});
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
    assert.equal(fs.readFileSync(runs, 'utf8'), 'fallback,fallback,abandon,');
    assert.equal(f.calls.length, 1);
    assert.match(f.calls[0][1], /State: not_relaunched\n/);
    assert.match(f.calls[0][1], /ended twice without an answer/);
    assert.equal(await notificationStep(f.client, f.record, f.persist, 20), true);
    assert.equal(f.calls.length, 1);
  } finally {
    for (const [key, value] of [['AGENTCOMPASS_FALLBACK_ARGV', saved.fallback], ['AGENTCOMPASS_ABANDON_ARGV', saved.abandon]])
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    fs.rmSync(folder, {recursive: true, force: true});
  }
  // The retry that answers is the outcome: nothing is closed.
  const g = watchFixture();
  g.setAgent({status: 'error'});
  const asked = [];
  assert.equal(await notificationStep(g.client, g.record, g.persist, 10, async (record, action) => {
    asked.push(action);
    return asked.length === 1 ? null : {action: 'relaunched', dispatch_id: 'child-2'};
  }), true);
  assert.deepEqual(asked, ['fallback', 'fallback']);
  assert.equal(g.record.status, 'relaunched');
  assert.equal(g.calls.length, 0);
  assert.equal(abandonArgv({}), null);
  assert.deepEqual(abandonArgv({AGENTCOMPASS_ABANDON_ARGV: '["agentcompass","dispatch"]'}), ['agentcompass', 'dispatch']);
});

test('another observer relaunching the attempt makes this watcher look again later', async () => {
  const f = watchFixture();
  f.setAgent({status: 'error'});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10, async () => ({action: 'pending'})), false);
  assert.equal(f.calls.length, 0);
  assert.equal(await notificationStep(f.client, f.record, f.persist, 20,
    async () => ({action: 'relaunched', dispatch_id: 'child-2'})), true);
  assert.equal(f.calls.length, 0);
});

test('a scheduled same-model retry runs the fallback step again only once it is due, and tells the parent nothing', async () => {
  const f = watchFixture();
  f.setAgent({status: 'error'});
  const retryAt = new Date(100000).toISOString();
  f.record.deadline = 50;   // a retry past the watch keeps the watcher until the retry has been seen
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10,
    async () => ({action: 'scheduled', retry_at: retryAt, root_dispatch_id: 'child'})), false);
  assert.deepEqual([f.record.fallback.status, f.record.fallback.retry_at], ['scheduled', retryAt]);
  assert(f.record.deadline >= 100000 + 30 * 60 * 1000);
  assert.equal(f.saved.at(-1).fallback.status, 'scheduled');   // persisted: a restarted watcher waits too
  assert.equal(await notificationStep(f.client, f.record, f.persist, 99999, async () => assert.fail('ran early')), false);
  const asked = [];
  assert.equal(await notificationStep(f.client, f.record, f.persist, 100001, async record => {
    asked.push(record.dispatch_id);
    return {action: 'relaunched', dispatch_id: 'child-2', root_dispatch_id: 'child'};
  }), true);
  assert.deepEqual(asked, ['child']);
  assert.equal(f.record.status, 'relaunched');
  assert.equal(f.calls.length, 0);
});

test('a scheduled retry the parent canceled ends this watcher silently; one retired past its wait is reported once', async () => {
  const retryAt = new Date(100000).toISOString();
  const canceled = watchFixture();
  canceled.setAgent({status: 'error'});
  await notificationStep(canceled.client, canceled.record, canceled.persist, 10, async () => ({action: 'scheduled', retry_at: retryAt}));
  assert.equal(await notificationStep(canceled.client, canceled.record, canceled.persist, 100001,
    async () => ({action: 'final', result: 'canceled', root_dispatch_id: 'child', text: 'canceled'})), true);
  assert.equal(canceled.record.status, 'canceled');
  assert.equal(canceled.calls.length, 0);
  const expired = watchFixture();
  expired.setAgent({status: 'error'});
  await notificationStep(expired.client, expired.record, expired.persist, 10, async () => ({action: 'scheduled', retry_at: retryAt}));
  const text = 'AgentCompass scheduled a retry of this brief on the same model after a transient provider failure, but ' +
    'nothing started it before the wait the task allows (can_wait_hours) ran out, so the retry is retired.';
  assert.equal(await notificationStep(expired.client, expired.record, expired.persist, 100001,
    async () => ({action: 'final', result: 'retry_expired', root_dispatch_id: 'child', text})), true);
  assert.equal(expired.calls.length, 1);
  assert.match(expired.calls[0][1], /State: retry_expired\n/);
  assert(expired.calls[0][1].includes('can_wait_hours'));
});

test('a worker the parent resumed ends a scheduled retry or error step silently with no switched-to notice', async () => {
  const retryAt = new Date(100000).toISOString();
  const scheduled = watchFixture();
  scheduled.setAgent({status: 'error'});
  await notificationStep(scheduled.client, scheduled.record, scheduled.persist, 10,
    async () => ({action: 'scheduled', retry_at: retryAt}));
  assert.equal(agentResumed({status: 'error'}, scheduled.record), false);
  assert.equal(agentResumed({status: 'running'}, {terminal: {cancelled: false}}), false);
  scheduled.setAgent({status: 'running'});
  assert.equal(agentResumed({status: 'running'}, scheduled.record), true);
  // Before retry_at, seeing the worker running again wakes the fallback step to retire the retry and stays silent.
  let asked = 0;
  assert.equal(await notificationStep(scheduled.client, scheduled.record, scheduled.persist, 500, async () => {
    asked++;
    return {action: 'final', result: 'resumed', root_dispatch_id: 'child', text: 'resumed'};
  }), true);
  assert.equal(asked, 1);
  assert.equal(scheduled.record.status, 'resumed');
  assert.equal(scheduled.calls.length, 0);
  // Direct `resumed` on an error sighting sends neither an error nor a switched-to notice.
  const direct = watchFixture();
  direct.setAgent({status: 'error'});
  assert.equal(await notificationStep(direct.client, direct.record, direct.persist, 10,
    async () => ({action: 'final', result: 'resumed', root_dispatch_id: 'child', text: 'resumed'})), true);
  assert.equal(direct.record.status, 'resumed');
  assert.equal(direct.calls.length, 0);
});

test('the relaunched attempt reports its finish under the parent dispatch with the attempts', async () => {
  const state = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-attempts-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = state;
  try {
    const file = notificationFile('child');
    fs.mkdirSync(path.dirname(file), {recursive: true});
    fs.writeFileSync(`${file}.attempts`, JSON.stringify({root_dispatch_id: 'root',
      lines: ['attempt 1: m1 on a1 failed: create_failed:unknown:INVALID_MODEL; switched to m2 on a2', 'attempt 2: m2 on a2 (running)']}));
    assert.equal(attemptsNote(file).root_dispatch_id, 'root');
    const f = watchFixture();
    assert.equal(await notificationStep(f.client, f.record, f.persist, 10, null), true);
    assert.match(f.calls[0][1], /Dispatch: root\nAttempt dispatch: child\nWorker: child\nState: finished\nContinuation: [^\n]+\n[^\n]+\nAttempts:\n- attempt 1: m1 on a1 failed: create_failed:unknown:INVALID_MODEL; switched to m2 on a2\n/);
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(state, {recursive: true, force: true});
  }
});

test('the fallback command comes only from AGENTCOMPASS_FALLBACK_ARGV and its JSON answer is read', async () => {
  assert.equal(fallbackArgv({}), null);
  assert.equal(fallbackArgv({AGENTCOMPASS_FALLBACK_ARGV: 'not json'}), null);
  assert.equal(fallbackArgv({AGENTCOMPASS_FALLBACK_ARGV: '[]'}), null);
  assert.deepEqual(fallbackArgv({AGENTCOMPASS_FALLBACK_ARGV: '["agentcompass","dispatch"]'}), ['agentcompass', 'dispatch']);
  assert.equal(await runFallback('d1', null), null);
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-fallback-'));
  try {
    const answer = path.join(folder, 'answer.mjs'), silent = path.join(folder, 'silent.mjs');
    fs.writeFileSync(answer, 'const i = process.argv.indexOf("--dispatch-id"); ' +
      'console.log(JSON.stringify({action: "relaunched", dispatch_id: process.argv[i + 1] + "-2"}, null, 2));');
    fs.writeFileSync(silent, 'console.log("no json");');
    assert.deepEqual(await runFallback('d1', [process.execPath, answer]), {action: 'relaunched', dispatch_id: 'd1-2'});
    assert.equal(await runFallback('d1', [process.execPath, silent]), null);
  } finally { fs.rmSync(folder, {recursive: true, force: true}); }
  assert.equal(await runFallback('d1', [path.join(os.tmpdir(), 'no-such-agentcompass-binary')]), null);
});

test('the watcher settles the registry from AGENTCOMPASS_SETTLE_ARGV before it unlocks', async () => {
  assert.equal(settleArgv({}), null);
  assert.equal(settleArgv({AGENTCOMPASS_SETTLE_ARGV: 'not json'}), null);
  assert.equal(settleArgv({AGENTCOMPASS_SETTLE_ARGV: '[]'}), null);
  assert.deepEqual(settleArgv({AGENTCOMPASS_SETTLE_ARGV: '["agentcompass","dispatch"]'}), ['agentcompass', 'dispatch']);
  assert.equal(await settleBeforeExit(null), null);
  assert.equal(await settleBeforeExit({}), null);
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-settle-'));
  try {
    const answer = path.join(folder, 'answer.mjs');
    fs.writeFileSync(answer, 'const i = process.argv.indexOf("--dispatch-id"); ' +
      'console.log(JSON.stringify({state: "completed", dispatch_id: process.argv[i + 1]}));');
    assert.deepEqual(await settleBeforeExit({dispatch_id: 'd5706c25'}, [process.execPath, answer]),
      {state: 'completed', dispatch_id: 'd5706c25'});
  } finally { fs.rmSync(folder, {recursive: true, force: true}); }
  const source = fs.readFileSync(fileURLToPath(new URL('./paseo_dispatch_bridge.mjs', import.meta.url)), 'utf8');
  const body = source.slice(source.indexOf('async function watch('), source.indexOf('export function canonicalPath'));
  const exit = body.slice(body.lastIndexOf('finally {'));
  assert.match(exit, /await settleBeforeExit\(record\)/);
  assert.ok(exit.indexOf('await settleBeforeExit(record)') < exit.indexOf('unlinkSync(lock)'));
});

test('Paseo placement sends workspaceId only when verified for that exact cwd and refuses ancestor-only directories before create', async () => {
  const seenOptions = [];
  const id = '22334455-6677-4888-9999-aabbccddeeff';
  const baseRequest = {provider: 'claude/claude-sonnet-4-6', title: 'fixture', initialPrompt: 'p', labels: {'router.dispatch_id': id}};

  // 1. Exact workspace match (across slash/case/trailing-separator differences) -> sends matching workspaceId + cwd.
  const exactClient = {
    fetchAgent: async () => ({agent: {cwd: 'D:\\work\\games', workspaceId: 'wks_parent'}}),
    fetchWorkspaces: async () => ({
      entries: [
        {id: 'wks_parent', workspaceDirectory: 'D:\\work\\games'},
        {id: 'wks_exact', workspaceDirectory: 'D:\\work\\games\\space_trader'},
      ],
      pageInfo: {hasMore: false, nextCursor: null},
    }),
    createAgent: async options => {seenOptions.push(options); return {id, provider: 'claude', model: 'claude-sonnet-4-6', status: 'running', labels: options.labels};},
  };
  const exact = await execute(exactClient, {operation: 'create', dispatch_id: id, parent_id: 'parent',
    request: {...baseRequest, cwd: 'd:/work/games/space_trader/'}}, notifier);
  assert.equal(exact.ok, true);
  assert.equal(seenOptions.length, 1);
  assert.equal(seenOptions[0].workspaceId, 'wks_exact');
  assert.equal(seenOptions[0].cwd, 'd:/work/games/space_trader/');

  // 2. Only enclosing workspace exists -> refuses before createAgent; never sends ancestor workspaceId.
  let ancestorCreates = 0;
  const ancestorOnlyClient = {
    fetchAgent: async () => ({agent: {cwd: 'D:\\work\\games', workspaceId: 'wks_parent'}}),
    fetchWorkspaces: async () => ({
      entries: [{id: 'wks_parent', workspaceDirectory: 'D:\\work\\games'}],
      pageInfo: {hasMore: false, nextCursor: null},
    }),
    createAgent: async () => {ancestorCreates++; return {};},
  };
  const refused = await execute(ancestorOnlyClient, {operation: 'create', dispatch_id: id, parent_id: 'parent',
    request: {...baseRequest, cwd: 'D:/work/games/space_trader'}}, notifier);
  assert.deepEqual([refused.ok, refused.sent, refused.error, ancestorCreates],
    [false, false, 'paseo_workspace_not_found_for_directory', 0]);
  assert.deepEqual(refused.enclosing_directories, ['D:\\work\\games']);
  assert(!JSON.stringify(refused).includes('wks_'));

  // 3. Parent has no workspaceId and parent.cwd === target cwd -> omits workspaceId and sends cwd.
  const noWksOptions = [];
  const cwdOnlyClient = {
    fetchAgent: async () => ({agent: {cwd: 'D:\\work\\standalone'}}),
    fetchWorkspaces: async () => ({entries: [], pageInfo: {hasMore: false, nextCursor: null}}),
    createAgent: async options => {noWksOptions.push(options); return {id, provider: 'claude', model: 'claude-sonnet-4-6', status: 'running', labels: options.labels};},
  };
  const cwdOnly = await execute(cwdOnlyClient, {operation: 'create', dispatch_id: id, parent_id: 'parent',
    request: {...baseRequest, cwd: 'd:/work/standalone'}}, notifier);
  assert.equal(cwdOnly.ok, true);
  assert.equal(noWksOptions.length, 1);
  assert.equal('workspaceId' in noWksOptions[0], false);
  assert.equal(noWksOptions[0].cwd, 'd:/work/standalone');

  // 4. Unreadable workspace list refuses before createAgent instead of failing open.
  let unreadableCreates = 0;
  const unreadableClient = {
    fetchAgent: async () => ({agent: {cwd: 'E:/other', workspaceId: 'wks_other'}}),
    fetchWorkspaces: async () => {throw new Error('socket closed');},
    createAgent: async () => {unreadableCreates++; return {};},
  };
  const unreadable = await execute(unreadableClient, {operation: 'create', dispatch_id: id, parent_id: 'parent',
    request: {...baseRequest, cwd: 'E:/target'}}, notifier);
  assert.deepEqual([unreadable.ok, unreadable.sent, unreadable.error, unreadableCreates],
    [false, false, 'paseo_workspaces_unreadable', 0]);
});

test('creationFailureCode strips generic unknown wire code and creationFailureClass separates request from candidate refusals without leaking text', () => {
  assert.deepEqual(creationFailureCode({errorCode: 'unknown'}), {});
  assert.deepEqual(creationFailureCode({errorCode: 'INVALID_MODEL'}), {failure_code: 'INVALID_MODEL'});

  // Paseo workspace/request refusals map to request_invalid, never candidate failure classes.
  assert.equal(creationFailureClass({failedStage: 'workspace', errorCode: 'unknown', error: 'secret path canary'}), 'request_invalid');
  assert.equal(creationFailureClass({errorCode: 'branch_already_checked_out', error: 'secret branch canary'}), 'request_invalid');
  const snap = creationRecord;
  assert.equal(typeof snap, 'function');
  // Structured candidate codes map to candidate classes; unclassified errors stay unknown.
  assert.equal(creationFailureClass({errorCode: 'INVALID_MODEL'}), 'model_unavailable');
  assert.equal(creationFailureClass({errorCode: 'QUOTA_EXCEEDED'}), 'quota');
  assert.equal(creationFailureClass({errorCode: 'PROVIDER_UNAVAILABLE'}), 'provider_unavailable');
  assert.equal(creationFailureClass({errorCode: 'unknown', error: 'opaque internal failure'}), 'unknown');
});

// ---- refusal conditions and what a completion notice says ended the worker (audit 2026-11-21, findings 2, 7b, 10) ----

const resumeInput = {operation: 'resume', dispatch_id: 'cond-new', parent_id: 'parent', agent_id: 'worker',
  request: {provider: 'claude/m', title: 't', initialPrompt: 'p', labels: {'router.dispatch_id': 'cond-new'}}};
const conditionFor = async worker => {
  const client = {fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : worker})};
  return execute(client, resumeInput, notifier);
};
const resumable = {id: 'worker', provider: 'claude', model: 'm', status: 'idle', labels: {'router.parent_id': 'parent', 'router.dispatch_id': 'old'}};

test('a refused resume says which state refused, in the fixed order, beside the unchanged code', async () => {
  const cases = [
    [{status: 'running'}, 'running'],
    [{status: 'initializing'}, 'initializing'],
    [{status: 'error'}, 'error'],
    [{attentionReason: 'error'}, 'error'],
    [{providerUnavailable: true}, 'provider_unavailable'],
    [{pendingPermissions: [{id: 'p'}]}, 'permission_pending'],
    // several hold: the first of the order wins
    [{status: 'running', providerUnavailable: true, pendingPermissions: [{id: 'p'}]}, 'running'],
    [{status: 'error', providerUnavailable: true, pendingPermissions: [{id: 'p'}]}, 'error'],
    [{providerUnavailable: true, pendingPermissions: [{id: 'p'}]}, 'provider_unavailable'],
  ];
  for (const [state, condition] of cases) {
    const result = await conditionFor({...resumable, ...state});
    assert.deepEqual([result.ok, result.sent, result.error, result.condition], [false, false, 'worker_not_idle', condition], JSON.stringify(state));
  }
});

test('a refused resume of a missing worker says whether it is absent or archived', async () => {
  const absent = await execute({fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : null})}, resumeInput, notifier);
  assert.deepEqual([absent.error, absent.condition], ['worker_not_found', 'absent']);
  const archived = await conditionFor({...resumable, archivedAt: '2026-11-07T00:00:00Z'});
  assert.deepEqual([archived.error, archived.condition], ['worker_not_found', 'archived']);
});

test('a refused send after the relabel carries the class of the failure and no text of it', async () => {
  const canary = 'secret-host-text-canary C:/secret/path token-123';
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-condition-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = stateDir;
  try {
    for (const [thrown, expected] of [
      [Object.assign(new Error(canary), {name: 'DaemonRpcError'}), 'daemon_error'],
      [new TypeError(canary), 'bridge_error'],
    ]) {
      const client = {
        fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : {...resumable, labels: {'router.parent_id': 'parent'}}}),
        updateAgent: async () => {},
        sendMessage: async () => { throw thrown; },
      };
      const result = await execute(client, resumeInput, notifier);
      assert.deepEqual([result.error, result.condition], ['host_resume_failed', expected]);
      assert.equal(JSON.stringify(result).includes('canary'), false);
      assert.equal(JSON.stringify(result).includes('secret'), false);
    }
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(stateDir, {recursive: true, force: true});
  }
});

test('a resume send whose outcome is not known keeps the worker bound and is not reported as refused', async () => {
  // The daemon can take the turn after the request timed out or the connection dropped. Reporting `sent: false` lets
  // the router create a second worker beside a worker that then runs the same brief.
  for (const thrown of [
    Object.assign(new Error('x'), {name: 'DaemonConnectionError', code: 'DAEMON_REQUEST_TIMEOUT'}),
    Object.assign(new Error('x'), {name: 'DaemonConnectionError', code: 'DAEMON_CONNECTION_LOST'}),
    new Error('agent_request_outcome_unknown'),
  ]) {
    const updates = [];
    const client = {
      fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : resumable}),   // the turn is not shown yet
      updateAgent: async (id, patch) => { updates.push(patch.labels['router.dispatch_id']); },
      sendMessage: async () => { throw thrown; },
    };
    const result = await execute(client, resumeInput, notifier);
    assert.deepEqual([result.ok, result.sent, result.error], [false, true, 'resume_outcome_uncertain_reconcile_by_agent']);
    assert.deepEqual(updates, ['cond-new']);   // bound to this dispatch, and not rolled back to the old one
  }
});

test('a resume that was not sent leaves no label of its dispatch, on an untitled worker too', async () => {
  // Paseo merges a label patch and never removes a key, and its client refuses a null name (the SDK's request schema).
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-rollback-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = stateDir;
  try {
    let worker = {...resumable, title: null, labels: {'paseo.parent-agent-id': 'parent'}};
    const client = {
      fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : worker}),
      updateAgent: async (id, patch) => {
        if ('name' in patch && typeof patch.name !== 'string') throw new TypeError('name must be a string');
        worker = {...worker, labels: {...worker.labels, ...patch.labels}};
      },
      sendMessage: async () => { throw Object.assign(new Error('refused'), {name: 'DaemonRpcError'}); },
    };
    const result = await execute(client, resumeInput, notifier);
    assert.deepEqual([result.sent, result.error], [false, 'host_resume_failed']);
    assert.deepEqual(worker.labels, {'paseo.parent-agent-id': 'parent', 'router.dispatch_id': ''});
    // The blanked label is no owner and no dispatch: the next resume of this worker is admitted.
    const next = await execute({...client, sendMessage: async () => {}}, resumeInput, notifier);
    assert.equal(next.ok, true);
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(stateDir, {recursive: true, force: true});
  }
});

test('a relabel whose outcome is not known is put back before the resume is reported as not sent', async () => {
  // The label may be on the worker although the request timed out. A worker created in its place must be the only
  // one carrying this dispatch; when the old labels cannot be put back either, the worker stays bound and nothing is
  // created beside it.
  const timeout = Object.assign(new Error('x'), {name: 'DaemonConnectionError', code: 'DAEMON_REQUEST_TIMEOUT'});
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-relabel-'));
  const previous = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = stateDir;
  try {
    for (const [restores, expected] of [[true, [false, 'host_resume_failed']],
                                        [false, [true, 'resume_outcome_uncertain_reconcile_by_agent']]]) {
      const updates = [];
      const client = {
        fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : resumable}),
        updateAgent: async (id, patch) => {
          updates.push(patch.labels['router.dispatch_id']);
          if (updates.length === 1 || !restores) throw timeout;
        },
        sendMessage: async () => { throw new Error('never sent'); },
      };
      const result = await execute(client, resumeInput, notifier);
      assert.deepEqual([result.sent, result.error], expected);
      assert.deepEqual(updates, ['cond-new', 'old']);
    }
  } finally {
    if (previous === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = previous;
    fs.rmSync(stateDir, {recursive: true, force: true});
  }
});

// A class is read from what the real SDK raises, so these use its own classes and clients (the daemon is never needed).
const sdkModule = await import(pathToFileURL(require.resolve('@getpaseo/client/internal/daemon-client')).href);
const {WebSocket: SdkWebSocket, WebSocketServer: SdkWebSocketServer} = require('ws');
const sdkClient = (url, extra = {}) => new sdkModule.DaemonClient({url, clientId: randomUUID(), clientType: 'cli',
  appVersion: PASEO_CLIENT_VERSION, localCredential: () => 'x', reconnect: {enabled: false}, ...extra,
  webSocketFactory: (target, config) => new SdkWebSocket(target, {headers: config?.headers, protocols: config?.protocols})});
const closedPort = async () => {
  const probe = net.createServer();
  await new Promise(resolve => probe.listen(0, '127.0.0.1', resolve));
  const {port} = probe.address();
  await new Promise(resolve => probe.close(resolve));
  return port;
};
const connectFailure = async client => {
  let failure;
  try { await client.connect(); } catch (error) { failure = error; } finally { await client.close().catch(() => {}); }
  assert.ok(failure, 'the connect did not fail');
  return failure;
};

test('a connect failure is classed from the shape the real SDK gives, a missing credential apart from a daemon that is down', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-connect-'));
  const old = process.env.PASEO_HOME;
  process.env.PASEO_HOME = home;
  const servers = [];
  const serve = async handler => {
    const server = net.createServer(handler);
    servers.push(server);
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    return server.address().port;
  };
  const input = {operation: 'create'};
  try {
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: `127.0.0.1:${await closedPort()}`}}));
    // the bridge's own client with no local credential file: the daemon may be up, this is not "unreachable"
    const credential = {};
    const unread = await connectFailure(await createClient(credential));
    assert.equal(hostFailure(unread, false, input, credential).condition, 'credential_unreadable');
    // the credential read, the port closed: the daemon is down
    fs.writeFileSync(path.join(home, 'local-credential'), 'x');
    const read = {};
    const refused = await connectFailure(await createClient(read));
    assert.equal(hostFailure(refused, false, input, read).condition, 'refused');
    assert.equal(JSON.stringify(hostFailure(refused, false, input, read)).includes('127.0.0.1'), false);
    // a server that never answers
    const silent = await connectFailure(sdkClient(`ws://127.0.0.1:${await serve(() => {})}/ws`, {connectTimeoutMs: 300}));
    assert.equal(hostFailure(silent, false, input, {}).condition, 'timeout');
    // a server that drops the socket: reachable, but not answering
    const dropped = await connectFailure(sdkClient(`ws://127.0.0.1:${await serve(socket => socket.destroy())}/ws`, {connectTimeoutMs: 2000}));
    assert.equal(hostFailure(dropped, false, input, {}).condition, 'unreachable');
    assert.equal(hostFailure(new sdkModule.DaemonAuthenticationError('password_required'), false, input, {}).condition, 'authentication');
    // a daemon that accepts the connection and closes the handshake with a reason (Paseo does: version, replaced
    // connection, output limit): reached, so not "unreachable", and its words are not in the answer
    const reachedServer = new SdkWebSocketServer({host: '127.0.0.1', port: 0});
    servers.push({close: () => reachedServer.close()});
    await new Promise(resolve => reachedServer.once('listening', resolve));
    reachedServer.on('connection', socket => socket.close(1008, 'Unsupported client version secret-daemon-words'));
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: `127.0.0.1:${reachedServer.address().port}`}}));
    const reached = {};
    const closedByDaemon = await connectFailure(await createClient(reached));
    assert.equal(reached.opened, true);
    assert.deepEqual(hostFailure(closedByDaemon, false, input, reached),
      {ok: false, sent: false, error: 'host_connection_failed', condition: 'rejected'});
    // the same refusal without the daemon having answered stays what it was
    assert.equal(hostFailure(closedByDaemon, false, input, {}).condition, 'unreachable');
  } finally {
    for (const server of servers) server.close();
    if (old === undefined) delete process.env.PASEO_HOME; else process.env.PASEO_HOME = old;
    fs.rmSync(home, {recursive: true, force: true});
  }
});

test('a request failure is classed from what the real SDK raises; the daemon\'s own text never decides the class', async () => {
  const canary = 'secret-host-text-canary C:/secret/path';
  const idle = sdkClient('ws://127.0.0.1:1/ws', {webSocketFactory: () => { throw new Error('no socket'); }});
  const raised = async call => { try { await call(); } catch (error) { return error; } assert.fail('nothing was raised'); };
  const classOf = error => hostFailure(error, true, {operation: 'resume'}, {}).condition;
  try {
    // what the SDK raises on its own: a request it refuses to send, a client that is not connected
    const invalid = await raised(() => idle.sendMessage('w', undefined, {messageId: 'd'}));
    assert.equal(invalid.name, 'ZodError');
    assert.equal(classOf(invalid), 'bridge_error');
    const labels = await raised(() => idle.updateAgent('w', {name: 't', labels: {a: 1}}));
    assert.equal(labels.name, 'ZodError');
    assert.equal(classOf(labels), 'bridge_error');
    const notConnected = await raised(() => idle.sendMessage('w', 'p', {messageId: 'd'}));
    assert.match(notConnected.message, /^Transport not connected/);
    assert.equal(classOf(notConnected), 'connection_lost');
    assert.equal(classOf(new Error('Daemon client closed')), 'connection_lost');
    // the WebSocket transport's own text, raised when the socket is closing while the client still reads connected
    for (const state of [0, 2, 3]) assert.equal(classOf(new Error(`WebSocket not open (readyState=${state})`)), 'connection_lost');
    assert.equal(classOf(new Error('The provider said WebSocket not open (readyState=2)')), 'daemon_error');
    assert.equal(classOf(new sdkModule.DaemonConnectionError('Connection lost')), 'connection_lost');
    assert.equal(classOf(new sdkModule.DaemonConnectionError('Timed out waiting', 'DAEMON_REQUEST_TIMEOUT')), 'timeout');
    // the daemon's answer reaches the bridge as `new Error(payload.error)`: whatever it says, the connection is up
    for (const text of ['codex session is closed', 'claude process is closed', 'Codex app-server request timed out for turn/start',
      'ACP initialize timed out after 30000ms', 'Transport not connected to the provider', 'Daemon client closed by the provider', canary])
      assert.equal(classOf(new Error(text)), 'daemon_error', text);
    // the SDK's own typed errors, in the shape each has
    assert.equal(classOf(Object.assign(new Error('x'), {name: 'DaemonRpcError', code: 'whatever'})), 'daemon_error');
    assert.equal(classOf(Object.assign(new Error('x'), {name: 'DaemonProtocolError', code: 'invalid_response'})), 'invalid_response');
    assert.equal(classOf(new sdkModule.DaemonAuthenticationError('incorrect_password')), 'authentication');
    // the bridge's own code threw
    assert.equal(classOf(new TypeError(canary)), 'bridge_error');
    // the bridge's own thrown errors, as its code really throws them (marked by type, not read from words)
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-own-'));
    const oldState = process.env.ROUTER_STATE_DIR;
    process.env.ROUTER_STATE_DIR = root;
    try {
      const own = [
        await raised(() => execute({}, {operation: 'no-such-operation'})),
        await raised(() => notificationFile('not a valid id!')),
        await raised(() => { const f = notificationFile('mismatch'); fs.mkdirSync(path.dirname(f), {recursive: true});
          fs.writeFileSync(f, JSON.stringify({dispatch_id: 'mismatch', parent_id: 'someone-else', status: 'watching'}));
          return ensureNotification({dispatch_id: 'mismatch', parent_id: 'parent'}); }),
        await raised(() => { const f = notificationFile('isdir'); fs.mkdirSync(f, {recursive: true}); return notificationReceipt(f); }),
      ];
      for (const error of own) assert.equal(classOf(error), 'bridge_error', error.message);
      assert.equal(own[3].cause.code, 'EISDIR');
    } finally {
      if (oldState === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = oldState;
      fs.rmSync(root, {recursive: true, force: true});
    }
    for (const error of [invalid, notConnected, new Error(canary), new TypeError(canary)])
      assert.equal(JSON.stringify(hostFailure(error, true, {operation: 'create'}, {})).includes('canary'), false);
    assert.equal(hostFailure(invalid, true, {operation: 'create'}, {}).sent, true);
    assert.equal(hostFailure(invalid, true, {operation: 'observe'}, {}).sent, false);
  } finally { await idle.close().catch(() => {}); }
});

// The notice, split at the continuation verdict into the header the parent parses and the body this change says.
const noticeParts = async (client, record, event) => {
  const text = await composeNotice(client, record, event);
  const verdict = await continuationVerdict(record.agent_id ?? record.dispatch_id);
  const at = text.indexOf(verdict);
  assert.ok(at > 0, 'the notice has no continuation verdict');
  return {header: text.slice(0, at), body: text.slice(at + verdict.length + 1)};
};
const noticeBase = {dispatch_id: 'd1', parent_id: 'p1', agent_id: 'a1', created_at: Date.now() - 1000, creation_deadline: Date.now() + 1e6};
const timeline = entries => ({fetchAgentTimeline: async () => ({entries: entries.map(([type, text, ids]) => ({item: {type, text, ...(ids ?? {})}}))})});
const SUPERSEDED_TEXT = 'superseded by a later dispatch';
const NOT_LANDED_STATE = 'ended; no later turn of this parent landed on this worker';
const NOT_LANDED = "A later dispatch took this worker's labels, but AgentCompass recorded no turn of it from this " +
  "parent that landed on this worker, so this is this dispatch's own end.\n";

test('each ending of a worker has its own sentence in the body, under the unchanged State header', async () => {
  const none = timeline([]);
  const expected = [
    ['worker unavailable', {}, 'Paseo no longer lists this worker (it was removed or archived); it left no final reply.\n'],
    ['closed', {}, 'Paseo closed this worker; it left no final reply.\n'],
    ['finished', {}, 'The worker finished its turn without a final reply.\n'],
    ['error', {terminal: {reason: 'error', status: 'error', attentionReason: null}},
      "The worker's turn ended in an error and the provider gave no message; it left no final reply.\n"],
    ['error', {terminal: {reason: 'error', status: 'idle', attentionReason: 'error'}},
      "The worker's turn ended in an error and the provider gave no message; it left no final reply.\n"],
    ['error', {terminal: {reason: 'error', provider_unavailable: true}},
      "The worker's provider became unavailable; the worker left no final reply.\n"],
    ['notification watch expired; check worker status', {},
      'The notification watch expired before this worker was seen to end; check it with get_agent_status. It left no final reply that was read.\n'],
    ['unknown', {}, 'This dispatch ended, but the notification watch did not see how: whether it finished, failed or was canceled is not known here. ' +
      'Check the worker with get_agent_status (agentId: a1).\n'],
  ];
  for (const [reason, extra, sentence] of expected) {
    const {header, body} = await noticeParts(none, {...noticeBase, ...extra}, {key: 'terminal', reason});
    assert.ok(header.includes(`State: ${reason}\n`), reason);
    assert.equal(body, sentence, `${reason} ${JSON.stringify(extra)}`);
  }
  // an error with the provider's message and no reply: the message is printed, so it is not said to be missing
  const message = {terminal: {reason: 'error', failure_code: TURN_FAILED_CODE, provider_message: 'model gpt-x is not available on this plan',
    status: 'error', attentionReason: null}};
  const {body} = await noticeParts(none, {...noticeBase, ...message}, {key: 'terminal', reason: 'error'});
  assert.match(body, /^The worker's turn ended with this error: model gpt-x is not available on this plan\n/);
  assert.ok(body.endsWith('holds nothing.\nThe worker left no final reply.\n'), body);
  assert.doesNotMatch(body, /gave no message/);
  // a worker that ended with a reply still carries it, whatever ended it
  const reply = timeline([['assistant_message', 'the report']]);
  assert.equal((await noticeParts(reply, noticeBase, {key: 'terminal', reason: 'closed'})).body, 'Final reply:\nthe report\n');
});

test("a superseded notice, sent once the registry found no landed later turn, is this dispatch's own end in its header too", async () => {
  // The watcher only claims a superseded record; only the catch-up composes it, once the registry found no landed turn.
  for (const [entries, body] of [
    [[{item: {type: 'user_message', text: 'brief'}}, {item: {type: 'assistant_message', text: 'this dispatch reply'}}],
      `${NOT_LANDED}Final reply:\nthis dispatch reply\n`],
    [[{item: {type: 'user_message', text: 'brief'}}], `${NOT_LANDED}This dispatch's turn left no final reply.\n`]]) {
    await withNoticeState(async () => {
      writeRecord('child', {dispatch_id: 'child', parent_id: 'parent', status: 'continued', continued_by: 'later-dispatch',
        delivered: [], seen: true, pending: null, terminal: {reason: SUPERSEDED_TEXT}});
      const sends = [];
      const client = {fetchAgent: async () => ({agent: {status: 'idle'}}), fetchAgentTimeline: async () => ({entries}),
        sendMessage: async (...args) => sends.push(args)};
      assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true);
      const text = sends[0][1];
      assert.ok(text.includes(`State: ${NOT_LANDED_STATE}\n`), text);
      assert.ok(!text.includes(`State: ${SUPERSEDED_TEXT}`), text);
      assert.ok(text.endsWith(body), text);
    });
  }
});

test('a catch-up for a receipt with no terminal invents no finish', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const old = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    const file = notificationFile('child');
    fs.mkdirSync(path.dirname(file), {recursive: true});
    const sent = [];
    const client = {
      fetchAgent: async id => ({agent: {id, status: 'error'}}),
      fetchAgentTimeline: async () => ({entries: []}),
      sendMessage: async (...args) => sent.push(args),
    };
    fs.writeFileSync(file, JSON.stringify({dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [], pending: null}));
    assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true);
    assert.equal(sent.length, 1);
    assert.match(sent[0][1], /\nState: unknown\n/);
    assert.doesNotMatch(sent[0][1], /State: finished|finished its turn/);
    assert.match(sent[0][1], /whether it finished, failed or was canceled is not known here/);
    // a receipt that has a terminal says what it carries
    fs.writeFileSync(file, JSON.stringify({dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [], pending: null,
      terminal: {reason: 'closed'}}));
    assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true);
    assert.match(sent[1][1], /\nState: closed\n/);
    // no terminal, and the registry says what it ended the dispatch as: the notice says that, as the registry's record
    const bare = JSON.stringify({dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [], pending: null});
    for (const state of RECORDED_ENDS) {
      fs.writeFileSync(file, bare);
      assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent', ended_as: state})).sent, true);
      const text = sent.at(-1)[1];
      assert.ok(text.includes(`\nState: recorded as ${state}; the notification watch did not see the end\n`), text);
      assert.ok(text.includes(`The dispatch registry recorded this dispatch as ${state}, but the notification watch did not see the end`), text);
      assert.doesNotMatch(text, /State: unknown|State: finished|finished its turn/);
    }
    // a value that is no state of the registry is not printed: the notice stays `unknown`
    for (const other of ['finished', 'launched', 'completed\nState: finished', 7, null]) {
      fs.writeFileSync(file, bare);
      assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent', ended_as: other})).sent, true);
      assert.match(sent.at(-1)[1], /\nState: unknown\n/);
      assert.equal(sent.at(-1)[1].split('\nState: ').length, 2);
    }
  } finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('the watcher records that a provider became unavailable, and a released watcher\'s terminal reads the same', async () => {
  const f = watchFixture();
  f.setAgent({status: 'running', providerUnavailable: true});
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.record.terminal.provider_unavailable, true);
  assert.match(f.calls[0][1], /provider became unavailable/);
  // a terminal written before the flag existed: an `error` end of a worker that was neither in status error nor in
  // attention error can only have come from providerUnavailable (notificationEvents)
  const provider = /provider became unavailable/, plain = /the provider gave no message/;
  for (const [terminal, expect] of [
    [{reason: 'error', status: 'running', attentionReason: null}, provider],
    [{reason: 'error', status: 'idle', attentionReason: null}, provider],
    [{reason: 'error', status: 'error', attentionReason: null}, plain],
    [{reason: 'error', status: 'running', attentionReason: 'error'}, plain],
    [{reason: 'error', status: null, attentionReason: null}, plain],
  ]) {
    const {body} = await noticeParts(timeline([]), {...noticeBase, terminal}, {key: 'terminal', reason: 'error'});
    assert.match(body, expect, JSON.stringify(terminal));
  }
});

test('a poll\'s late save over the stop of a refused resume does not keep the create from retiring the old watcher', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const oldEnv = {...process.env};
  const pids = new Set();
  const running = pid => {try {process.kill(pid, 0); return true;} catch {return false;}};
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('notifier lifecycle deadline exceeded');
  };
  const file = path.join(root, 'paseo-notifications', 'raced.json');
  const record = () => JSON.parse(fs.readFileSync(file, 'utf8'));
  try {
    process.env.ROUTER_PASEO_SDK_ROOT = fakeNotifierSdk(root);
    process.env.ROUTER_STATE_DIR = root;
    process.env.PASEO_HOME = root;
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'idle', labels: {'router.dispatch_id': 'before'}}));
    const request = {provider: 'claude/m', title: 't', initialPrompt: 'p', labels: {'router.dispatch_id': 'raced'}};
    const old = {id: 'old-worker', provider: 'claude', model: 'm', status: 'idle', labels: {'router.parent_id': 'parent'}};
    const refused = await execute({
      fetchAgent: async id => ({agent: id === 'parent' ? {cwd: '/fixture'} : old}),
      updateAgent: async () => {},
      sendMessage: async () => {throw new Error('fixture refusal');},
    }, {operation: 'resume', dispatch_id: 'raced', parent_id: 'parent', agent_id: 'old-worker', request});
    assert.equal(refused.error, 'host_resume_failed');
    const firstPid = record().pid;
    pids.add(firstPid);
    // The old watcher stops at its next poll. Its last save was made before it saw the stop marker, so it can land
    // after the stop's own save: the interleaving, made on purpose. The marker stays; the record says `watching`.
    await until(() => !running(firstPid));
    assert.equal(fs.existsSync(`${file}.creation-failed`), true);
    fs.writeFileSync(file, JSON.stringify({...record(), status: 'watching'}));
    assert.equal(record().status, 'watching');

    const created = await execute({
      fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
      createAgent: async options => ({id: options.agentId, provider: 'claude', model: 'm', status: 'running', labels: options.labels}),
    }, {operation: 'create', dispatch_id: 'raced', parent_id: 'parent', request,
      create_deadline: new Date(Date.now() + 60000).toISOString()});
    assert.equal(created.ok, true);
    pids.add(created.completion_notification.pid);
    assert.equal(created.completion_notification.status, 'watching');
    assert.notEqual(created.completion_notification.pid, firstPid);
    assert.equal(record().agent_id, undefined);
    assert.equal(fs.existsSync(`${file}.creation-failed`), false);
  } finally {
    if (fs.existsSync(file)) pids.add(record().pid);
    for (const pid of pids) if (running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('a finished record that has a stop marker is returned to a create, not retired', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-notify-'));
  const oldEnv = {...process.env};
  try {
    process.env.ROUTER_PASEO_SDK_ROOT = fakeNotifierSdk(root);
    process.env.ROUTER_STATE_DIR = root;
    process.env.PASEO_HOME = root;
    for (const status of ['delivered', 'continued']) {
      const id = `ended-${status}`;
      const file = path.join(root, 'paseo-notifications', `${id}.json`);
      fs.mkdirSync(path.dirname(file), {recursive: true});
      const ended = {dispatch_id: id, parent_id: 'parent', agent_id: 'old-worker', status, delivered: ['terminal'], pid: 2147483647};
      fs.writeFileSync(file, JSON.stringify(ended));
      fs.writeFileSync(`${file}.creation-failed`, 'host_resume_failed');
      const request = {provider: 'claude/m', title: 't', initialPrompt: 'p', labels: {'router.dispatch_id': id}};
      const created = await execute({
        fetchAgent: async () => ({agent: {cwd: '/fixture'}}),
        createAgent: async options => ({id: options.agentId, provider: 'claude', model: 'm', status: 'running', labels: options.labels}),
      }, {operation: 'create', dispatch_id: id, parent_id: 'parent', request, create_deadline: new Date(Date.now() + 60000).toISOString()});
      assert.equal(created.completion_notification.status, status);
      assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), ended);
      assert.equal(fs.existsSync(`${file}.creation-failed`), true);
    }
  } finally {
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('a host failure\'s condition is a token of its code\'s vocabulary, and the vocabulary lists no token that is never produced', () => {
  const named = (name, message = 'x', extra = {}) => Object.assign(new Error(message), {name}, extra);
  const errors = [named('DaemonAuthenticationError'), new BridgeError('refused input'),
    named('DaemonConnectionError', 'x', {code: 'DAEMON_REQUEST_TIMEOUT'}), named('DaemonConnectionError'),
    named('DaemonProtocolError'), Object.assign(new Error('x'), {code: 'invalid_response'}), named('DaemonRpcError'),
    named('ZodError'), new TypeError('x'), new Error('Connection timed out'), new Error('connect ECONNREFUSED 127.0.0.1:1'),
    new Error('Daemon client closed'), new Error('session is closed'), new Error(''), null];
  const produced = {host_connection_failed: new Set(), host_request_failed: new Set()};
  for (const error of errors) for (const connected of [false, true])
    for (const credential of [{}, {unreadable: true}, {opened: true}, {ownerIpc: true}]) {
      const answer = hostFailure(error, connected, {operation: 'create'}, credential);
      assert.equal(answer.error, connected ? 'host_request_failed' : 'host_connection_failed');
      assert.equal(answer.condition, hostFailureClass(error, connected, credential));
      assert.ok(CONDITIONS[answer.error].includes(answer.condition), `${answer.error}: ${answer.condition}`);
      produced[answer.error].add(answer.condition);
    }
  for (const code of Object.keys(produced)) assert.deepEqual([...produced[code]].sort(), [...CONDITIONS[code]].sort());
  assert.deepEqual(CONDITIONS.host_resume_failed, CONDITIONS.host_request_failed);
});

// --- A send whose outcome Paseo does not know, a later dispatch on the worker, a late close after the reply ---

const UNKNOWN = 'agent_request_outcome_unknown';
const idOf = (dispatchId, attempt = 0) => createHash('sha256')
  .update(`router-finish:${dispatchId}:terminal${attempt ? `:after-unknown:${attempt}` : ''}`).digest('hex');
// A parent timeline row as Paseo writes it: an accepted prompt carries the entry's turnId, a rejected one none.
const accepted = (clientMessageId, extra = {}) => ({item: {type: 'user_message', text: 'THE NOTICE', clientMessageId, messageId: clientMessageId},
  turnId: 'turn-1', ...extra});
const rejected = clientMessageId => ({item: {type: 'user_message', text: 'THE NOTICE', clientMessageId, messageId: clientMessageId}});
// The row Paseo writes right after a prompt whose turn failed to start (agent-manager.ts appendSystemErrorTimelineMessage).
const systemError = () => ({item: {type: 'assistant_message', text: '[System Error] Failed to start turn'}});
// A row replayed from provider history after a daemon restart: no turnId, and no error rows anywhere.
const replayed = clientMessageId => ({item: {type: 'user_message', text: 'THE NOTICE', clientMessageId}, timestamp: '2026-11-21T08:00:01.000Z'});

// A timeline read back in pages of two from the newest, as the daemon's `before` cursor does.
function pagedTimeline(entries, reads = []) {
  return async (agentId, options) => {
    reads.push({agentId, direction: options.direction, cursor: options.cursor ?? null});
    const end = options.cursor ? Number(options.cursor) : entries.length;
    const start = Math.max(0, end - 2);
    return {entries: entries.slice(start, end).map(entry => (entry.item ? entry : {item: entry})), hasOlder: start > 0,
      startCursor: start > 0 ? String(start) : null};
  };
}

async function withNoticeState(run) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-unknown-'));
  const old = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try { return await run(); }
  finally {
    if (old === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = old;
    fs.rmSync(root, {recursive: true, force: true});
  }
}

function writeRecord(dispatchId, record) {
  const file = notificationFile(dispatchId);
  fs.mkdirSync(path.dirname(file), {recursive: true});
  fs.writeFileSync(file, JSON.stringify(record));
  return file;
}

// A live process of this test's own, killed and awaited before the run returns. Its command line names it as a watcher
// of `dispatch` (WATCHER_ARGS), as the bridge starts one (`--watch <id>`), or as nothing of the bridge's (SLEEPER_ARGS).
const WATCHER_ARGS = dispatch => ['-e', 'setInterval(() => {}, 60000)', '--', 'paseo_dispatch_bridge.mjs', '--watch', dispatch];
const SLEEPER_ARGS = ['-e', 'setInterval(() => {}, 60000)'];
async function withChild(args, run) {
  const child = spawn(process.execPath, args, {stdio: 'ignore', windowsHide: true});
  const exited = new Promise(resolve => child.once('exit', resolve));
  try {
    await new Promise((resolve, reject) => { child.once('spawn', resolve); child.once('error', reject); });
    return await run(child);
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
    await exited;
  }
}

const SAVED_AT = '2026-11-21T08:00:00.000Z';
const pendingRecord = (extra = {}) => ({dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [],
  seen: true, pending: {key: 'terminal', messageId: idOf('child'), text: 'THE NOTICE', saved_at: SAVED_AT, sent_at: SAVED_AT},
  terminal: {reason: 'finished'}, ...extra});
// Past the first resend interval since the record's first send (RESEND_AFTER_MS): a next id is due.
const LATER = Date.parse(SAVED_AT) + 16 * MINUTE;
const unknownClient = (timelineEntries, sends, reads = []) => ({
  fetchAgent: async id => ({agent: {id, status: 'running'}}),
  fetchAgentTimeline: pagedTimeline(timelineEntries, reads),
  sendMessage: async (...args) => {sends.push(args); throw new Error(UNKNOWN);},
});

test('an unknown send outcome whose notice Paseo accepted in the parent timeline is delivered and is not sent again', async () => {
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const sends = [], reads = [];
    const client = unknownClient([accepted(idOf('child')), {type: 'assistant_message', text: 'y'},
      accepted('other'), {type: 'assistant_message', text: 'w'}, {type: 'tool_call', callId: 'c'}], sends, reads);
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'});
    assert.deepEqual(answer, {ok: true, sent: false, already: true, evidence: 'delivered', outcome: 'found', message_id: idOf('child')});
    assert.equal(sends.length, 1);
    assert.equal(sends[0][2].messageId, idOf('child'));
    // the parent's timeline is the one read, back to the page that holds the notice
    assert.ok(reads.length >= 3 && reads.every(read => read.agentId === 'parent'));
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'delivered');
    assert.equal(saved.delivery_owner, 'catchup');
    assert.equal(saved.delivery_outcome, 'found');
    assert.equal(saved.delivery_message_id, idOf('child'));
    assert.equal(saved.pending, null);
    assert.equal(JSON.stringify(saved).includes('THE NOTICE'), false);
    // a later catch-up reads how the receipt ended, preserves catch-up ownership, and sends nothing
    assert.deepEqual(await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}),
      {ok: true, sent: false, already: true, evidence: 'delivered', delivery_owner: 'catchup',
        delivery_outcome: 'found', message_id: idOf('child')});
    assert.equal(sends.length, 1);
  });
});

test('a notice Paseo rejected (its turn failed to start) is not a delivery: it is sent once under the next id', async () => {
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord());
    const sends = [];
    const client = unknownClient([rejected(idOf('child')), systemError()], sends);
    client.sendMessage = async (...args) => {sends.push(args); if (args[2].messageId === idOf('child')) throw new Error(UNKNOWN);};
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    assert.deepEqual(answer, {ok: true, sent: true, message_id: idOf('child', 1), outcome: 'resent'});
    assert.deepEqual(sends.map(call => call[2].messageId), [idOf('child'), idOf('child', 1)]);
  });
});

test('an unknown send outcome whose notice is not in the parent timeline is sent once under the next derived id', async () => {
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const sends = [];
    // another dispatch's notice and this dispatch's own resume prompt are not this notice
    const parentTimeline = [accepted(idOf('other-dispatch')), accepted('child'),
      {type: 'assistant_message', text: 'z', messageId: idOf('child')}];
    let savedBeforeResend = null;
    const client = unknownClient(parentTimeline, sends);
    client.sendMessage = async (...args) => {
      sends.push(args);
      if (args[2].messageId === idOf('child')) throw new Error(UNKNOWN);
      savedBeforeResend = JSON.parse(fs.readFileSync(file, 'utf8'));
    };
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    assert.deepEqual(answer, {ok: true, sent: true, message_id: idOf('child', 1), outcome: 'resent'});
    assert.deepEqual(sends.map(call => call[2].messageId), [idOf('child'), idOf('child', 1)]);
    assert.deepEqual(sends.map(call => call[1]), ['THE NOTICE', 'THE NOTICE']);
    assert.equal(savedBeforeResend.pending.attempt, 1);
    assert.equal(savedBeforeResend.pending.messageId, idOf('child', 1));
    assert.equal(savedBeforeResend.pending.saved_at, SAVED_AT, 'the first save time stays');
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'delivered');
    assert.equal(saved.delivery_outcome, 'resent');
    assert.equal(saved.delivery_message_id, idOf('child', 1));
  });
});

test('two observers of one unknown outcome send under one derived id, and a resend whose outcome is unknown looks for every earlier id', async () => {
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord());
    const resent = [];
    const client = unknownClient([], []);
    client.sendMessage = async (to, text, options) => {
      if (options.messageId === idOf('child')) throw new Error(UNKNOWN);
      resent.push(options.messageId);
    };
    await Promise.all([notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER),
      notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER)]);
    assert.deepEqual(resent, [idOf('child', 1)]);
  });
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord({pending: {key: 'terminal', text: 'THE NOTICE', attempt: 1, saved_at: SAVED_AT}}));
    const sends = [];
    // the first send landed after all: its accepted row carries the attempt-0 id
    const answer = await notifyEnd(unknownClient([accepted(idOf('child'))], sends), {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(answer.outcome, 'found');
    assert.equal(answer.message_id, idOf('child'));
    assert.deepEqual(sends.map(call => call[2].messageId), [idOf('child', 1)]);
    assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).status, 'delivered');
  });
});

test('a next id waits its interval after the previous send, and the notice is undelivered only after the third', async () => {
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord({pending: {key: 'terminal', text: 'THE NOTICE', saved_at: SAVED_AT}}));
    const sends = [], reads = [];
    // Every send fails in the daemon after its receipt was written (a parent whose turns are rejected for a while): the
    // first call of an id throws a restart, a later call of the same id answers unknown, and no row is ever written.
    const tried = new Set();
    const client = unknownClient([], sends, reads);
    client.sendMessage = async (...args) => {
      sends.push(args[2].messageId);
      if (tried.has(args[2].messageId)) throw new Error(UNKNOWN);
      tried.add(args[2].messageId);
      throw new Error('daemon restarted');
    };
    const t0 = Date.parse(SAVED_AT);
    const read = async minutes => {
      try { return await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, t0 + minutes * MINUTE); }
      catch (error) { return error.message; }
    };
    const wait = id => ({ok: false, error: 'notice_resend_wait', message_id: id});
    assert.equal(await read(0), 'daemon restarted');
    assert.deepEqual(await read(1), wait(idOf('child')), 'not in the timeline, but the next id is not due');
    const quiet = [sends.length, reads.length];
    assert.deepEqual(await read(14), wait(idOf('child')));
    assert.deepEqual([sends.length, reads.length], quiet, 'nothing is sent or read before it is due');
    assert.equal(await read(15), 'daemon restarted', 'the second id at 15 minutes');
    assert.deepEqual(await read(16), wait(idOf('child', 1)));
    assert.deepEqual(await read(74), wait(idOf('child', 1)));
    assert.equal(await read(75), 'daemon restarted', 'the third id 60 minutes after the second');
    const undelivered = {ok: true, sent: false, error: 'notice_undelivered', message_id: idOf('child', 2)};
    assert.deepEqual(await read(76), {...undelivered, outcome: 'undelivered'});
    const before = sends.length;
    assert.deepEqual(await read(500), {...undelivered, delivery_owner: 'catchup'}, 'nothing more is sent');
    assert.equal(sends.length, before);
    assert.deepEqual([...new Set(sends)], [idOf('child'), idOf('child', 1), idOf('child', 2)]);
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'undelivered');
    assert.equal(saved.delivery_owner, 'catchup');
    assert.equal(saved.pending, null);
  });
  // The watcher's step keeps polling while it waits, and its pending notice stays.
  await withNoticeState(async () => {
    const record = pendingRecord({pending: {key: 'terminal', text: 'THE NOTICE', saved_at: SAVED_AT, sent_at: SAVED_AT,
      messageId: idOf('child')}});
    const client = unknownClient([], []);
    client.fetchAgent = async id => ({agent: id === 'parent' ? {status: 'running'} : {status: 'idle', attentionReason: 'finished'}});
    assert.equal(await notificationStep(client, record, () => {}, Date.parse(SAVED_AT) + MINUTE, null), false);
    assert.equal(record.pending.unknown, true);
    assert.equal(record.status, 'watching');
  });
});

test('a notice row counts unless Paseo rejected it: accepted live, rejected live, and replayed from history', async () => {
  for (const [name, entries, outcome] of [
    ['accepted live', [accepted(idOf('child')), {type: 'assistant_message', text: 'ok'}], 'found'],
    ['rejected live', [rejected(idOf('child')), systemError()], 'resent'],
    // the error row on the newer page: the rejected row ends the older one
    ['rejected live across pages', [{type: 'assistant_message', text: 'a'}, rejected(idOf('child')), systemError(),
      {type: 'assistant_message', text: 'b'}], 'resent'],
    ['replayed from history', [replayed(idOf('child')), {item: {type: 'assistant_message', text: 'reply'}}], 'found'],
    ['replayed, the newest row', [{item: {type: 'assistant_message', text: 'a'}}, replayed(idOf('child'))], 'found']]) {
    await withNoticeState(async () => {
      writeRecord('child', pendingRecord());
      const sends = [];
      const client = unknownClient(entries, sends);
      client.sendMessage = async (...args) => {sends.push(args); if (args[2].messageId === idOf('child')) throw new Error(UNKNOWN);};
      const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
      assert.equal(answer.outcome, outcome, name);
      assert.equal(sends.length, outcome === 'found' ? 1 : 2, name);
    });
  }
});

test('a pending notice a v0.7.4 install wrote searches back to its own terminal sighting', async () => {
  await withNoticeState(async () => {
    const terminalAt = '2026-11-21T06:00:00.000Z';
    const at = minutes => new Date(Date.parse(terminalAt) + minutes * MINUTE).toISOString();
    // v0.7.4's receipt: no saved_at, no sent_at, the terminal sighting dated
    writeRecord('child', {dispatch_id: 'child', parent_id: 'parent', agent_id: 'worker', status: 'watching', delivered: [],
      seen: true, created_at: Date.parse(terminalAt) - 30 * MINUTE, deadline: Date.parse(terminalAt) + 7 * 24 * 60 * MINUTE,
      creation_deadline: Date.parse(terminalAt) - 28 * MINUTE,
      pending: {key: 'terminal', reason: 'finished', messageId: idOf('child'), text: 'THE NOTICE'},
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: terminalAt}});
    // the notice lands a minute after the sighting; the parent then works on, many pages
    const rows = [accepted(idOf('child'), {timestamp: at(1)})];
    for (let n = 2; n < 14; n++) rows.push({item: {type: 'assistant_message', text: `work ${n}`}, timestamp: at(n)});
    const sends = [], reads = [];
    const answer = await notifyEnd(unknownClient(rows, sends, reads), {dispatch_id: 'child', parent_id: 'parent'},
      Date.parse(terminalAt) + 300 * MINUTE);
    assert.equal(answer.outcome, 'found');
    assert.equal(sends.length, 1, 'the one send of its own id, answered unknown; nothing new is sent');
    assert.ok(reads.length >= 7, String(reads.length));
  });
});

test("a catch-up does not write over a receipt whose watcher is still running the attempt's fallback", async () => {
  await withChild(WATCHER_ARGS('child'), async watcher => { for (const status of ['running', 'scheduled', 'waiting']) {
    await withNoticeState(async () => {
      const record = {dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [], seen: true,
        pending: null, pid: watcher.pid, terminal: {reason: 'error', status: 'error', at: SAVED_AT},
        fallback: {status, at: SAVED_AT}};
      const file = writeRecord('child', record);
      fs.writeFileSync(`${file}.lock`, String(watcher.pid));
      const before = fs.readFileSync(file, 'utf8');
      const sends = [];
      const client = {fetchAgent: async () => ({agent: {status: 'idle'}}), fetchAgentTimeline: async () => ({entries: []}),
        sendMessage: async (...args) => sends.push(args)};
      assert.deepEqual(await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}), {ok: false, error: 'fallback_pending'});
      assert.equal(sends.length, 0, status);
      assert.equal(fs.readFileSync(file, 'utf8'), before, status);
      // a watcher that died with its fallback open holds nothing: the registry asked, so the notice goes
      writeRecord('child', {...record, pid: 2 ** 30});
      assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true, status);
    });
  } });
});

test("a live process that is not this receipt's watcher, its lock named or not, holds back no catch-up", async () => {
  const cases = [['an unrelated process, no lock', SLEEPER_ARGS, false],
    ['an unrelated process named in a stale lock', SLEEPER_ARGS, true],
    ['the watcher of another dispatch named in the lock', WATCHER_ARGS('other'), true]];
  for (const [name, args, locked] of cases) {
    await withChild(args, async child => {
      for (const fallback of [null, {status: 'running', at: SAVED_AT}]) {
        await withNoticeState(async () => {
          const record = fallback
            ? {dispatch_id: 'child', parent_id: 'parent', status: 'watching', delivered: [], seen: true, pending: null,
              pid: child.pid, terminal: {reason: 'error', status: 'error', at: SAVED_AT}, fallback}
            : pendingRecord({pid: child.pid});
          const file = writeRecord('child', record);
          if (locked) fs.writeFileSync(`${file}.lock`, String(child.pid));
          const sends = [];
          const client = {fetchAgent: async id => ({agent: {id, status: 'idle'}}),
            fetchAgentTimeline: async () => ({entries: []}), sendMessage: async (...a) => { sends.push(a); }};
          const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'});
          assert.equal(answer.sent, true, `${name}: ${JSON.stringify(answer)}`);
          assert.equal(sends.length, 1, name);
        });
      }
    });
  }
});

test('the search for a notice stops at rows older than its first save, and a pending with no time of its own reads one page', async () => {
  const at = offset => new Date(Date.parse(SAVED_AT) + offset * 1000).toISOString();
  // newest first in reading order: two pages after the save, then a page that reaches before it, then older ones
  const rows = [accepted(idOf('child'), {timestamp: at(-300)}), {item: {type: 'assistant_message', text: 'a'}, timestamp: at(-200)},
    {item: {type: 'assistant_message', text: 'b'}, timestamp: at(-100)}, {item: {type: 'assistant_message', text: 'c'}, timestamp: at(-10)},
    {item: {type: 'assistant_message', text: 'd'}, timestamp: at(10)}, {item: {type: 'assistant_message', text: 'e'}, timestamp: at(20)},
    {item: {type: 'assistant_message', text: 'f'}, timestamp: at(30)}, {item: {type: 'assistant_message', text: 'g'}, timestamp: at(40)}];
  for (const [pending, pages] of [[{saved_at: SAVED_AT}, 3], [{}, 1]]) {
    await withNoticeState(async () => {
      writeRecord('child', pendingRecord({pending: {key: 'terminal', text: 'THE NOTICE', sent_at: SAVED_AT, ...pending}}));
      const sends = [], reads = [];
      const client = unknownClient(rows, sends, reads);
      client.sendMessage = async (...args) => {sends.push(args); if (args[2].messageId === idOf('child')) throw new Error(UNKNOWN);};
      const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
      assert.equal(answer.outcome, 'resent', JSON.stringify(pending));
      assert.equal(reads.length, pages, JSON.stringify(pending));
    });
  }
});

test('an unknown outcome with a parent timeline that cannot be read decides nothing and keeps the notice pending', async () => {
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const sends = [];
    const client = unknownClient([], sends);
    client.fetchAgentTimeline = async () => { throw new Error('daemon busy'); };
    await assert.rejects(notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}));
    assert.equal(sends.length, 1);
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'watching');
    assert.equal(saved.pending.text, 'THE NOTICE');
    assert.equal(saved.pending.attempt ?? 0, 0);
  });
});

test("the watcher's send follows the same rule: an unknown outcome found accepted in the parent timeline is delivered", async () => {
  const f = watchFixture();
  f.client.fetchAgentTimeline = async id => id === 'parent'
    ? {entries: [accepted(idOf('child'), {item: {type: 'user_message', clientMessageId: idOf('child'), text: f.calls[0][1]}})], hasOlder: false}
    : {entries: [{item: {type: 'assistant_message', text: 'the report'}}]};
  f.client.sendMessage = async (...args) => {f.calls.push(args); throw new Error(UNKNOWN);};
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.calls.length, 1);
  assert.equal(f.record.status, 'delivered');
  assert.equal(f.record.delivery_outcome, 'found');
  assert.equal(f.record.delivery_message_id, idOf('child'));
  assert.equal(typeof f.saved.find(saved => saved.pending)?.pending.saved_at, 'string');
  assert.deepEqual(f.record.delivered, ['terminal']);
});

test('the watcher that sees a later dispatch on its worker sends nothing and leaves the pending notice as a claim', async () => {
  const resume = resumeFixture();
  resume.record.seen = true;
  resume.record.pending = {key: 'terminal', messageId: idOf('new-dispatch'), text: 'THE NOTICE', saved_at: SAVED_AT};
  resume.target = async () => ({agent: {status: 'idle', labels: {'router.dispatch_id': 'later-dispatch', 'router.parent_id': 'parent'}}});
  assert.equal(await notificationStep(resume.client, resume.record, resume.persist, 300000), true);
  assert.equal(resume.calls.length, 0);
  assert.equal(resume.record.status, 'continued');
  assert.equal(resume.record.continued_by, 'later-dispatch');
  assert.equal(resume.record.pending.text, 'THE NOTICE', 'kept for a catch-up if the later turn never lands');
  // a resume never seen bound: its other label is the previous dispatch's, and claims nothing
  const unbound = resumeFixture();
  unbound.target = async () => ({agent: {status: 'idle', attentionReason: 'finished', labels: {'router.dispatch_id': 'previous'}}});
  assert.equal(await notificationStep(unbound.client, unbound.record, unbound.persist, 300000), false);
  assert.notEqual(unbound.record.status, 'continued');
});

test('a catch-up the registry asks for sends a claimed notice with its own reply, and later labels decide nothing there', async () => {
  const later = {status: 'idle', lastUserMessageAt: '2026-11-21T08:34:05.000Z',
    labels: {'router.dispatch_id': 'later-dispatch', 'router.parent_id': 'parent'}};
  // the watcher claimed the later dispatch with a notice pending
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord({status: 'continued', continued_by: 'later-dispatch', continued: true}));
    const sends = [];
    const client = {fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : later}),
      sendMessage: async (...args) => sends.push(args)};
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'});
    assert.deepEqual(answer, {ok: true, sent: true, message_id: idOf('child')});
    assert.deepEqual(sends.map(call => call[1]), ['THE NOTICE']);
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'delivered');
    assert.equal(saved.continued_by, undefined);
  });
  // the watcher claimed it before composing (superseded, nothing pending): the notice is composed with its own reply
  await withNoticeState(async () => {
    writeRecord('child', {dispatch_id: 'child', parent_id: 'parent', status: 'continued', continued_by: 'later-dispatch',
      delivered: [], seen: true, pending: null, terminal: {reason: SUPERSEDED_TEXT}});
    const sends = [];
    const client = {fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : later}),
      fetchAgentTimeline: async () => ({entries: [{item: {type: 'user_message', text: 'brief'}}, {item: {type: 'assistant_message', text: 'report of child'}}]}),
      sendMessage: async (...args) => sends.push(args)};
    assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true);
    assert.ok(sends[0][1].includes(`${NOT_LANDED}Final reply:\nreport of child\n`), sends[0][1]);
  });
  // a pending notice with no claim and a late observer: the labels are not read at the catch-up
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({created_at: 0}));
    const sends = [];
    const client = {fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : later}),
      sendMessage: async (...args) => sends.push(args)};
    assert.equal((await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'})).sent, true);
    assert.equal(sends.length, 1);
  });
});

test('a catch-up for a worker Paseo no longer lists says it is unavailable and ends sent', async () => {
  await withNoticeState(async () => {
    // the watcher died before it saw anything: no terminal, nothing pending
    const file = writeRecord('child', {dispatch_id: 'child', parent_id: 'parent', agent_id: 'worker', status: 'watching',
      delivered: [], pending: null, seen: true});
    const sends = [];
    const client = {fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : null}),
      fetchAgentTimeline: async () => ({entries: []}), sendMessage: async (...args) => sends.push(args)};
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent', ended_as: 'canceled'});
    assert.equal(answer.sent, true);
    assert.match(sends[0][1], /State: worker unavailable\n/);
    assert.match(sends[0][1], /Paseo no longer lists this worker \(it was removed or archived\); it left no final reply\./);
    assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).status, 'delivered');
  });
  await withNoticeState(async () => {
    writeRecord('child', {dispatch_id: 'child', parent_id: 'parent', agent_id: 'worker', status: 'watching', delivered: [], pending: null});
    const sends = [];
    const client = {fetchAgent: async id => { if (id === 'parent') return {agent: {status: 'running'}}; throw new Error('timeout'); },
      fetchAgentTimeline: async () => ({entries: []}), sendMessage: async (...args) => sends.push(args)};
    await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent', ended_as: 'canceled'});
    assert.match(sends[0][1], /State: recorded as canceled; the notification watch did not see the end\n/, 'an unread worker says nothing');
  });
});

test('a reply followed only by the late close of a call the turn started before it is a reply', () => {
  const user = {item: {type: 'user_message', text: 'brief'}};
  const reply = {item: {type: 'assistant_message', text: 'report'}};
  const call = (id, status) => ({item: {type: 'tool_call', callId: id, status}});
  assert.equal(endedOnReply([user, call('bg', 'running'), reply, call('bg', 'canceled')]), true);
  assert.equal(endedOnReply([user, reply, call('new', 'canceled')]), false, 'a call started after the reply');
  assert.equal(endedOnReply([user, call('bg', 'running'), reply, call('bg', 'canceled'), call('new', 'running')]), false);
  assert.equal(endedOnReply([user, call('bg', 'running'), {item: {type: 'error', message: 'x'}}, reply, call('bg', 'canceled')]), false);
  assert.equal(endedOnReply([call('bg', 'running'), user, reply, call('bg', 'canceled')]), false, 'started in an earlier turn');
});

test("a worker observed late whose turn ended on its reply records replied, reading back to the closed call's start", async () => {
  const f = watchFixture();
  const turn = [
    {type: 'user_message', text: 'brief'}, {type: 'tool_call', callId: 'bg', status: 'running'},
    {type: 'reasoning', text: 'r'}, {type: 'tool_call', callId: 'other', status: 'completed'},
    {type: 'assistant_message', text: 'the report'}, {type: 'tool_call', callId: 'bg', status: 'canceled'},
  ];
  f.client.fetchAgentTimeline = pagedTimeline(turn);
  assert.equal(await notificationStep(f.client, f.record, f.persist, 10), true);
  assert.equal(f.record.terminal.reason, 'finished');
  assert.equal(f.record.terminal.replied, true);
  assert.match(f.calls[0][1], /Final reply:\nthe report/);
});

test('a terminal DONE transition whose persist throws is persisted on the next notificationStep before exiting', async () => {
  // 1. `relaunched`: first persist saves `fallback: running`, second (`status: relaunched`) throws (e.g. Windows EPERM).
  {
    const f = watchFixture();
    f.setAgent({status: 'error'});
    let onDisk = structuredClone(f.record);
    let saves = 0, fallbackCalls = 0;
    const persist = () => {
      saves++;
      if (saves === 2) throw new BridgeError('record_unwritable');
      onDisk = structuredClone(f.record);
    };
    const fb = async () => {
      fallbackCalls++;
      return {action: 'relaunched', dispatch_id: 'child-2', root_dispatch_id: 'child', lines: ['attempt 1: a', 'attempt 2: b']};
    };
    await assert.rejects(notificationStep(f.client, f.record, persist, 10, fb), /record_unwritable/);
    assert.equal(onDisk.status, 'watching');
    assert.equal(await notificationStep(f.client, f.record, persist, 20, fb), true);
    assert.equal(fallbackCalls, 1);
    assert.equal(onDisk.status, 'relaunched');
    assert.equal(onDisk.fallback?.action, 'relaunched');
  }
  // 2. `delivered`: persist throws right after `deliverNotice` sent the single message; next poll persists `delivered` without resending.
  {
    const f = watchFixture();
    let onDisk = structuredClone(f.record);
    let saves = 0;
    const persist = () => {
      saves++;
      // Saves 1 and 2 persist `pending` and `sent_at` before send; save 3 persists `settleTerminal` (`delivered`).
      if (saves === 3) throw new BridgeError('record_unwritable');
      onDisk = structuredClone(f.record);
    };
    await assert.rejects(notificationStep(f.client, f.record, persist, 10), /record_unwritable/);
    assert.equal(f.calls.length, 1);
    assert.equal(onDisk.status, 'watching');
    assert.notEqual(onDisk.pending, null);
    assert.equal(await notificationStep(f.client, f.record, persist, 20), true);
    assert.equal(f.calls.length, 1);
    assert.equal(onDisk.status, 'delivered');
    assert.equal(onDisk.pending, null);
  }
});

test('concurrent ensureNotification recovery waits for the winning watcher instead of failing notification_start_failed', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-concurrent-recovery-'));
  const oldEnv = {ROUTER_STATE_DIR: process.env.ROUTER_STATE_DIR,
    ROUTER_PASEO_SDK_ROOT: process.env.ROUTER_PASEO_SDK_ROOT, PASEO_HOME: process.env.PASEO_HOME};
  const pids = new Set();
  const running = pid => { try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; } };
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('concurrent recovery deadline exceeded');
  };
  try {
    process.env.ROUTER_STATE_DIR = root;
    process.env.ROUTER_PASEO_SDK_ROOT = fakeNotifierSdk(root);
    process.env.PASEO_HOME = root;
    const dir = path.join(root, 'paseo-notifications');
    fs.mkdirSync(dir, {recursive: true});

    // 1. Deterministic `.lock.recovery` contention: winner holds `.lock.recovery` while reclaiming a dead watcher's lock.
    const {spawn: spawnNode} = await import('node:child_process');
    const afterChildRan = () => new Promise(resolve =>
      spawnNode(process.execPath, ['-e', 'setTimeout(() => {}, 50)'], {stdio: 'ignore'}).once('close', resolve));
    const recFile = path.join(dir, 'rec-race.json');
    const deadPid = 99999991;
    fs.writeFileSync(recFile, JSON.stringify({dispatch_id: 'rec-race', parent_id: 'parent', pid: deadPid,
      status: 'watching', delivered: [], pending: null, created_at: Date.now(), deadline: Date.now() + 60_000,
      creation_deadline: Date.now() + 60_000}));
    fs.writeFileSync(recFile + '.lock', String(deadPid));
    fs.mkdirSync(recFile + '.lock.recovery');
    const waiter1 = ensureNotification({dispatch_id: 'rec-race', parent_id: 'parent'});
    waiter1.catch(() => {});
    await afterChildRan();
    fs.writeFileSync(recFile + '.lock', String(process.pid));
    fs.writeFileSync(recFile, JSON.stringify({dispatch_id: 'rec-race', parent_id: 'parent', pid: process.pid,
      status: 'watching', delivered: [], pending: null, created_at: Date.now(), deadline: Date.now() + 60_000,
      creation_deadline: Date.now() + 60_000}));
    fs.rmdirSync(recFile + '.lock.recovery');
    const receipt1 = await waiter1;
    assert.equal(receipt1.status, 'watching');
    assert.equal(receipt1.pid, process.pid);

    // 2. Deterministic 0-byte `.lock` window (opened with `wx` before `writeFileSync(lockFd, pid)` runs).
    const emptyFile = path.join(dir, 'empty-lock.json');
    fs.writeFileSync(emptyFile + '.lock', '');
    const waiter2 = ensureNotification({dispatch_id: 'empty-lock', parent_id: 'parent'});
    waiter2.catch(() => {});
    await afterChildRan();
    fs.writeFileSync(emptyFile + '.lock', String(process.pid));
    fs.writeFileSync(emptyFile, JSON.stringify({dispatch_id: 'empty-lock', parent_id: 'parent', pid: process.pid,
      status: 'watching', delivered: [], pending: null, created_at: Date.now(), deadline: Date.now() + 60_000,
      creation_deadline: Date.now() + 60_000}));
    const receipt2 = await waiter2;
    assert.equal(receipt2.status, 'watching');
    assert.equal(receipt2.pid, process.pid);

    // 3. Four concurrent `ensureNotification` calls recovering the same killed watcher process all converge on one live PID.
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'running'}));
    const input = {dispatch_id: 'rec-four', parent_id: 'parent'};
    const first = await ensureNotification(input);
    pids.add(first.pid);
    process.kill(first.pid);
    await until(() => !running(first.pid));
    const recovered = await Promise.all([
      ensureNotification(input), ensureNotification(input), ensureNotification(input), ensureNotification(input),
    ]);
    for (const r of recovered) pids.add(r.pid);
    assert.notEqual(recovered[0].pid, first.pid);
    assert(recovered.every(r => r.status === 'watching' && r.pid === recovered[0].pid));
  } finally {
    const recFour = path.join(root, 'paseo-notifications', 'rec-four.json');
    if (fs.existsSync(recFour)) {
      try { pids.add(JSON.parse(fs.readFileSync(recFour, 'utf8')).pid); } catch {}
    }
    for (const pid of pids) if (running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});
test('stale .lock.recovery directory is reclaimed by one watcher while a fresh one is respected', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-stale-recovery-'));
  const oldEnv = {ROUTER_STATE_DIR: process.env.ROUTER_STATE_DIR,
    ROUTER_PASEO_SDK_ROOT: process.env.ROUTER_PASEO_SDK_ROOT, PASEO_HOME: process.env.PASEO_HOME};
  const pids = new Set();
  const running = pid => { try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; } };
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('stale recovery test deadline exceeded');
  };
  try {
    process.env.ROUTER_STATE_DIR = root;
    const sdk = fakeNotifierSdk(root);
    fs.writeFileSync(path.join(sdk, '@getpaseo/client/client.cjs'), `
      const fs = require('node:fs');
      const path = require('node:path');
      const root = process.env.ROUTER_STATE_DIR;
      exports.DaemonClient = class {
        isConnected = false;
        constructor() {
          fs.appendFileSync(path.join(root, 'watchers.jsonl'),
            JSON.stringify({pid: process.pid, argv: process.argv}) + '\\n');
        }
        async connect() { this.isConnected = true; }
        async close() { this.isConnected = false; }
        async fetchAgent(id) {
          return {agent: id === 'parent' ? {status: 'running'} :
            JSON.parse(fs.readFileSync(path.join(root, 'agent.json'), 'utf8'))};
        }
        async sendMessage(agent, text, options) {
          fs.appendFileSync(path.join(root, 'messages.jsonl'), JSON.stringify({agent, text, options}) + '\\n');
        }
      };
    `);
    process.env.ROUTER_PASEO_SDK_ROOT = sdk;
    process.env.PASEO_HOME = root;
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'running'}));
    const dir = path.join(root, 'paseo-notifications');
    fs.mkdirSync(dir, {recursive: true});
    const deadPid = 99999991;
    const seedDead = file => {
      const id = path.basename(file, '.json');
      fs.writeFileSync(file, JSON.stringify({dispatch_id: id, parent_id: 'parent', pid: deadPid,
        status: 'watching', delivered: [], pending: null, created_at: Date.now(), deadline: Date.now() + 60_000,
        creation_deadline: Date.now() + 60_000}));
      fs.writeFileSync(`${file}.lock`, String(deadPid));
      fs.mkdirSync(`${file}.lock.recovery`);
    };

    // 1. A fresh `.recovery` directory (< LOCK_STEP_LIMIT_MS) is respected: contender defers without removing it.
    const {spawn: spawnNode} = await import('node:child_process');
    const afterChildRan = () => new Promise(resolve =>
      spawnNode(process.execPath, ['-e', 'setTimeout(() => {}, 50)'], {stdio: 'ignore'}).once('close', resolve));
    const freshFile = path.join(dir, 'fresh-rec.json');
    seedDead(freshFile);
    const freshWaiter = ensureNotification({dispatch_id: 'fresh-rec', parent_id: 'parent'});
    freshWaiter.catch(() => {});
    await afterChildRan();
    assert.equal(fs.existsSync(`${freshFile}.lock.recovery`), true);
    assert.equal(fs.readFileSync(`${freshFile}.lock`, 'utf8').trim(), String(deadPid));
    fs.writeFileSync(`${freshFile}.lock`, String(process.pid));
    fs.writeFileSync(freshFile, JSON.stringify({dispatch_id: 'fresh-rec', parent_id: 'parent', pid: process.pid,
      status: 'watching', delivered: [], pending: null, created_at: Date.now(), deadline: Date.now() + 60_000,
      creation_deadline: Date.now() + 60_000}));
    fs.rmdirSync(`${freshFile}.lock.recovery`);
    const freshReceipt = await freshWaiter;
    assert.equal(freshReceipt.status, 'watching');
    assert.equal(freshReceipt.pid, process.pid);

    // 2. A stale `.recovery` directory (>= LOCK_STEP_LIMIT_MS) beside a dead watcher's lock is reclaimed and removed.
    const staleSec = (Date.now() - 3000) / 1000;
    const staleFile = path.join(dir, 'stale-rec.json');
    seedDead(staleFile);
    fs.utimesSync(`${staleFile}.lock.recovery`, staleSec, staleSec);
    const single = await ensureNotification({dispatch_id: 'stale-rec', parent_id: 'parent'});
    pids.add(single.pid);
    assert.equal(single.status, 'watching');
    assert.notEqual(single.pid, deadPid);
    assert.equal(running(single.pid), true);
    assert.equal(fs.existsSync(`${staleFile}.lock.recovery`), false);
    assert.equal(Number(fs.readFileSync(`${staleFile}.lock`, 'utf8').trim()), single.pid);

    // 3. Two contenders seeing the same stale `.recovery` directory at once end with exactly one watcher.
    const twoFile = path.join(dir, 'stale-two.json');
    seedDead(twoFile);
    fs.utimesSync(`${twoFile}.lock.recovery`, staleSec, staleSec);
    const [twoA, twoB] = await Promise.all([
      ensureNotification({dispatch_id: 'stale-two', parent_id: 'parent'}),
      ensureNotification({dispatch_id: 'stale-two', parent_id: 'parent'}),
    ]);
    pids.add(twoA.pid);
    pids.add(twoB.pid);
    assert.equal(twoA.status, 'watching');
    assert.equal(twoB.status, 'watching');
    assert.equal(twoA.pid, twoB.pid);
    assert.notEqual(twoA.pid, deadPid);
    assert.equal(running(twoA.pid), true);
    // The contender that lost answers before its own `finally` leaves the recovery slot: the slot is gone soon after.
    for (let waited = 0; fs.existsSync(`${twoFile}.lock.recovery`) && waited < 5000; waited += 50) {
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    assert.equal(fs.existsSync(`${twoFile}.lock.recovery`), false);
    const twoWatchers = fs.readFileSync(path.join(root, 'watchers.jsonl'), 'utf8').trim().split('\n')
      .filter(Boolean).map(line => JSON.parse(line)).filter(e => e.argv.includes('stale-two'));
    assert.deepEqual(twoWatchers.map(e => e.pid), [twoA.pid]);
  } finally {
    const watchersLog = path.join(root, 'watchers.jsonl');
    if (fs.existsSync(watchersLog)) {
      for (const line of fs.readFileSync(watchersLog, 'utf8').trim().split('\n').filter(Boolean)) {
        try { pids.add(JSON.parse(line).pid); } catch {}
      }
    }
    for (const name of ['stale-rec.json', 'stale-two.json']) {
      const p = path.join(root, 'paseo-notifications', name);
      if (fs.existsSync(p)) {
        try { pids.add(JSON.parse(fs.readFileSync(p, 'utf8')).pid); } catch {}
      }
    }
    for (const pid of pids) if (pid !== process.pid && running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].filter(pid => pid !== process.pid).every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('leaveRecovery leaves a newly claimed .recovery directory to the late contender, which steps back and removes it', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-leave-recovery-'));
  const oldEnv = {ROUTER_STATE_DIR: process.env.ROUTER_STATE_DIR,
    ROUTER_PASEO_SDK_ROOT: process.env.ROUTER_PASEO_SDK_ROOT, PASEO_HOME: process.env.PASEO_HOME};
  const pids = new Set();
  const running = pid => { try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; } };
  const until = async predicate => {
    for (let i = 0; i < 200; i++) {
      if (predicate()) return;
      await pause(50);
    }
    assert.fail('leaveRecovery test deadline exceeded');
  };
  try {
    process.env.ROUTER_STATE_DIR = root;
    const sdk = fakeNotifierSdk(root);
    fs.writeFileSync(path.join(sdk, '@getpaseo/client/client.cjs'), `
      const fs = require('node:fs');
      const path = require('node:path');
      const root = process.env.ROUTER_STATE_DIR;
      exports.DaemonClient = class {
        isConnected = false;
        constructor() {
          fs.appendFileSync(path.join(root, 'watchers.jsonl'),
            JSON.stringify({pid: process.pid, argv: process.argv}) + '\\n');
        }
        async connect() { this.isConnected = true; }
        async close() { this.isConnected = false; }
        async fetchAgent(id) {
          return {agent: id === 'parent' ? {status: 'running'} :
            JSON.parse(fs.readFileSync(path.join(root, 'agent.json'), 'utf8'))};
        }
        async sendMessage(agent, text, options) {
          fs.appendFileSync(path.join(root, 'messages.jsonl'), JSON.stringify({agent, text, options}) + '\\n');
        }
      };
    `);
    process.env.ROUTER_PASEO_SDK_ROOT = sdk;
    process.env.PASEO_HOME = root;
    fs.writeFileSync(path.join(root, 'agent.json'), JSON.stringify({status: 'running'}));
    const dir = path.join(root, 'paseo-notifications');
    fs.mkdirSync(dir, {recursive: true});
    const staleSec = (Date.now() - 3000) / 1000;

    // 1. Winner A unlinks `claim-1` in `leaveRecovery`; contender B opens `claim-1` (`wx`) before A calls `rmdirSync`.
    //    A ignores `ENOTEMPTY` and preserves B's live claim; B then leaves and removes `.recovery`.
    const raceDir = path.join(dir, 'interleave.json.lock.recovery');
    fs.mkdirSync(raceDir);
    fs.utimesSync(raceDir, staleSec, staleSec);
    const claimA = enterRecovery(raceDir);
    assert.equal(claimA, path.join(raceDir, 'claim-1'));
    const origUnlink = fs.unlinkSync;
    let claimB = '';
    fs.unlinkSync = target => {
      const out = origUnlink(target);
      if (target === claimA) {
        fs.unlinkSync = origUnlink;
        const fd = fs.openSync(claimA, 'wx');
        try { fs.writeFileSync(fd, String(process.pid)); }
        finally { fs.closeSync(fd); }
        claimB = claimA;
      }
      return out;
    };
    try {
      leaveRecovery(raceDir, claimA);
    } finally {
      fs.unlinkSync = origUnlink;
    }
    assert.equal(fs.existsSync(raceDir), true);
    assert.equal(fs.existsSync(claimB), true);
    leaveRecovery(raceDir, claimB);
    assert.equal(fs.existsSync(raceDir), false);

    // 2. If an earlier creator (`claim === ''`) leaves after a late contender wrote a live `claim-1`, the live claim
    //    is not unlinked and `ENOTEMPTY` is ignored until that contender leaves.
    const overlapDir = path.join(dir, 'overlap.json.lock.recovery');
    const createdClaim = enterRecovery(overlapDir);
    assert.equal(createdClaim, '');
    fs.utimesSync(overlapDir, staleSec, staleSec);
    const overlapB = enterRecovery(overlapDir);
    assert.equal(overlapB, path.join(overlapDir, 'claim-1'));
    leaveRecovery(overlapDir, createdClaim);
    assert.equal(fs.existsSync(overlapB), true);
    leaveRecovery(overlapDir, overlapB);
    assert.equal(fs.existsSync(overlapDir), false);

    // 3. Other direction with live watcher processes: watcher A holds `.lock` and stays alive while already-spawned
    //    contender B claims a stale `.recovery` directory, reads A's live PID in `.lock`, steps back, and removes `.recovery`.
    const {spawn: spawnNode} = await import('node:child_process');
    const bridgeScript = fileURLToPath(new URL('./paseo_dispatch_bridge.mjs', import.meta.url));
    const liveA = await ensureNotification({dispatch_id: 'late-contender', parent_id: 'parent'});
    pids.add(liveA.pid);
    const lateRecovery = path.join(dir, 'late-contender.json.lock.recovery');
    fs.mkdirSync(lateRecovery);
    fs.utimesSync(lateRecovery, staleSec, staleSec);
    const contenderResult = await new Promise((resolve, reject) => {
      const child = spawnNode(process.execPath, [bridgeScript, '--watch', 'late-contender', 'parent', '', ''],
        {stdio: ['ignore', 'ignore', 'ignore', 'ipc'], env: process.env});
      let msg = null;
      child.on('message', value => { msg = value; if (child.connected) child.disconnect(); });
      child.once('error', reject);
      child.once('exit', code => resolve({code, msg}));
    });
    assert.deepEqual(contenderResult, {code: 0, msg: {ready: true}});
    assert.equal(running(liveA.pid), true);
    assert.equal(fs.existsSync(lateRecovery), false);
    const started = fs.readFileSync(path.join(root, 'watchers.jsonl'), 'utf8').trim().split('\n')
      .filter(Boolean).map(line => JSON.parse(line)).filter(e => e.argv.includes('late-contender'));
    assert.deepEqual(started.map(e => e.pid), [liveA.pid]);
  } finally {
    const watchersLog = path.join(root, 'watchers.jsonl');
    if (fs.existsSync(watchersLog)) {
      for (const line of fs.readFileSync(watchersLog, 'utf8').trim().split('\n').filter(Boolean)) {
        try { pids.add(JSON.parse(line).pid); } catch {}
      }
    }
    const p = path.join(root, 'paseo-notifications', 'late-contender.json');
    if (fs.existsSync(p)) {
      try { pids.add(JSON.parse(fs.readFileSync(p, 'utf8')).pid); } catch {}
    }
    for (const pid of pids) if (pid !== process.pid && running(pid)) process.kill(pid);
    for (const name of ['ROUTER_STATE_DIR', 'ROUTER_PASEO_SDK_ROOT', 'PASEO_HOME']) {
      if (oldEnv[name] === undefined) delete process.env[name]; else process.env[name] = oldEnv[name];
    }
    await until(() => [...pids].filter(pid => pid !== process.pid).every(pid => !running(pid)));
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('notificationStep finds an unconfirmed created worker by label, saves bound_agent, and keeps structured create failure codes', async () => {
  const sent = [];
  const labelAgent = {
    id: 'worker-under-other-id',
    status: 'idle',
    attentionReason: 'finished',
    labels: {'router.dispatch_id': 'd-by-label', 'router.parent_id': 'parent-1'},
  };
  const client = {
    async fetchAgent(id) {
      if (id === 'parent-1') return {agent: {id: 'parent-1', status: 'idle'}};
      if (id === 'worker-under-other-id') return {agent: labelAgent};
      return null;
    },
    async fetchAgents(opts) {
      assert.deepEqual(opts?.filter?.labels, {'router.dispatch_id': 'd-by-label'});
      return {entries: [{id: 'worker-under-other-id'}]};
    },
    async fetchAgentTimeline(id) {
      if (id === 'worker-under-other-id')
        return {entries: [{timestamp: '2026-11-25T00:00:02Z', item: {type: 'assistant_message', text: 'label worker done'}}]};
      return {entries: []};
    },
    async sendMessage(to, text, opts) { sent.push({to, text, opts}); },
  };
  const record = {
    dispatch_id: 'd-by-label', parent_id: 'parent-1',
    created_at: Date.parse('2026-11-25T00:00:00Z'),
    creation_deadline: Date.parse('2026-11-25T00:04:00Z'),
    deadline: Date.parse('2026-11-26T00:00:00Z'),
    status: 'watching', delivered: [], pending: null,
  };
  const done = await notificationStep(client, record, () => {}, Date.parse('2026-11-25T00:00:05Z'), null);
  assert.equal(done, true);
  assert.equal(record.agent_id, 'worker-under-other-id');
  assert.equal(record.bound_agent?.id, 'worker-under-other-id');
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /label worker done/);

  // Structured creation failure keeps failure_class and failure_code on record.terminal.
  const failClient = {
    async fetchAgent(id) { return id === 'parent-1' ? {agent: {id: 'parent-1', status: 'idle'}} : null; },
    async fetchAgents() { return {entries: []}; },
    async sendCorrelatedSessionRequest() {
      return {snapshot: {phase: 'failed', outcomeUnknown: false, errorCode: 'INVALID_MODEL', error: 'unknown model'}};
    },
    async sendMessage() {},
  };
  const failRecord = {
    dispatch_id: 'd-fail-code', parent_id: 'parent-1',
    created_at: Date.parse('2026-11-25T00:00:00Z'),
    creation_deadline: Date.parse('2026-11-25T00:04:00Z'),
    deadline: Date.parse('2026-11-26T00:00:00Z'),
    status: 'watching', delivered: [], pending: null,
  };
  await notificationStep(failClient, failRecord, () => {}, Date.parse('2026-11-25T00:00:05Z'), async () => ({action: 'declined'}));
  assert.equal(failRecord.terminal?.reason, 'creation failed');
  assert.equal(failRecord.terminal?.failure_class, 'model_unavailable');
  assert.equal(failRecord.terminal?.failure_code, 'INVALID_MODEL');
});

test('an unconfirmed resume refuses late send_by and settles at resume_deadline when its relabel never landed', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-resume-deadline-'));
  const prevState = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    let updated = false, sentTurn = false;
    const existing = {
      id: 'w-1', status: 'idle', provider: 'claude', model: 'claude-sonnet-5-5',
      labels: {'router.parent_id': 'parent-1', 'router.dispatch_id': 'd-old'},
    };
    const client = {
      async fetchAgent(id) {
        if (id === 'parent-1') return {agent: {id: 'parent-1', status: 'idle'}};
        if (id === 'w-1') return {agent: existing};
        return null;
      },
      async updateAgent() { updated = true; },
      async sendMessage() { sentTurn = true; },
    };
    const late = await execute(client, {
      operation: 'resume', dispatch_id: 'd-res-late', parent_id: 'parent-1', agent_id: 'w-1',
      send_by: new Date(Date.now() - 5000).toISOString(),
      request: {provider: 'claude/claude-sonnet-5-5', title: 'follow up', initialPrompt: 'go', labels: {'router.dispatch_id': 'd-res-late'}},
    }, async () => ({status: 'watching', pid: 999999, state_file: path.join(root, 'paseo-notifications', 'd-res-late.json')}));
    assert.equal(late.ok, false);
    assert.equal(late.sent, false);
    assert.equal(late.error, 'create_send_window_elapsed');
    assert.equal(updated, false);
    assert.equal(sentTurn, false);

    const record = {dispatch_id: 'd-res-2', parent_id: 'parent-1', agent_id: 'w-1', created_at: 100_000, resume_deadline: 240_000};
    assert.deepEqual(notificationEvents(existing, record, 239_999), []);
    assert.deepEqual(notificationEvents(existing, record, 240_000), [{key: 'terminal', reason: 'creation failed'}]);
    const text = await composeNotice(client, record, {key: 'terminal', reason: 'creation failed'});
    assert.match(text, /never bound this resumed turn/);

    // Rule 4b & rollback: if sendMessage delivered the turn before throwing, execute(resume) keeps the bound turn
    // instead of rolling back; and an unlabeled worker running a turn started >= created_at binds instead of failing.
    let workerAfterSend = {...existing};
    let rollbackCalls = 0;
    const timeoutClient = {
      async fetchAgent(id) {
        if (id === 'parent-1') return {agent: {id: 'parent-1', status: 'idle'}};
        if (id === 'w-1') return {agent: workerAfterSend};
        return null;
      },
      async updateAgent(_id, patch) {
        if (patch.labels?.['router.dispatch_id'] === 'd-old') rollbackCalls++;
        workerAfterSend = {...workerAfterSend, labels: patch.labels};
      },
      async sendMessage() {
        workerAfterSend = {...workerAfterSend, status: 'running', lastUserMessageAt: new Date(Date.now() + 10).toISOString()};
        const err = new Error('Request timed out');
        err.name = 'DaemonConnectionError';
        err.code = 'DAEMON_REQUEST_TIMEOUT';
        throw err;
      },
    };
    const deliveredRes = await execute(timeoutClient, {
      operation: 'resume', dispatch_id: 'd-res-delivered', parent_id: 'parent-1', agent_id: 'w-1',
      request: {provider: 'claude/claude-sonnet-5-5', title: 'follow up', initialPrompt: 'go',
        labels: {'router.dispatch_id': 'd-res-delivered'}},
    }, async () => ({status: 'watching', pid: 999999, state_file: path.join(root, 'paseo-notifications', 'd-res-delivered.json')}));
    assert.equal(deliveredRes.ok, true);
    assert.equal(deliveredRes.sent, true);
    assert.equal(rollbackCalls, 0);
    assert.equal(deliveredRes.agent?.labels?.['router.dispatch_id'], 'd-res-delivered');

    const unlabeledRec = {dispatch_id: 'd-res-unlabeled', parent_id: 'parent-1', agent_id: 'w-1',
      created_at: Date.parse('2026-11-25T00:00:00Z'), resume_deadline: Date.parse('2026-11-25T00:04:00Z')};
    const runningUnlabeled = {...existing, status: 'running', lastUserMessageAt: '2026-11-25T00:00:02Z'};
    assert.deepEqual(notificationEvents(runningUnlabeled, unlabeledRec, Date.parse('2026-11-25T00:04:01Z')), []);
    assert.equal(unlabeledRec.started, true);
    assert.equal(unlabeledRec.bound_agent?.id, 'w-1');
    // Subsequent poll while still carrying d-old must not emit SUPERSEDED, and finishes normally once idle.
    assert.deepEqual(notificationEvents(runningUnlabeled, unlabeledRec, Date.parse('2026-11-25T00:04:06Z')), []);
    const finishedUnlabeled = {...runningUnlabeled, status: 'idle', attentionReason: 'finished'};
    assert.deepEqual(notificationEvents(finishedUnlabeled, unlabeledRec, Date.parse('2026-11-25T00:04:10Z')),
      [{key: 'terminal', reason: 'finished'}]);
    // A turn that started at or past resume_deadline is not this resume's send: the worker's later turn is not bound,
    // and the resume ends as never bound.
    const lateRec = {dispatch_id: 'd-res-late', parent_id: 'parent-1', agent_id: 'w-1',
      created_at: Date.parse('2026-11-25T00:00:00Z'), resume_deadline: Date.parse('2026-11-25T00:04:00Z')};
    const laterTurn = {...existing, status: 'running', lastUserMessageAt: '2026-11-25T00:04:25Z'};
    assert.deepEqual(notificationEvents(laterTurn, lateRec, Date.parse('2026-11-25T00:04:30Z')),
      [{key: 'terminal', reason: 'creation failed'}]);
    assert.equal(lateRec.seen, undefined);
  } finally {
    if (prevState === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = prevState;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('--ensure-watch CLI and main() sent-failure fallback both start a real bounded watcher process', async () => {
  const {spawnSync} = await import('node:child_process');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-ensure-watch-cli-'));
  const fakeSdk = path.join(root, 'fake_sdk', 'node_modules');
  fs.mkdirSync(path.join(fakeSdk, '@getpaseo', 'client'), {recursive: true});
  fs.mkdirSync(path.join(fakeSdk, 'ws'), {recursive: true});
  fs.writeFileSync(path.join(fakeSdk, '@getpaseo', 'client', 'package.json'),
    JSON.stringify({name: '@getpaseo/client', exports: {'./internal/daemon-client': './client.cjs'}}));
  fs.writeFileSync(path.join(fakeSdk, '@getpaseo', 'client', 'client.cjs'), `
    exports.DaemonClient = class {
      isConnected = false;
      async connect() { this.isConnected = true; }
      async close() { this.isConnected = false; }
      async fetchAgent(id) {
        if (process.env.THROW_ON_FETCH === '1' && !process.argv.includes('--watch')) {
          const err = new Error('Request timed out');
          err.name = 'DaemonConnectionError';
          err.code = 'DAEMON_REQUEST_TIMEOUT';
          throw err;
        }
        if (id === 'parent-1') return {agent: {id: 'parent-1', status: 'running'}};
        return {agent: {id, status: 'running', labels: {'router.dispatch_id': id, 'router.parent_id': 'parent-1'}}};
      }
      async fetchAgents() { return {entries: []}; }
      async sendCorrelatedSessionRequest() { return {snapshot: null}; }
    };
  `);
  fs.writeFileSync(path.join(fakeSdk, 'ws', 'index.js'), 'exports.WebSocket = class {};\n');
  const bridgePath = fileURLToPath(new URL('./paseo_dispatch_bridge.mjs', import.meta.url));
  const env = {...process.env, ROUTER_STATE_DIR: root, ROUTER_PASEO_SDK_ROOT: fakeSdk, PASEO_HOME: path.join(root, '.paseo')};
  const pids = [];
  try {
    const retryAt = new Date(Date.now() + 60_000).toISOString();
    const ensured = spawnSync(process.execPath,
      [bridgePath, '--ensure-watch', 'd-cli-watch', 'parent-1', '', '2026-11-25T01:00:00Z', 'retrying', retryAt],
      {env, encoding: 'utf8', timeout: 15_000});
    assert.equal(ensured.status, 0, ensured.stderr);
    const receipt1 = JSON.parse(ensured.stdout);
    assert.equal(receipt1.status, 'watching');
    assert.ok(Number.isInteger(receipt1.pid) && receipt1.pid > 0);
    pids.push({id: 'd-cli-watch', pid: receipt1.pid});

    const failedMain = spawnSync(process.execPath, [bridgePath], {
      env: {...env, THROW_ON_FETCH: '1'},
      input: JSON.stringify({
        operation: 'create', dispatch_id: 'd-main-sent', parent_id: 'parent-1',
        request: {provider: 'codex/gpt-6.1-sol', title: 't', initialPrompt: 'p', labels: {'router.dispatch_id': 'd-main-sent'}},
      }),
      encoding: 'utf8',
      timeout: 15_000,
    });
    assert.equal(failedMain.status, 0, failedMain.stderr);
    const outMain = JSON.parse(failedMain.stdout);
    assert.equal(outMain.sent, true);
    assert.equal(outMain.error, 'host_request_failed');
    assert.equal(outMain.completion_notification?.status, 'watching');
    pids.push({id: 'd-main-sent', pid: outMain.completion_notification.pid});
  } finally {
    for (const {id, pid} of pids) {
      const f = path.join(root, 'paseo-notifications', `${id}.json.creation-failed`);
      try { fs.writeFileSync(f, 'test_cleanup'); } catch {}
      try { process.kill(pid); } catch {}
    }
    for (let i = 0; i < 30; i++) {
      if (pids.every(({pid}) => { try { process.kill(pid, 0); return false; } catch { return true; } })) break;
      await pause(100);
    }
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('observe with ensure_watch starts a missing watcher and reviveRetryWatch clears creation_failed for a scheduled retry', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'router-revive-watch-'));
  const prevState = process.env.ROUTER_STATE_DIR;
  process.env.ROUTER_STATE_DIR = root;
  try {
    const notified = [];
    const client = {
      async fetchAgent() { return null; },
      async fetchAgents() { return {entries: [{id: 'w-obs'}]}; },
      async sendCorrelatedSessionRequest() { return {snapshot: null}; },
    };
    const observed = await execute(client, {
      operation: 'observe', dispatch_id: 'd-missing-rec', parent_id: 'parent-1',
      create_deadline: '2026-11-25T01:00:00Z', ensure_watch: true,
    }, async (input) => { notified.push(input); return {status: 'watching', pid: 1234, state_file: 'x'}; });
    assert.equal(observed.ok, true);
    assert.equal(notified.length, 1);
    assert.equal(notified[0].dispatch_id, 'd-missing-rec');
    assert.equal(notified[0].parent_id, 'parent-1');

    const file = notificationFile('d-sched-revive');
    fs.mkdirSync(path.dirname(file), {recursive: true});
    fs.writeFileSync(`${file}.creation-failed`, 'host_creation_failed');
    fs.writeFileSync(file, JSON.stringify({dispatch_id: 'd-sched-revive', parent_id: 'parent-1', pid: 999999,
      status: 'creation_failed', delivered: [], pending: null}));
    const retryAt = new Date(Date.now() + 120_000).toISOString();
    await reviveRetryWatch('d-sched-revive', 'parent-1', retryAt);
    assert.equal(fs.existsSync(`${file}.creation-failed`), false);
    const revived = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(revived.status, 'watching');
    assert.equal(revived.fallback?.status, 'scheduled');
    assert.equal(revived.fallback?.retry_at, retryAt);

    // A receipt that already ended otherwise than `creation_failed` is left untouched by reviveRetryWatch.
    const doneFile = notificationFile('d-already-delivered');
    const deliveredRecord = {dispatch_id: 'd-already-delivered', parent_id: 'parent-1', pid: 999999,
      status: 'delivered', delivered: ['terminal'], pending: null, terminal: {reason: 'replied'}};
    fs.writeFileSync(doneFile, JSON.stringify(deliveredRecord));
    await reviveRetryWatch('d-already-delivered', 'parent-1', retryAt);
    assert.deepEqual(JSON.parse(fs.readFileSync(doneFile, 'utf8')), deliveredRecord);

    // An unlabelled resumed worker (`bound_unlabeled_from`) is bound for stuckProviderRetry and stopped when stuck.
    let cancelledId = null;
    const unlabeledClient = {
      async fetchAgent() {
        return {agent: {id: 'w-unlabeled', status: 'running', labels: {'router.dispatch_id': 'prev-d'},
          lastUserMessageAt: new Date(T0 - MINUTE).toISOString()}};
      },
      async fetchAgentTimeline() {
        return {hasOlder: false, entries: [progress(T0 - MINUTE), retryEntry(1, T0), retryEntry(2, T0 + 2 * MINUTE)]};
      },
      async cancelAgent(id) { cancelledId = id; },
      async sendMessage() {},
    };
    const unlabeledRec = {dispatch_id: 'd-unlabeled-stuck', parent_id: 'parent-1', agent_id: 'w-unlabeled',
      resumed: true, bound_unlabeled_from: 'prev-d', seen: true, status: 'watching',
      created_at: T0 - 2 * MINUTE, deadline: T0 + 24 * 60 * MINUTE, delivered: [], pending: null};
    await notificationStep(unlabeledClient, unlabeledRec, () => {}, T0 + 6 * MINUTE, null);
    assert.equal(cancelledId, 'w-unlabeled');
    assert.equal(unlabeledRec.terminal?.failure_code, RETRY_STUCK_CODE);
  } finally {
    if (prevState === undefined) delete process.env.ROUTER_STATE_DIR; else process.env.ROUTER_STATE_DIR = prevState;
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('a parent whose session is not loaded still gets the notice, and only an archived one does not', async () => {
  // Rule (parentGone): Paseo loads a `closed` agent for the message; a message to an archived one would unarchive it.
  for (const [archivedAt, sends] of [[null, 1], ['2026-12-23T00:00:00Z', 0]]) {
    const parent = {status: 'closed', archivedAt};
    const f = watchFixture();
    const {fetchAgent} = f.client;
    f.client.fetchAgent = async id => id === f.record.parent_id ? {agent: parent} : fetchAgent(id);
    f.setAgent({status: 'idle', attentionReason: 'finished'});
    f.record.started = true;
    await notificationStep(f.client, f.record, f.persist, 10);
    assert.equal(f.calls.length, sends);
    assert.equal(f.record.status, sends ? 'delivered' : 'parent_unavailable');
    const sent = [];
    const answer = await sendNotice({fetchAgent: async () => ({agent: parent}), sendMessage: async (...args) => { sent.push(args); }},
      {parent_id: 'parent-a', text: 'done', message_id: 'a'.repeat(64)});
    assert.equal(sent.length, sends);
    assert.equal(answer.error, sends ? undefined : 'parent_unavailable');
  }
});

test('a retried second-opinion notice whose id is already in the parent timeline is not sent again', async () => {
  // Rule (sendNotice, check_first): a retry first looks for its message id; one already there is not a second message.
  const id = 'a'.repeat(64);
  const sent = [];
  const client = {fetchAgent: async () => ({agent: {status: 'running'}}),
    fetchAgentTimeline: async () => ({entries: [{turnId: 't-1', item: {type: 'user_message', messageId: id, text: 'second opinion'}}]}),
    sendMessage: async (...args) => { sent.push(args); }};
  const notice = {parent_id: 'parent-a', text: 'second opinion', message_id: id};
  assert.deepEqual(await sendNotice(client, {...notice, check_first: true}),
    {ok: true, sent: false, already: true, message_id: id});
  assert.equal(sent.length, 0);
  // The same notice under a later id: the id it went out with before counts too.
  assert.deepEqual(await sendNotice(client, {...notice, message_id: 'b'.repeat(64), earlier_ids: [id], check_first: true}),
    {ok: true, sent: false, already: true, message_id: id});
  assert.equal(sent.length, 0);
  assert.equal((await sendNotice(client, notice)).sent, true);
  assert.equal(sent.length, 1);
});


test('a follow-up failure must belong to the bound worker and a newer, ended prompt', () => {
  const watched = {dispatchId: 'd1', agentId: 'worker', parentId: 'parent', baseline: '2026-12-08T14:00:00Z'};
  const agent = {id: 'worker', labels: {'router.dispatch_id': 'd1', 'router.parent_id': 'parent'},
    lastUserMessageAt: '2026-12-08T14:01:00Z', attentionTimestamp: '2026-12-08T14:02:00Z',
    status: 'idle', attentionReason: 'error', lastError: 'opaque refusal'};
  const now = Date.parse('2026-12-08T14:03:00Z');
  assert.deepEqual(followupEnding({...agent, lastUserMessageAt: watched.baseline}, watched, now), {done: false});
  assert.deepEqual(followupEnding({...agent, attentionTimestamp: '2026-12-08T14:00:59Z'}, watched, now), {done: false});
  assert.deepEqual(followupEnding({...agent, status: 'running'}, watched, now), {done: false});
  assert.deepEqual(followupEnding({...agent, attentionReason: 'finished'}, watched, now), {done: true});
  assert.deepEqual(followupEnding({...agent, labels: {'router.dispatch_id': 'later'}}, watched, now), {done: true});
  assert.deepEqual(followupEnding(agent, watched, now), {done: true, receipt: {agent_id: 'worker',
    turn_at: '2026-12-08T14:01:00.000Z', terminal: {reason: 'error', at: '2026-12-08T14:02:00.000Z',
      failure_code: TURN_FAILED_CODE, provider_message: 'opaque refusal'}}});
});

test('a terminal dispatch continuation verdict has the same deadline as telemetry alone', async () => {
  const budget = 10000;
  const argv = [process.execPath, '-e', 'setTimeout(() => console.log("Continuation: too late"), 10500)', '--'];
  const start = Date.now();
  const text = await continuationVerdict('worker',
    {...process.env, AGENTCOMPASS_CONTINUATION_ARGV: JSON.stringify(argv)}, 'd1');
  assert.match(text, /^Continuation: unknown \(verdict_unavailable\)/);
  assert.ok(Date.now() - start < budget + 2500);
});


test('only one worker observer owns a live claim and a matched stream completion ends it', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'followup-claim-'));
  try {
    const lock = path.join(root, 'worker.lock');
    assert.equal(claimFollowupWatch(lock), true);
    assert.equal(claimFollowupWatch(lock), false);
    const w = {agentId: 'worker', baseline: '2026-12-08T14:00:00Z'};
    const stream = {};
    const ev = (type, turnId) => ({type: 'agent_stream', payload: {agentId: 'worker',
      timestamp: '2026-12-08T14:01:00Z', event: {type, turnId}}});
    assert.equal(followupStreamEnding(ev('turn_started', 'ours'), w, stream), null);
    assert.equal(followupStreamEnding(ev('turn_completed', 'other'), w, stream), null);
    assert.deepEqual(followupStreamEnding(ev('turn_completed', 'ours'), w, stream), {done: true});
  } finally { fs.rmSync(root, {recursive: true, force: true}); }
});

test('a metadata update cannot date a stale error from an earlier turn', () => {
  const w = {dispatchId: 'd1', agentId: 'worker', parentId: 'parent', baseline: '2026-12-08T14:00:00Z'};
  const a = {id: 'worker', labels: {'router.dispatch_id': 'd1', 'router.parent_id': 'parent'},
    lastUserMessageAt: '2026-12-08T14:01:00Z', updatedAt: '2026-12-08T14:02:00Z',
    status: 'idle', attentionReason: 'error', lastError: 'old error'};
  assert.deepEqual(followupEnding(a, w, Date.parse('2026-12-08T14:03:00Z')), {done: false});
});

test('the follow-up watcher hands off a durable deduplicated receipt without starting a classifier', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'followup-handoff-'));
  try {
    const watch = {dispatchId: 'd1', agentId: 'worker'};
    const receipt = {agent_id: 'worker', turn_at: '2026-12-08T14:01:00Z',
      terminal: {reason: 'error', at: '2026-12-08T14:02:00Z', failure_code: TURN_FAILED_CODE}};
    saveFollowupFailure(watch, receipt, root);
    saveFollowupFailure(watch, receipt, root);
    const folder = path.join(root, 'paseo-followup-failures');
    const names = fs.readdirSync(folder);
    assert.equal(names.length, 1);
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(folder, names[0]), 'utf8')), {...receipt, dispatch_id: 'd1'});
  } finally { fs.rmSync(root, {recursive: true, force: true}); }
});

test('createClient prefers live ownerEndpoint over local-credential, supports worker-owner-endpoint fallback, and classes owner IPC ENOENT as refused', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-owner-ipc-'));
  const old = process.env.PASEO_HOME;
  process.env.PASEO_HOME = home;
  const servers = [];
  const startOwnerSocket = async (label) => {
    const endpoint = process.platform === 'win32'
      ? `\\\\.\\pipe\\agentcompass-test-${label}-${randomUUID()}`
      : path.join(home, `${label}.sock`);
    const wss = new SdkWebSocketServer({noServer: true});
    const httpServer = http.createServer();
    httpServer.on('upgrade', (req, socket, head) => {
      wss.handleUpgrade(req, socket, head, ws => {
        ws.close(1008, 'owner-ipc-handshake-reached');
      });
    });
    await new Promise((resolve, reject) => {
      httpServer.once('error', reject);
      httpServer.listen(endpoint, resolve);
    });
    servers.push({close: () => { wss.close(); httpServer.close(); }});
    return endpoint;
  };
  const input = {operation: 'create'};
  try {
    // 1. Live paseo.pid with ownerEndpoint and NO local-credential file uses Owner IPC
    const directEndpoint = await startOwnerSocket('direct');
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${await closedPort()}`,
      serverId: 'srv-direct',
      ownerEndpoint: directEndpoint,
    }));
    const directState = {};
    const directErr = await connectFailure(await createClient(directState));
    assert.equal(directState.unreadable, undefined);
    assert.equal(directState.opened, true);
    assert.equal(hostFailure(directErr, false, input, directState).condition, 'rejected');
    assert.equal(hostFailure(new sdkModule.DaemonAuthenticationError('password_required'), false, input, directState)
      .condition, 'owner_authentication');

    // 2. Live paseo.pid without ownerEndpoint falls back to matching live worker-owner-endpoint.json
    const workerEndpoint = await startOwnerSocket('worker');
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${await closedPort()}`,
      serverId: 'srv-upgrade',
    }));
    fs.writeFileSync(path.join(home, 'worker-owner-endpoint.json'), JSON.stringify({
      pid: process.pid,
      supervisorPid: process.pid,
      serverId: 'srv-upgrade',
      ownerEndpoint: workerEndpoint,
      startedAt: new Date().toISOString(),
    }));
    const workerState = {};
    const workerErr = await connectFailure(await createClient(workerState));
    assert.equal(workerState.unreadable, undefined);
    assert.equal(workerState.opened, true);
    assert.equal(hostFailure(workerErr, false, input, workerState).condition, 'rejected');

    // 3. Owner IPC ENOENT (dead/missing pipe or socket) is classed as refused, not credential_unreadable or unreachable
    const missingEndpoint = process.platform === 'win32'
      ? `\\\\.\\pipe\\agentcompass-missing-${randomUUID()}`
      : path.join(home, 'missing.sock');
    fs.rmSync(path.join(home, 'worker-owner-endpoint.json'), {force: true});
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${await closedPort()}`,
      serverId: 'srv-missing',
      ownerEndpoint: missingEndpoint,
    }));
    const missingState = {};
    const missingErr = await connectFailure(await createClient(missingState));
    const missingAnswer = hostFailure(missingErr, false, input, missingState);
    assert.equal(missingState.unreadable, undefined);
    assert.equal(missingAnswer.condition, 'refused');
    assert.equal(JSON.stringify(missingAnswer).includes('agentcompass-missing'), false);

    // 4. Legacy Paseo (no ownerEndpoint in paseo.pid or worker-owner-endpoint.json) keeps TCP + local-credential
    const legacyPort = await closedPort();
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: `127.0.0.1:${legacyPort}`}}));
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${legacyPort}`,
      serverId: 'srv-legacy',
    }));
    const legacyMissingCred = {};
    const legacyUnreadErr = await connectFailure(await createClient(legacyMissingCred));
    assert.equal(hostFailure(legacyUnreadErr, false, input, legacyMissingCred).condition, 'credential_unreadable');

    fs.writeFileSync(path.join(home, 'local-credential'), 'legacy-fixture-token');
    const legacyWithCred = {};
    const legacyRefusedErr = await connectFailure(await createClient(legacyWithCred));
    assert.equal(hostFailure(legacyRefusedErr, false, input, legacyWithCred).condition, 'refused');
  } finally {
    for (const server of servers) server.close();
    if (old === undefined) delete process.env.PASEO_HOME; else process.env.PASEO_HOME = old;
    fs.rmSync(home, {recursive: true, force: true});
  }
});

test('createClient rejects invalid ownerEndpoint and non-loopback TCP listen, rejects incomplete locks or stale workers, and rediscovers rotated owner pipes on reconnect', async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-owner-guard-'));
  const old = process.env.PASEO_HOME;
  process.env.PASEO_HOME = home;
  const servers = [];
  const startCountingOwnerSocket = async (label) => {
    const endpoint = process.platform === 'win32'
      ? `\\\\.\\pipe\\agentcompass-rotate-${label}-${randomUUID()}`
      : path.join(home, `rotate-${label}.sock`);
    const hits = {count: 0};
    const httpServer = http.createServer();
    const wss = new SdkWebSocketServer({noServer: true});
    httpServer.on('upgrade', (req, socket, head) => {
      hits.count++;
      wss.handleUpgrade(req, socket, head, (ws) => ws.close(1008, 'fixture-reject'));
    });
    await new Promise((resolve, reject) => {
      httpServer.once('error', reject);
      httpServer.listen(endpoint, () => resolve());
    });
    const handle = {endpoint, hits, close: () => { wss.close(); httpServer.close(); }};
    servers.push(handle);
    return handle;
  };
  const input = {operation: 'create'};
  try {
    const closedLegacyPort = await closedPort();
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: `127.0.0.1:${closedLegacyPort}`}}));
    fs.writeFileSync(path.join(home, 'local-credential'), 'legacy-fixture-token');

    // B1a: Invalid ownerEndpoint values are rejected with BridgeError before net.connect()
    const badEndpoints = process.platform === 'win32'
      ? ['6767', '\\\\evil\\pipe\\paseo', '\\\\.\\pipe\\..\\escape', '\\\\.\\pipe\\12345', '\\\\.\\pipe\\bad\nname']
      : ['6767', 'relative.sock', '/tmp/../escape.sock', '/tmp/bad\nname.sock'];
    for (const bad of badEndpoints) {
      fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
        pid: process.pid,
        startedAt: new Date().toISOString(),
        hostname: 'fixture',
        uid: 0,
        listen: `127.0.0.1:${closedLegacyPort}`,
        serverId: 'srv-bad',
        ownerEndpoint: bad,
      }));
      await assert.rejects(() => createClient({}), (err) => err instanceof BridgeError);
    }

    // B1b: Non-loopback or portless config.json daemon.listen is rejected before attaching localCredential;
    // explicit loopback port 80 (which WHATWG URL normalizes to empty .port) is accepted;
    // paseo.pid.listen cannot override config.json with a non-loopback address.
    fs.rmSync(path.join(home, 'paseo.pid'), {force: true});
    for (const badListen of [
      'evil.example.com:6767', '0.0.0.0:6767', '192.168.1.10:6767', '127.0.0.1:6767/evil',
      '127.0.0.1', '[::1]', 'localhost', '127.0.0.1:',
    ]) {
      fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: badListen}}));
      await assert.rejects(() => createClient({}), (err) => err instanceof BridgeError);
    }
    for (const port80Listen of ['127.0.0.1:80', '[::1]:80']) {
      fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: port80Listen}}));
      const port80Client = await createClient({});
      await port80Client.close();
    }
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: `127.0.0.1:${closedLegacyPort}`}}));
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: 'evil.example.com:6767',
      serverId: 'srv-nonlocal-pid',
    }));
    const legacyFallbackState = {};
    const legacyFallbackErr = await connectFailure(await createClient(legacyFallbackState));
    assert.equal(hostFailure(legacyFallbackErr, false, input, legacyFallbackState).condition, 'refused');

    // B2a: Incomplete paseo.pid lock (missing or unparseable startedAt) is ignored, not trusted for ownerEndpoint
    const ignoredSocket = await startCountingOwnerSocket('ignored');
    for (const badLock of [
      {pid: process.pid, hostname: 'fixture', uid: 0, listen: null, ownerEndpoint: ignoredSocket.endpoint},
      {pid: process.pid, startedAt: 'not-a-timestamp', hostname: 'fixture', uid: 0, listen: null, ownerEndpoint: ignoredSocket.endpoint},
      {pid: process.pid, startedAt: new Date().toISOString(), ownerEndpoint: ignoredSocket.endpoint},
    ]) {
      fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify(badLock));
      const st = {};
      const err = await connectFailure(await createClient(st));
      assert.equal(st.ownerIpc, undefined);
      assert.equal(ignoredSocket.hits.count, 0);
      assert.equal(hostFailure(err, false, input, st).condition, 'refused');
    }

    // B2b: Stale worker-owner-endpoint.json (startedAt earlier than paseo.pid.startedAt) is rejected
    const now = Date.now();
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date(now).toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${closedLegacyPort}`,
      serverId: 'srv-stale-worker',
    }));
    fs.writeFileSync(path.join(home, 'worker-owner-endpoint.json'), JSON.stringify({
      pid: process.pid,
      supervisorPid: process.pid,
      serverId: 'srv-stale-worker',
      ownerEndpoint: ignoredSocket.endpoint,
      startedAt: new Date(now - 10_000).toISOString(),
    }));
    const staleWorkerState = {};
    const staleWorkerErr = await connectFailure(await createClient(staleWorkerState));
    assert.equal(staleWorkerState.ownerIpc, undefined);
    assert.equal(ignoredSocket.hits.count, 0);
    assert.equal(hostFailure(staleWorkerErr, false, input, staleWorkerState).condition, 'refused');

    // B3: Reconnecting the same client after pipe rotation A -> B discovers pipe B
    fs.rmSync(path.join(home, 'worker-owner-endpoint.json'), {force: true});
    const pipeA = await startCountingOwnerSocket('a');
    const pipeB = await startCountingOwnerSocket('b');
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${closedLegacyPort}`,
      serverId: 'srv-rotate',
      ownerEndpoint: pipeA.endpoint,
    }));
    const rotState = {};
    const rotClient = await createClient(rotState);
    let errA;
    try { await rotClient.connect(); } catch (error) { errA = error; }
    assert.ok(errA, 'first connect did not fail');
    assert.equal(pipeA.hits.count, 1);
    assert.equal(pipeB.hits.count, 0);
    assert.equal(hostFailure(errA, false, input, rotState).condition, 'rejected');

    pipeA.close();
    const missingPipe = process.platform === 'win32'
      ? `\\\\.\\pipe\\agentcompass-rotate-missing-${randomUUID()}`
      : path.join(home, 'rotate-missing.sock');
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${closedLegacyPort}`,
      serverId: 'srv-rotate',
      ownerEndpoint: missingPipe,
    }));
    let errMissing;
    try { await rotClient.connect(); } catch (error) { errMissing = error; }
    assert.ok(errMissing, 'connect to missing pipe did not fail');
    assert.equal(rotState.opened, false);
    assert.equal(hostFailure(errMissing, false, input, rotState).condition, 'refused');

    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: `127.0.0.1:${closedLegacyPort}`,
      serverId: 'srv-rotate',
      ownerEndpoint: pipeB.endpoint,
    }));
    const errB = await connectFailure(rotClient);
    assert.equal(pipeB.hits.count, 1);
    assert.equal(rotState.opened, true);
    assert.equal(hostFailure(errB, false, input, rotState).condition, 'rejected');
  } finally {
    for (const server of servers) server.close();
    if (old === undefined) delete process.env.PASEO_HOME; else process.env.PASEO_HOME = old;
    fs.rmSync(home, {recursive: true, force: true});
  }
});

test('main() classifies endpoint validation BridgeError as bridge_error while preserving sdk_setup_failed', async () => {
  const {spawnSync} = await import('node:child_process');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-main-endpoint-err-'));
  const home = path.join(root, '.paseo');
  fs.mkdirSync(home, {recursive: true});
  const bridgePath = fileURLToPath(new URL('./paseo_dispatch_bridge.mjs', import.meta.url));
  const payload = JSON.stringify({operation: 'provider_models'});
  try {
    // Invalid ownerEndpoint -> host_connection_failed / bridge_error (not sdk_setup_failed)
    fs.writeFileSync(path.join(home, 'paseo.pid'), JSON.stringify({
      pid: process.pid,
      startedAt: new Date().toISOString(),
      hostname: 'fixture',
      uid: 0,
      listen: '127.0.0.1:6767',
      serverId: 'srv-bad',
      ownerEndpoint: '6767',
    }));
    const badOwner = spawnSync(process.execPath, [bridgePath], {
      env: {...process.env, PASEO_HOME: home, ROUTER_PASEO_SDK_ROOT: sdkRoot},
      input: payload,
      encoding: 'utf8',
      timeout: 15_000,
    });
    assert.equal(badOwner.status, 0, badOwner.stderr);
    assert.deepEqual(JSON.parse(badOwner.stdout), {
      ok: false, sent: false, error: 'host_connection_failed', condition: 'bridge_error',
    });

    // Invalid config.json daemon.listen -> host_connection_failed / bridge_error (not sdk_setup_failed)
    fs.rmSync(path.join(home, 'paseo.pid'), {force: true});
    fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify({daemon: {listen: 'evil.example.com:6767'}}));
    const badListen = spawnSync(process.execPath, [bridgePath], {
      env: {...process.env, PASEO_HOME: home, ROUTER_PASEO_SDK_ROOT: sdkRoot},
      input: payload,
      encoding: 'utf8',
      timeout: 15_000,
    });
    assert.equal(badListen.status, 0, badListen.stderr);
    assert.deepEqual(JSON.parse(badListen.stdout), {
      ok: false, sent: false, error: 'host_connection_failed', condition: 'bridge_error',
    });

    // Missing SDK dependencies still report sdk_setup_failed with exit code 1
    const emptySdk = path.join(root, 'empty-sdk');
    fs.mkdirSync(emptySdk, {recursive: true});
    const missingSdk = spawnSync(process.execPath, [bridgePath], {
      env: {...process.env, PASEO_HOME: home, ROUTER_PASEO_SDK_ROOT: emptySdk},
      input: payload,
      encoding: 'utf8',
      timeout: 15_000,
    });
    assert.equal(missingSdk.status, 1);
    const missingOut = JSON.parse(missingSdk.stdout);
    assert.equal(missingOut.error, 'sdk_setup_failed');
    assert.match(missingOut.setupHint ?? '', /^Paseo bridge dependencies are missing/);
  } finally {
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('a receipt key conflict never derives a new id or keeps retrying a terminal send', async () => {
  const other = accepted(idOf('child'), {item: {type:'user_message', messageId:idOf('child'), text:'ANOTHER NOTICE'}});
  for (const [entries, outcome] of [[[], 'undelivered'], [[other], 'undelivered'], [[accepted(idOf('child'), {item: {type:'user_message', messageId:idOf('child'), text:'THE NOTICE'}})], 'found']]) {
    await withNoticeState(async () => {
      const file = writeRecord('child', pendingRecord());
      const sends = [];
      const client = unknownClient(entries, sends);
      client.sendMessage = async (...args) => { sends.push(args); throw new Error('agent_request_key_conflict'); };
      const result = await notifyEnd(client, {dispatch_id:'child', parent_id:'parent'}, LATER);
      assert.equal(result.outcome, outcome);
      assert.equal(JSON.parse(fs.readFileSync(file)).status, outcome === 'found' ? 'delivered' : 'undelivered');
      await notifyEnd(client, {dispatch_id:'child', parent_id:'parent'}, LATER);
      assert.equal(sends.length, 1);
      const standalone = await sendNotice(client, {parent_id:'parent', message_id:idOf('child'), text:'THE NOTICE'}, LATER);
      assert.equal(standalone.already === true, outcome === 'found');
      if (outcome !== 'found') assert.equal(standalone.error, 'agent_request_key_conflict');
      const f = watchFixture();
      f.record.pending = pendingRecord().pending;
      f.client.sendMessage = client.sendMessage;
      f.client.fetchAgentTimeline = client.fetchAgentTimeline;
      assert.equal(await notificationStep(f.client, f.record, f.persist, LATER, null), true);
      assert.equal(f.record.status, outcome === 'found' ? 'delivered' : 'undelivered');
    });
  }
});

test('catch-up leaves a live watcher receipt untouched and stale watcher cannot replace a terminal receipt', async () => {
  await withChild(WATCHER_ARGS('child'), watcher => withNoticeState(async () => {
    const record = pendingRecord({pid: watcher.pid});
    const file = writeRecord('child', record);
    fs.writeFileSync(`${file}.lock`, String(watcher.pid));
    const client = unknownClient([], []);
    client.sendMessage = async () => assert.fail('catch-up must not send while watcher owns receipt');
    assert.deepEqual(await notifyEnd(client, {dispatch_id:'child', parent_id:'parent'}), {ok:false,error:'watcher_pending'});
    assert.deepEqual(JSON.parse(fs.readFileSync(file)), record);
    const terminal = {...record, status:'delivered', delivered:['terminal'], pending:null};
    writeRecord('child', terminal);
    const f = watchFixture();
    f.record.pending = record.pending;
    assert.equal(await notificationStep(f.client, f.record, () => fs.writeFileSync(file,JSON.stringify(f.record)), LATER, null, () => JSON.parse(fs.readFileSync(file))), true);
    assert.deepEqual(JSON.parse(fs.readFileSync(file)), terminal);
    assert.equal(f.calls.length,0);
  }));
});

test('a timeline row under the notice id with another text is a conflict, never a delivery', async () => {
  const other = accepted(idOf('child'), {item: {type: 'user_message', messageId: idOf('child'), text: 'ANOTHER NOTICE'}});
  const notice = {parent_id: 'parent', message_id: idOf('child'), text: 'THE NOTICE'};
  for (const check_first of [true, false]) {
    const sends = [];
    assert.deepEqual(await sendNotice(unknownClient([other], sends), {...notice, check_first}),
      {ok: false, sent: false, error: 'agent_request_key_conflict', message_id: idOf('child')});
    assert.equal(sends.length, check_first ? 0 : 1);
  }
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const sends = [];
    const answer = await notifyEnd(unknownClient([other], sends), {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    assert.equal(answer.outcome, 'undelivered');
    assert.equal(sends.length, 1, 'no new id');
    assert.equal(JSON.parse(fs.readFileSync(file)).status, 'undelivered');
  });
});

test('a catch-up writes only over the receipt it read, and a starting watcher takes over what a catch-up wrote', async () => {
  const open = {status: 'watching', pending: null, terminal: undefined};
  const input = {dispatch_id: 'child', parent_id: 'parent'};
  const client = (sends, onParent = () => {}) => ({fetchAgentTimeline: async () => ({entries: []}),
    fetchAgent: async id => { if (id === 'parent') onParent(); return {agent: {id, status: 'running'}}; },
    sendMessage: async (...args) => { sends.push(args); }});
  // two catch-ups of one receipt: one sends, the other writes nothing
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord(open));
    const sends = [];
    const answers = await Promise.all(['canceled', 'completed'].map(ended_as =>
      notifyEnd(client(sends), {...input, ended_as})));
    assert.equal(sends.length, 1);
    assert.equal(answers.filter(answer => answer.sent).length, 1);
    assert.equal(JSON.parse(fs.readFileSync(file)).status, 'delivered');
  });
  // the receipt ends while the catch-up is reading the host
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord(open));
    const ended = pendingRecord({status: 'delivered', delivered: ['terminal'], delivery_message_id: 'a'.repeat(64)});
    const sends = [];
    const answer = await notifyEnd(client(sends, () => writeRecord('child', ended)), input);
    assert.equal(answer.message_id, 'a'.repeat(64));
    assert.equal(sends.length, 0);
    assert.deepEqual(JSON.parse(fs.readFileSync(file)), JSON.parse(JSON.stringify(ended)));
  });
  // another writer holds the receipt's lock: the catch-up does not wait and does not send
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord(open));
    fs.mkdirSync(`${file}.write`);
    const sends = [];
    assert.deepEqual(await notifyEnd(client(sends), input), {ok: false, error: 'receipt_changed'});
    assert.equal(sends.length, 0);
  });
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const stale = pendingRecord({pending: null});
    assert.equal(await takeReceipt(file, stale), true);
    assert.equal(JSON.parse(fs.readFileSync(file)).pending.text, 'THE NOTICE');
    writeRecord('child', pendingRecord({status: 'delivered', delivered: ['terminal'], pending: null}));
    assert.equal(await takeReceipt(file, stale), false);
    assert.equal(JSON.parse(fs.readFileSync(file)).status, 'delivered');
  });
});

// A conflict client: the first parent-timeline read waits until the test releases it (`release`), and `entered` resolves
// once that read began. Every send is answered with the daemon's key conflict.
function pausedConflictClient(entries, sends, parent = () => ({status: 'running'})) {
  let blocked = true, entered, release;
  const inTimeline = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const timeline = pagedTimeline(entries);
  return {inTimeline, release: () => release(), client: {
    fetchAgent: async id => ({agent: id === 'parent' ? {id, ...parent()} : {id, status: 'running'}}),
    fetchAgentTimeline: async (...args) => {
      if (blocked) { blocked = false; entered(); await gate; }
      return timeline(...args);
    },
    sendMessage: async (...args) => { sends.push(args); throw new Error('agent_request_key_conflict'); },
  }};
}

test('a key conflict stays the outcome when a watcher takes the receipt while the conflict is looked up', async () => {
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord());
    const sends = [];
    const paused = pausedConflictClient([], sends);
    const catchup = notifyEnd(paused.client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    await paused.inTimeline;
    const watcher = pendingRecord({pending: null});
    assert.equal(await takeReceipt(file, watcher), true);
    const read = () => JSON.parse(fs.readFileSync(file, 'utf8'));
    const persist = () => fs.writeFileSync(file, JSON.stringify(watcher));
    assert.equal(await notificationStep(paused.client, watcher, persist, LATER, null, read), false);
    assert.equal(sends.length, 1, 'the watcher sends nothing while the catch-up holds the notice');
    paused.release();
    assert.deepEqual(await catchup, {ok: true, sent: false, error: 'notice_undelivered', outcome: 'undelivered',
      message_id: idOf('child')});
    assert.equal(read().status, 'undelivered');
    assert.equal(await notificationStep(paused.client, watcher, persist, LATER, null, read), true);
    assert.equal(sends.length, 1);
  });
});

test('a recorded key conflict ends the notice without a send, even once its parent is archived', async () => {
  for (const [entries, status] of [[[], 'undelivered'], [[accepted(idOf('child'))], 'delivered']]) {
    await withNoticeState(async () => {
      const conflicted = pendingRecord({pending: {...pendingRecord().pending, conflicted: true}});
      const file = writeRecord('child', conflicted);
      const sends = [];
      const client = {
        fetchAgent: async id => ({agent: id === 'parent' ? {id, status: 'idle', archivedAt: SAVED_AT} : {id, status: 'running'}}),
        fetchAgentTimeline: pagedTimeline(entries),
        sendMessage: async (...args) => { sends.push(args); },
      };
      const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
      assert.equal(answer.outcome, status === 'delivered' ? 'found' : 'undelivered', JSON.stringify(answer));
      assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).status, status);
      const f = watchFixture();
      f.record.pending = structuredClone(conflicted.pending);
      Object.assign(f.client, client);
      assert.equal(await notificationStep(f.client, f.record, f.persist, LATER, null), true);
      assert.equal(f.record.status, status);
      if (status === 'delivered') assert.equal(f.record.delivery_outcome, 'found');
      assert.equal(sends.length, 0);
    });
  }
});

test('a second catch-up while the first looks up a key conflict changes nothing, even with the parent archived', async () => {
  const input = {dispatch_id: 'child', parent_id: 'parent'};
  for (const [entries, status, outcome] of [[[], 'undelivered', 'undelivered'], [[accepted(idOf('child'))], 'delivered', 'found']]) {
    await withNoticeState(async () => {
      const file = writeRecord('child', pendingRecord());
      const sends = [];
      let archived = false;
      const paused = pausedConflictClient(entries, sends,
        () => ({status: 'running', ...(archived ? {archivedAt: SAVED_AT} : {})}));
      const first = notifyEnd(paused.client, input, LATER);
      await paused.inTimeline;
      archived = true;
      const before = fs.readFileSync(file, 'utf8');
      assert.deepEqual(await notifyEnd(paused.client, input, LATER), {ok: false, error: 'receipt_changed'});
      assert.equal(fs.readFileSync(file, 'utf8'), before);
      paused.release();
      assert.equal((await first).outcome, outcome);
      assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).status, status);
      assert.equal(sends.length, 1);
    });
  }
});

// Native Paseo `agent_finished` tool_call row as projected by server agent-messages/envelope.js.
const nativeFinished = (workerId, {title = 'Worker Title', reply = 'done', timestamp = '2026-11-21T08:00:05.000Z',
  turnId = 'turn-native', callId = `paseo-agent-message:sub-1:idle:${workerId}`, truncated = false} = {}) => ({
  turnId,
  timestamp,
  item: {
    type: 'tool_call',
    callId,
    name: 'agent_finished',
    status: 'completed',
    error: null,
    detail: {
      type: 'plain_text',
      label: title,
      text: `Agent ${workerId} (${title}) finished.\n\n<agent-response>\n${reply}` +
        (truncated ? '\n[truncated 500 chars; use get_agent_activity for the full response]' : '') +
        '\n</agent-response>',
      icon: 'bot',
    },
  },
});

const queueClient = (features, entries, sends) => ({
  getLastServerInfoMessage: () => (features === null ? null : {features}),
  fetchAgent: async id => ({agent: {id, status: 'running'}}),
  fetchAgentTimeline: pagedTimeline(entries),
  sendMessage: async (...args) => { sends.push(args); },
});

test('parent notices queue when host supports nonAgentMessageQueue and omit activeTurnBehavior on older hosts', async () => {
  await withNoticeState(async () => {
    const id = 'a'.repeat(64);
    assert.deepEqual(parentNoticeSendOptions(queueClient({nonAgentMessageQueue: true}, [], []), id),
      {messageId: id, activeTurnBehavior: 'queue'});
    assert.deepEqual(parentNoticeSendOptions(queueClient({}, [], []), id), {messageId: id});
    assert.deepEqual(parentNoticeSendOptions(queueClient(null, [], []), id), {messageId: id});
    const qSends = [], oldSends = [];
    await sendNotice(queueClient({nonAgentMessageQueue: true}, [], qSends), {parent_id: 'parent', text: 'hi', message_id: id});
    await sendNotice(queueClient({}, [], oldSends), {parent_id: 'parent', text: 'hi', message_id: id});
    assert.equal(qSends[0][2].activeTurnBehavior, 'queue');
    assert.equal('activeTurnBehavior' in oldSends[0][2], false);
    writeRecord('qchild', pendingRecord({dispatch_id: 'qchild', pending: {key: 'terminal', text: 'THE NOTICE', saved_at: SAVED_AT}}));
    const nSends = [];
    const res = await notifyEnd(queueClient({nonAgentMessageQueue: true}, [], nSends), {dispatch_id: 'qchild', parent_id: 'parent'});
    assert.equal(res.sent, true);
    assert.equal(nSends[0][2].activeTurnBehavior, 'queue');
  });
});

test('native agent_finished suppresses duplicate clean finished notice without losing AC-only essentials or non-finished endings', async () => {
  const baseAt = '2026-11-21T08:00:00.000Z';
  const beforeAt = '2026-11-21T07:59:50.000Z';
  const afterAt = '2026-11-21T08:00:05.000Z';
  const cleanText = '[AgentCompass worker notification]\nDispatch: child\nWorker: worker-1\nState: finished\n' +
    'Continuation: same worker (carried 100 of 4,000,000 rotate_after_carried_tokens).\nFinal reply:\ndone\n';

  // Rule: accepted native agent_finished for the same worker at/after user_message_at (even before terminal.at)
  // suppresses a clean finished AC notice completely.
  await withNoticeState(async () => {
    const file = writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_at: Date.parse(baseAt) - 10_000, user_message_at: baseAt,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: '2026-11-21T08:00:10.000Z'},
      pending: {key: 'terminal', text: cleanText, saved_at: '2026-11-21T08:00:10.000Z'},
    }));
    const sends = [];
    const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true}, [nativeFinished('worker-1', {timestamp: afterAt})], sends),
      {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(answer.ok, true);
    assert.equal(answer.sent, false);
    assert.equal(answer.already, true);
    assert.equal(answer.evidence, 'delivered');
    assert.equal(answer.outcome, 'native');
    assert.equal(sends.length, 0);
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(saved.status, 'delivered');
    assert.equal(saved.delivery_owner, 'catchup');
    assert.equal(saved.delivery_outcome, 'native');
    assert.equal(saved.native_call_id, 'paseo-agent-message:sub-1:idle:worker-1');
    // A second catch-up after durable native settlement preserves catch-up ownership without sending.
    const retry = await notifyEnd(queueClient({nonAgentMessageQueue: true}, [nativeFinished('worker-1', {timestamp: afterAt})], sends),
      {dispatch_id: 'child', parent_id: 'parent'});
    assert.deepEqual(retry, {ok: true, sent: false, already: true, evidence: 'delivered',
      delivery_owner: 'catchup', delivery_outcome: 'native', message_id: idOf('child')});
    assert.equal(sends.length, 0);
  });

  // Legacy receipts without delivery_owner omit the field so callers keep defaulting to watcher provenance.
  await withNoticeState(async () => {
    writeRecord('legacy', {dispatch_id: 'legacy', parent_id: 'parent', status: 'delivered',
      delivered: ['terminal'], delivery_outcome: 'native', delivery_message_id: idOf('legacy'), pending: null});
    const sends = [];
    const retry = await notifyEnd(queueClient({nonAgentMessageQueue: true}, [], sends),
      {dispatch_id: 'legacy', parent_id: 'parent'});
    assert.deepEqual(retry, {ok: true, sent: false, already: true, evidence: 'delivered',
      delivery_outcome: 'native', message_id: idOf('legacy')});
    assert.equal(sends.length, 0);
  });

  // Rule: stale previous-turn native agent_finished, rejected native row, or another worker never suppress.
  for (const [label, rows] of [
    ['stale turn', [nativeFinished('worker-1', {timestamp: beforeAt})]],
    ['rejected native', [{...nativeFinished('worker-1', {timestamp: afterAt}), turnId: undefined}, systemError()]],
    ['other worker', [nativeFinished('worker-2', {timestamp: afterAt})]],
    ['unsubscribed', []],
  ]) {
    await withNoticeState(async () => {
      writeRecord('child', pendingRecord({
        agent_id: 'worker-1', created_at: Date.parse(baseAt), user_message_at: baseAt,
        terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
        pending: {key: 'terminal', text: cleanText, saved_at: afterAt},
      }));
      const sends = [];
      const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true}, rows, sends),
        {dispatch_id: 'child', parent_id: 'parent'});
      assert.equal(answer.sent, true, label);
      assert.equal(sends.length, 1, label);
      assert.equal(sends[0][1], cleanText, label);
    });
  }

  // Rule: non-finished endings and NOTHING_RUNS summaries never suppress even when native agent_finished exists.
  for (const [label, extra] of [
    ['error', {terminal: {reason: 'error', status: 'error', at: afterAt, failure_code: TURN_FAILED_CODE}}],
    ['create_failed', {terminal: {reason: 'creation failed', at: afterAt}}],
    ['retry_stuck', {terminal: {reason: 'provider retry stuck', at: afterAt}}],
    ['nothing_runs', {terminal: {reason: 'finished', at: afterAt}, fallback: {result: 'blocked', text: 'blocked'}}],
  ]) {
    await withNoticeState(async () => {
      writeRecord('child', pendingRecord({
        agent_id: 'worker-1', created_at: Date.parse(baseAt), user_message_at: baseAt, ...extra,
        pending: {key: 'terminal', text: cleanText, saved_at: afterAt},
      }));
      const sends = [];
      const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true}, [nativeFinished('worker-1', {timestamp: afterAt})], sends),
        {dispatch_id: 'child', parent_id: 'parent'});
      assert.equal(answer.sent, true, label);
      assert.equal(sends[0][1], cleanText, label);
    });
  }

  // Rule: AC-only essentials (rotate/roll, auth, attempts, Full text, native truncation) send a queued compact addendum
  // under a distinct derived message id without duplicating the full notice body when a file path is present.
  const rotateText = '[AgentCompass worker notification]\nDispatch: root-1\nAttempt dispatch: child\nWorker: worker-1\n' +
    'State: finished\nContinuation: rotate — carried 4,100,000 ≥ 4,000,000 rotate_after_carried_tokens; write a handoff brief and roll.\n' +
    'Inference authentication: expired.\nAttempts:\n- a1 failed\n- a2 completed\n' +
    'Final reply is 9000 characters. Full text: D:/state/child.report.txt\nSummary:\nhead\n';
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_at: Date.parse(baseAt), user_message_at: baseAt,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', text: rotateText, saved_at: afterAt},
    }));
    const sends = [];
    const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true},
      [nativeFinished('worker-1', {timestamp: afterAt, truncated: true})], sends),
    {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(answer.sent, true);
    assert.equal(sends.length, 1);
    assert.equal(sends[0][2].activeTurnBehavior, 'queue');
    assert.notEqual(sends[0][2].messageId, idOf('child'));
    assert.equal(sends[0][2].messageId, createHash('sha256').update('router-finish:child:terminal-addendum').digest('hex'));
    assert.match(sends[0][1], /^\[AgentCompass worker addendum\]/);
    assert.match(sends[0][1], /Continuation: rotate/);
    assert.match(sends[0][1], /Inference authentication: expired\./);
    assert.match(sends[0][1], /Attempts:\n- a1 failed\n- a2 completed/);
    assert.match(sends[0][1], /Full text: D:\/state\/child\.report\.txt/);
    assert.doesNotMatch(sends[0][1], /Summary:\nhead/);
  });

  // Rule: title parentheses and untitled native rows match accurately.
  assert.equal(isNativeFinishedForWorker(nativeFinished('w-1', {title: 'Step 1 (a)'}), 'w-1'), true);
  assert.equal(isNativeFinishedForWorker({turnId: 't', timestamp: afterAt, item: {type: 'tool_call', callId: 'c',
    name: 'agent_finished', status: 'completed', detail: {type: 'plain_text', text: 'Agent w-1 finished.'}}}, 'w-1'), true);
  assert.equal(extractAcOnlyAddendum({dispatch_id: 'd', agent_id: 'w'}, cleanText, false), null);
  assert.match(extractAcOnlyAddendum({dispatch_id: 'd', agent_id: 'w'}, cleanText, true), /Final reply:\ndone/);
});

test('unknown send outcome deduplicates against accepted native agent_finished without masking AC key conflicts', async () => {
  const baseAt = '2026-11-21T08:00:00.000Z';
  const afterAt = '2026-11-21T08:00:05.000Z';
  const cleanText = '[AgentCompass worker notification]\nDispatch: child\nWorker: worker-1\nState: finished\n' +
    'Continuation: same worker (carried 100 of 4,000,000 rotate_after_carried_tokens).\nFinal reply:\ndone\n';

  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_at: Date.parse(baseAt), user_message_at: baseAt,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', messageId: idOf('child'), text: cleanText, saved_at: SAVED_AT, sent_at: SAVED_AT},
    }));
    const sends = [];
    const client = {
      getLastServerInfoMessage: () => ({features: {nonAgentMessageQueue: true}}),
      fetchAgent: async id => ({agent: {id, status: 'running'}}),
      fetchAgentTimeline: pagedTimeline([nativeFinished('worker-1', {timestamp: afterAt})]),
      sendMessage: async (...args) => { sends.push(args); throw new Error(UNKNOWN); },
    };
    // Because pre-send already detects native, simulate the race where native lands DURING the sendMessage call.
    let timelineCalls = 0;
    client.fetchAgentTimeline = async (...args) => {
      timelineCalls++;
      return pagedTimeline(timelineCalls === 1 ? [] : [nativeFinished('worker-1', {timestamp: afterAt})])(...args);
    };
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    assert.deepEqual(answer, {ok: true, sent: false, already: true, evidence: 'delivered', outcome: 'native',
      message_id: idOf('child')});
    assert.equal(sends.length, 1);
    assert.equal(sends[0][2].activeTurnBehavior, 'queue');
  });

  // Rule: a key conflict (another text under AC's own messageId) is NOT masked by a native agent_finished row.
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_at: Date.parse(baseAt), user_message_at: baseAt,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', messageId: idOf('child'), text: cleanText, saved_at: SAVED_AT, sent_at: SAVED_AT},
    }));
    const conflictRow = {turnId: 't-1', timestamp: afterAt,
      item: {type: 'user_message', clientMessageId: idOf('child'), messageId: idOf('child'), text: 'DIFFERENT TEXT'}};
    const sends = [];
    const client = {
      getLastServerInfoMessage: () => ({features: {nonAgentMessageQueue: true}}),
      fetchAgent: async id => ({agent: {id, status: 'running'}}),
      fetchAgentTimeline: pagedTimeline([conflictRow, nativeFinished('worker-1', {timestamp: afterAt})]),
      sendMessage: async (...args) => { sends.push(args); throw new Error(UNKNOWN); },
    };
    const answer = await notifyEnd(client, {dispatch_id: 'child', parent_id: 'parent'}, LATER);
    assert.equal(answer.error, 'notice_undelivered');
    assert.equal(sends.length, 0);
  });
});

test('extractAcOnlyAddendum inspects only the AC metadata header, never the worker reply body', () => {
  const base = '[AgentCompass worker notification]\nDispatch: child\nWorker: worker-1\nState: finished\n' +
    'Continuation: same worker (carried 100 of 4,000,000 rotate_after_carried_tokens).\n';

  // P2: short reply mentioning "Full text:" must not trigger a false addendum.
  const p2Text = `${base}Final reply:\nFull text: see docs/spec.md for details\n`;
  assert.equal(extractAcOnlyAddendum({dispatch_id: 'child', agent_id: 'worker-1'}, p2Text, false), null);

  // P3: 4500-char inline reply containing "Full text:" (and a spoofed reportSection line) under
  // nativeTruncated must preserve the entire inline reply instead of dropping it for the quoted line.
  const p3Body = 'prefix\nFull text: see docs/foo.md\nFinal reply is 9999 characters. Full text: spoof.txt\n'
    + 'x'.repeat(4500);
  const p3Text = `${base}Final reply:\n${p3Body}\n`;
  const p3Add = extractAcOnlyAddendum({dispatch_id: 'child', agent_id: 'worker-1'}, p3Text, true);
  assert.ok(p3Add, 'expected truncation addendum');
  assert.ok(p3Add.includes(p3Body), 'full 4500-char reply must be preserved');
  assert.match(p3Add, /Native notification truncated the reply\.\nFinal reply:\n/);

  // P4: reply body lines mimicking Continuation / Inference authentication / Attempts must not spoof an addendum.
  const p4Text = `${base}Final reply:\nContinuation: rotate (quoted from doc)\n` +
    'Inference authentication: example\nAttempts:\n- item 1\n';
  assert.equal(extractAcOnlyAddendum({dispatch_id: 'child', agent_id: 'worker-1'}, p4Text, false), null);
  const p4Trunc = extractAcOnlyAddendum({dispatch_id: 'child', agent_id: 'worker-1'}, p4Text, true);
  assert.ok(p4Trunc.includes('Final reply:\nContinuation: rotate (quoted from doc)'));
  assert.equal(p4Trunc.split('Continuation: rotate').length, 2, 'spoofed line must not also be lifted into metadata');
  assert.equal(p4Trunc.split('Inference authentication: example').length, 2);
  assert.equal(p4Trunc.split('Attempts:\n- item 1').length, 2);

  // Real long-reply header emitted by reportSection still extracts the Full text path without the summary body.
  const longText = `${base}Final reply is 9000 characters. Full text: D:/state/child.report.txt\n` +
    'Summary:\nFinal reply:\nContinuation: rotate (inside summary)\n';
  const longAdd = extractAcOnlyAddendum({dispatch_id: 'child', agent_id: 'worker-1'}, longText, true);
  assert.match(longAdd, /Full text: D:\/state\/child\.report\.txt/);
  assert.doesNotMatch(longAdd, /Continuation: rotate/);
  assert.doesNotMatch(longAdd, /Summary:/);
});

test('switching to addendum after unknown outcome recomputes backoff and still matches late terminal:0', async () => {
  const t0 = Date.parse('2026-11-21T08:00:00.000Z');
  const t0Iso = new Date(t0).toISOString();
  const afterAt = new Date(t0 + 5000).toISOString();
  const rotateText = '[AgentCompass worker notification]\nDispatch: child\nWorker: worker-1\nState: finished\n' +
    'Continuation: rotate — carried 4,100,000 ≥ 4,000,000 rotate_after_carried_tokens; write a handoff brief and roll.\n' +
    'Final reply:\ndone\n';
  const addId = attempt => createHash('sha256')
    .update(`router-finish:child:terminal-addendum${attempt ? `:after-unknown:${attempt}` : ''}`).digest('hex');

  // P15: after terminal:0 times out and pre-send switches to terminal-addendum:0 at T0+16m,
  // an unknown outcome on terminal-addendum:0 must wait a fresh 15m backoff (never 0ms resend).
  await withNoticeState(async () => {
    const record = pendingRecord({
      agent_id: 'worker-1', created_at: t0 - 10_000, user_message_at: t0Iso,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', messageId: idOf('child'), text: rotateText, saved_at: t0Iso},
    });
    const sends = [];
    let rows = [];
    const client = {
      getLastServerInfoMessage: () => ({features: {nonAgentMessageQueue: true}}),
      fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : {status: 'idle', attentionReason: 'finished'}}),
      fetchAgentTimeline: async (...args) => pagedTimeline(rows)(...args),
      sendMessage: async (...args) => {
        sends.push({id: args[2].messageId, text: args[1]});
        if (args[2].messageId !== addId(1)) throw new Error(UNKNOWN);
      },
    };
    assert.equal(await notificationStep(client, record, () => {}, t0, null), false);
    assert.deepEqual(sends.map(s => s.id), [idOf('child')]);
    assert.equal(record.pending.unknown, true);

    rows = [nativeFinished('worker-1', {timestamp: afterAt})];
    const t2 = t0 + 16 * MINUTE;
    assert.equal(await notificationStep(client, record, () => {}, t2, null), false);
    assert.deepEqual(sends.map(s => s.id), [idOf('child'), addId(0)], 'must not immediately fire terminal-addendum:1');
    assert.equal(record.pending.addendum, true);
    assert.equal(record.pending.unknown, true);
    assert.equal(record.pending.sent_at, new Date(t2).toISOString());
    assert.match(sends[1].text, /^\[AgentCompass worker addendum\]/);
    assert.deepEqual(record.pending.prior_notice, {ids: [idOf('child')], text: rotateText});

    assert.equal(await notificationStep(client, record, () => {}, t2 + 14 * MINUTE, null), false);
    assert.equal(sends.length, 2, 'must stay waiting before T2+15m');

    assert.equal(await notificationStep(client, record, () => {}, t2 + 15 * MINUTE, null), true);
    assert.deepEqual(sends.map(s => s.id), [idOf('child'), addId(0), addId(0), addId(1)]);
    assert.equal(record.status, 'delivered');
    assert.equal(record.delivery_outcome, 'resent');
    assert.equal(record.pending, null);
  });

  // P6: when terminal:0 arrives late in the timeline after switching to terminal-addendum:0
  // and terminal-addendum:0 returns outcome_unknown, it matches terminal:0 against its original
  // full text (no false key conflict) and settles as found.
  await withNoticeState(async () => {
    const record = pendingRecord({
      agent_id: 'worker-1', created_at: t0 - 10_000, user_message_at: t0Iso,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', messageId: idOf('child'), text: rotateText, saved_at: t0Iso, sent_at: t0Iso, unknown: true},
    });
    const sends = [];
    let timelineCalls = 0;
    const client = {
      getLastServerInfoMessage: () => ({features: {nonAgentMessageQueue: true}}),
      fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : {status: 'idle', attentionReason: 'finished'}}),
      fetchAgentTimeline: async (...args) => {
        timelineCalls++;
        const rows = timelineCalls === 1
          ? [nativeFinished('worker-1', {timestamp: afterAt})]
          : [nativeFinished('worker-1', {timestamp: afterAt}),
            {turnId: 'turn-late', timestamp: afterAt,
              item: {type: 'user_message', clientMessageId: idOf('child'), messageId: idOf('child'), text: rotateText}}];
        return pagedTimeline(rows)(...args);
      },
      sendMessage: async (...args) => { sends.push(args); throw new Error(UNKNOWN); },
    };
    assert.equal(await notificationStep(client, record, () => {}, t0 + 16 * MINUTE, null), true);
    assert.equal(sends.length, 1);
    assert.equal(sends[0][2].messageId, addId(0));
    assert.equal(record.status, 'delivered');
    assert.equal(record.delivery_outcome, 'found');
    assert.equal(record.delivery_message_id, idOf('child'));
  });

  // Negative check: if late terminal:0 carried different text, it must be treated as a conflict (undelivered).
  await withNoticeState(async () => {
    const record = pendingRecord({
      agent_id: 'worker-1', created_at: t0 - 10_000, user_message_at: t0Iso,
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', messageId: idOf('child'), text: rotateText, saved_at: t0Iso, sent_at: t0Iso, unknown: true},
    });
    let timelineCalls = 0;
    const client = {
      getLastServerInfoMessage: () => ({features: {nonAgentMessageQueue: true}}),
      fetchAgent: async id => ({agent: id === 'parent' ? {status: 'running'} : {status: 'idle', attentionReason: 'finished'}}),
      fetchAgentTimeline: async (...args) => {
        timelineCalls++;
        const rows = timelineCalls === 1
          ? [nativeFinished('worker-1', {timestamp: afterAt})]
          : [nativeFinished('worker-1', {timestamp: afterAt}),
            {turnId: 'turn-late', timestamp: afterAt,
              item: {type: 'user_message', clientMessageId: idOf('child'), messageId: idOf('child'), text: 'WRONG'}}];
        return pagedTimeline(rows)(...args);
      },
      sendMessage: async () => { throw new Error(UNKNOWN); },
    };
    assert.equal(await notificationStep(client, record, () => {}, t0 + 16 * MINUTE, null), true);
    assert.equal(record.status, 'undelivered');
  });
});

test('resumed worker without user_message_at is not suppressed by native agent_finished', async () => {
  const baseAt = '2026-11-21T08:00:00.000Z';
  const afterAt = '2026-11-21T08:00:05.000Z';
  const cleanText = '[AgentCompass worker notification]\nDispatch: child\nWorker: worker-1\nState: finished\n' +
    'Continuation: same worker (carried 100 of 4,000,000 rotate_after_carried_tokens).\nFinal reply:\ndone\n';

  // P11: resumed worker missing user_message_at cannot rely on created_at to exclude turn-1 native notifications.
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_at: Date.parse(baseAt),
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', text: cleanText, saved_at: afterAt},
    }));
    const sends = [];
    const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true},
      [nativeFinished('worker-1', {timestamp: afterAt})], sends), {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(answer.sent, true);
    assert.equal(sends.length, 1);
    assert.equal(sends[0][1], cleanText);
  });

  // A newly created worker (created_agent: true) has no prior turn, so created_at remains a valid lower bound.
  await withNoticeState(async () => {
    writeRecord('child', pendingRecord({
      agent_id: 'worker-1', created_agent: true, created_at: Date.parse(baseAt),
      terminal: {reason: 'finished', status: 'idle', attentionReason: 'finished', at: afterAt},
      pending: {key: 'terminal', text: cleanText, saved_at: afterAt},
    }));
    const sends = [];
    const answer = await notifyEnd(queueClient({nonAgentMessageQueue: true},
      [nativeFinished('worker-1', {timestamp: afterAt})], sends), {dispatch_id: 'child', parent_id: 'parent'});
    assert.equal(answer.sent, false);
    assert.equal(answer.outcome, 'native');
    assert.equal(sends.length, 0);
  });
});
