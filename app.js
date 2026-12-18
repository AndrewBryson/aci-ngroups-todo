import express from 'express';
import { timingSafeEqual } from 'node:crypto';
import { hostname } from 'node:os';
import { fileURLToPath } from 'node:url';

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const equal = (a, b) => a.length === b.length && timingSafeEqual(a, b);

export function createApp(store, { username, password, instance = hostname(), lifecycle = { draining: false } }) {
  if (!username || !password) throw new Error('Demo authentication must be configured');
  const expected = Buffer.from(`Basic ${Buffer.from(`${username}:${password}`).toString('base64')}`);
  const app = express();
  app.disable('x-powered-by');
  app.use((req, res, next) => {
    res.set({
      'X-Instance-Id': instance,
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'Content-Security-Policy': "default-src 'self'; style-src 'self'; frame-ancestors 'none'",
      'Strict-Transport-Security': 'max-age=86400'
    });
    // While draining, ask keep-alive clients to reconnect so the load balancer moves them.
    if (lifecycle.draining) res.set('Connection', 'close');
    next();
  });
  app.get('/healthz', async (req, res) => {
    if (lifecycle.draining) return res.status(503).json({ status: 'draining', instance });
    try {
      await store.health();
      res.json({ status: 'ok', database: 'ok', instance });
    } catch (error) {
      console.error('Database health check failed:', error.message);
      res.status(503).json({ status: 'unhealthy' });
    }
  });
  app.use((req, res, next) => {
    if (!equal(Buffer.from(req.headers.authorization || ''), expected)) {
      return res.set('WWW-Authenticate', 'Basic realm="ACI Todo Demo"')
        .status(401).json({ error: 'Authentication required' });
    }
    if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method) &&
        (!req.is('application/json') || (req.headers.origin && req.headers.origin !== `https://${req.headers.host}`))) {
      return res.status(403).json({ error: 'Same-origin JSON requests required' });
    }
    next();
  });
  app.use(express.json({ limit: '4kb' }));
  app.param('id', (req, res, next, id) => {
    if (!uuid.test(id)) return res.status(400).json({ error: 'Invalid todo id' });
    next();
  });
  app.get('/api/todos', async (req, res) => res.json(await store.list()));
  app.get('/api/todos/:id', async (req, res) => {
    const todo = await store.get(req.params.id);
    if (!todo) return res.status(404).json({ error: 'Todo not found' });
    res.json(todo);
  });
  const validateTodo = (req, res, next) => {
    const { title, completed } = req.body || {};
    if (typeof title !== 'string' || !title.trim() || title.trim().length > 200 ||
        typeof completed !== 'boolean') {
      return res.status(400).json({ error: 'title (1-200 characters) and boolean completed are required' });
    }
    req.body = { title: title.trim(), completed };
    next();
  };
  app.post('/api/todos', validateTodo, async (req, res) => {
    const todo = await store.create(req.body);
    res.status(201).location(`/api/todos/${todo.id}`).json(todo);
  });
  app.put('/api/todos/:id', validateTodo, async (req, res) => {
    const todo = await store.update(req.params.id, req.body);
    if (!todo) return res.status(404).json({ error: 'Todo not found' });
    res.json(todo);
  });
  app.delete('/api/todos/:id', async (req, res) => {
    if (!await store.remove(req.params.id)) return res.status(404).json({ error: 'Todo not found' });
    res.status(204).end();
  });
  app.use(express.static(fileURLToPath(new URL('./public', import.meta.url))));
  app.use((req, res) => res.status(404).json({ error: 'Not found' }));
  app.use((error, req, res, next) => {
    if (error.type === 'entity.parse.failed' || error.type === 'entity.too.large') {
      return res.status(error.status).json({ error: 'Invalid JSON request body' });
    }
    console.error('Request failed:', error.message);
    res.status(503).json({ error: 'Database operation failed; please retry' });
  });
  return app;
}
