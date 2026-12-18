// Graceful shutdown for scale-in: fail health probes so the load balancer stops
// routing new connections, keep serving during the drain delay while asking
// keep-alive clients to reconnect elsewhere, then stop listening, let in-flight
// requests finish and close the SQL pool before exiting.
export function createLifecycle() {
  return { draining: false };
}

export function shutdownSettings(env = process.env) {
  const seconds = (name, fallback) => {
    const value = Number(env[name] ?? fallback);
    if (!Number.isFinite(value) || value < 0) throw new Error(`${name} must be a non-negative number`);
    return value * 1000;
  };
  return { drainMs: seconds('SHUTDOWN_DRAIN_SECONDS', 15), timeoutMs: seconds('SHUTDOWN_TIMEOUT_SECONDS', 30) };
}

export function gracefulShutdown({ server, store, lifecycle, drainMs, timeoutMs, signal = 'SIGTERM',
  log = console.log, exit = code => process.exit(code), sleep = ms => new Promise(r => setTimeout(r, ms)) }) {
  if (lifecycle.shutdown) return lifecycle.shutdown;
  lifecycle.draining = true;
  const started = Date.now();
  log(`${signal} received; draining for ${drainMs} ms before closing (timeout ${timeoutMs} ms)`);
  const force = setTimeout(() => {
    log('Graceful shutdown timed out; forcing exit');
    server.closeAllConnections?.();
    exit(1);
  }, timeoutMs);
  force.unref?.();
  lifecycle.shutdown = (async () => {
    await sleep(drainMs);
    await new Promise(resolve => {
      server.close(resolve);
      server.closeIdleConnections?.();
    });
    try {
      await store?.close();
    } catch (error) {
      log(`SQL pool close failed: ${error.message}`);
    }
    clearTimeout(force);
    log(`Graceful shutdown complete after ${Date.now() - started} ms`);
    exit(0);
  })();
  return lifecycle.shutdown;
}
