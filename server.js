import https from 'node:https';
import { createApp } from './app.js';
import { connectStore } from './db.js';
import { createLifecycle, gracefulShutdown, shutdownSettings } from './lifecycle.js';

for (const name of ['SQL_SERVER', 'SQL_DATABASE', 'AZURE_CLIENT_ID', 'DEMO_USER', 'DEMO_PASSWORD', 'TLS_CERT', 'TLS_KEY']) {
  if (!process.env[name]) throw new Error(`Missing ${name}`);
}
const settings = shutdownSettings();
const lifecycle = createLifecycle();
const store = await connectStore();
const app = createApp(store, { username: process.env.DEMO_USER, password: process.env.DEMO_PASSWORD, lifecycle });
const server = https.createServer({
  cert: Buffer.from(process.env.TLS_CERT, 'base64'),
  key: Buffer.from(process.env.TLS_KEY, 'base64'),
  minVersion: 'TLSv1.2'
}, app).listen(8443, '0.0.0.0', () => console.log('HTTPS todo server listening on 8443'));
server.requestTimeout = 20000;
for (const signal of ['SIGTERM', 'SIGINT']) {
  process.on(signal, () => gracefulShutdown({ server, store, lifecycle, signal, ...settings }));
}
