import { test } from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { createApp } from '../app.js';
import { createLifecycle, gracefulShutdown, shutdownSettings } from '../lifecycle.js';

async function fixture(t, overrides = {}) {
  const rows = new Map();
  const store = {
    health: async () => {},
    list: async () => [...rows.values()],
    get: async id => rows.get(id),
    create: async todo => { const row = { id: randomUUID(), ...todo }; rows.set(row.id, row); return row; },
    update: async (id, todo) => { if (!rows.has(id)) return undefined; const row = { id, ...todo }; rows.set(id, row); return row; },
    remove: async id => rows.delete(id),
    ...overrides
  };
  const server = createApp(store, { username: 'test', password: 'pass', instance: 'test-instance' }).listen(0);
  await new Promise(resolve => server.once('listening', resolve));
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }));
  const url = `http://127.0.0.1:${server.address().port}`;
  const headers = { Authorization: `Basic ${Buffer.from('test:pass').toString('base64')}`, 'Content-Type': 'application/json' };
  return (path, method = 'GET', body, extraHeaders = {}) => fetch(url + path, {
    method, headers: { ...headers, ...extraHeaders },
    body: body === undefined ? undefined : JSON.stringify(body)
  });
}

test('CRUD persists updates and deletes; requests carry instance identity', async t => {
  const request = await fixture(t);
  let response = await request('/api/todos', 'POST', { title: '  task  ', completed: false });
  assert.equal(response.status, 201);
  assert.equal(response.headers.get('x-instance-id'), 'test-instance');
  const todo = await response.json();
  assert.equal(todo.title, 'task');
  response = await request(`/api/todos/${todo.id}`, 'PUT', { title: 'updated', completed: true });
  assert.equal((await response.json()).completed, true);
  assert.equal((await (await request(`/api/todos/${todo.id}`)).json()).title, 'updated');
  assert.equal((await (await request('/api/todos')).json()).length, 1);
  assert.equal((await request(`/api/todos/${todo.id}`, 'DELETE', {})).status, 204);
  assert.equal((await request(`/api/todos/${todo.id}`)).status, 404);
});

test('auth, validation and cross-origin checks reject unsafe writes', async t => {
  const request = await fixture(t);
  assert.equal((await request('/api/todos', 'GET', undefined, { Authorization: '' })).status, 401);
  for (const body of [{ title: '', completed: false }, { title: 'a', completed: 'false' }, { title: 'x'.repeat(201), completed: false }]) {
    assert.equal((await request('/api/todos', 'POST', body)).status, 400);
  }
  assert.equal((await request('/api/todos/not-a-uuid')).status, 400);
  assert.equal((await request('/api/todos', 'POST', { title: 'x', completed: false }, { Origin: 'https://evil.example' })).status, 403);
  assert.equal((await request(`/api/todos/${randomUUID()}`, 'PUT', { title: 'x', completed: true })).status, 404);
});

test('SQL outages are explicit and do not leak internal error details', async t => {
  const fail = async () => { throw new Error('private database details'); };
  const request = await fixture(t, { health: fail, list: fail });
  assert.equal((await request('/healthz')).status, 503);
  const response = await request('/api/todos');
  assert.equal(response.status, 503);
  assert.doesNotMatch(await response.text(), /private database details/);
});

test('graceful shutdown fails health, serves during drain, finishes in-flight work, then exits', async () => {
  let release;
  let closed = false;
  const slow = new Promise(resolve => { release = resolve; });
  const store = { health: async () => {}, list: async () => { await slow; return []; }, close: async () => { closed = true; } };
  const lifecycle = createLifecycle();
  const server = createApp(store, { username: 'test', password: 'pass', lifecycle }).listen(0);
  await new Promise(resolve => server.once('listening', resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  const headers = { Authorization: `Basic ${Buffer.from('test:pass').toString('base64')}` };
  const inFlight = fetch(`${url}/api/todos`, { headers });
  await new Promise(resolve => setTimeout(resolve, 50));

  let drained;
  const draining = new Promise(resolve => { drained = resolve; });
  const exits = [];
  const done = gracefulShutdown({
    server, store, lifecycle, drainMs: 0, timeoutMs: 5000, log: () => {},
    exit: code => exits.push(code), sleep: () => draining
  });
  assert.equal(gracefulShutdown({ server, store, lifecycle }), done, 'repeated signals are ignored');

  const health = await fetch(`${url}/healthz`);
  assert.equal(health.status, 503);
  assert.equal(health.headers.get('connection'), 'close');
  assert.equal((await fetch(`${url}/index.html`, { headers })).status, 200, 'new requests still served while draining');

  drained();
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.deepEqual(exits, [], 'waits for in-flight requests');
  release();
  assert.equal((await inFlight).status, 200);
  await done;
  assert.equal(closed, true);
  assert.deepEqual(exits, [0]);
});

test('shutdown settings are validated', () => {
  assert.deepEqual(shutdownSettings({}), { drainMs: 15000, timeoutMs: 30000 });
  assert.throws(() => shutdownSettings({ SHUTDOWN_DRAIN_SECONDS: '-1' }), /SHUTDOWN_DRAIN_SECONDS/);
});
