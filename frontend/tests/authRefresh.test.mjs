import assert from 'node:assert/strict';
import path from 'node:path';
import os from 'node:os';
import { createRequire } from 'node:module';
import esbuild from 'esbuild';

const require = createRequire(import.meta.url);

// Minimal browser globals before importing authStore / api
const storageMap = new Map();
globalThis.localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
  clear: () => storageMap.clear(),
};

const lockCalls = [];
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  value: {
    locks: {
      request: async (name, optsOrCb, maybeCb) => {
        const cb = typeof optsOrCb === 'function' ? optsOrCb : maybeCb;
        lockCalls.push(name);
        return await cb();
      },
    },
  },
});

const tmpOut = path.join(os.tmpdir(), 'astra_auth_test_bundle.cjs');
esbuild.buildSync({
  stdin: {
    contents: `
      import axios from 'axios';
      import { useAuthStore, refreshSessionSingleFlight } from './src/store/authStore.ts';
      import { api } from './src/services/api.ts';
      export { axios, useAuthStore, refreshSessionSingleFlight, api };
    `,
    resolveDir: path.resolve('src/store', '..', '..'),
    loader: 'ts',
  },
  bundle: true,
  format: 'cjs',
  platform: 'node',
  define: {
    'import.meta.env': JSON.stringify({ VITE_API_BASE_URL: 'http://localhost:8000' }),
    'import.meta.env.VITE_API_BASE_URL': JSON.stringify('http://localhost:8000'),
  },
  outfile: tmpOut,
});

const mod = require(tmpOut);
const { axios, useAuthStore, api } = mod;

const userSample = {
  id: '00000000-0000-0000-0000-000000000001',
  email: 'u@example.com',
  full_name: 'Test User',
  role: 'DEVELOPER',
  is_active: true,
  created_at: '2026-01-01T00:00:00Z',
};

// Test 1: Two concurrent bootstrapSession() calls make exactly ONE /auth/refresh request and acquire astra-refresh lock
let refreshCount = 0;
axios.post = async (url) => {
  if (url.endsWith('/api/v1/auth/refresh')) {
    refreshCount += 1;
    await new Promise((r) => setTimeout(r, 25));
    return { data: { access_token: 'fresh_tok_1', user: userSample } };
  }
  throw new Error(`Unexpected post: ${url}`);
};

useAuthStore.setState({ user: null, token: null, isSessionExpired: false, isAuthInitializing: true });
await Promise.all([
  useAuthStore.getState().bootstrapSession(),
  useAuthStore.getState().bootstrapSession(),
]);
assert.equal(refreshCount, 1, `Expected 1 refresh call for concurrent bootstrap, got ${refreshCount}`);
assert.deepEqual(lockCalls, ['astra-refresh'], 'Expected navigator.locks.request("astra-refresh")');
assert.equal(useAuthStore.getState().token, 'fresh_tok_1');

// Test 2: 401 -> refresh -> retry cannot loop when retried request ALSO returns 401; expires once
refreshCount = 0;
let expireNotifications = 0;
const origExpire = useAuthStore.getState().expireSessionOnce;
useAuthStore.setState({
  user: userSample,
  token: 'stale_tok',
  isSessionExpired: false,
  expireSessionOnce: () => {
    const before = useAuthStore.getState().isSessionExpired;
    origExpire();
    if (!before && useAuthStore.getState().isSessionExpired) {
      expireNotifications += 1;
    }
  },
});

axios.post = async (url) => {
  if (url.endsWith('/api/v1/auth/refresh')) {
    refreshCount += 1;
    return { data: { access_token: 'still_rejected_tok', user: userSample } };
  }
  throw new Error(`Unexpected post: ${url}`);
};

let apiCalls = 0;
api.defaults.adapter = async (config) => {
  apiCalls += 1;
  return Promise.reject({
    config,
    response: { status: 401, data: { detail: 'Unauthorized' } },
  });
};

await assert.rejects(() => api.get('/projects'));
assert.equal(refreshCount, 1, `Expected 1 refresh attempt (no loop), got ${refreshCount}`);
assert.equal(apiCalls, 2, `Expected initial request + 1 retry max, got ${apiCalls}`);
assert.equal(useAuthStore.getState().isSessionExpired, true);
assert.equal(useAuthStore.getState().token, null);
assert.equal(expireNotifications, 1, `Expected single logout/expire transition, got ${expireNotifications}`);

// Test 3: Failed /auth/refresh across concurrent 401 requests logs out ONCE and triggers 1 refresh
refreshCount = 0;
expireNotifications = 0;
apiCalls = 0;
useAuthStore.setState({ user: userSample, token: 'stale_tok_2', isSessionExpired: false });

axios.post = async (url) => {
  if (url.endsWith('/api/v1/auth/refresh')) {
    refreshCount += 1;
    await new Promise((r) => setTimeout(r, 20));
    throw { response: { status: 401 } };
  }
  throw new Error(`Unexpected post: ${url}`);
};

const results = await Promise.allSettled([api.get('/projects/1'), api.get('/projects/2')]);
assert.equal(results.every((r) => r.status === 'rejected'), true);
assert.equal(refreshCount, 1, `Expected single /auth/refresh for concurrent 401s, got ${refreshCount}`);
assert.equal(apiCalls, 2, `Expected no retry after failed refresh, got ${apiCalls}`);
assert.equal(expireNotifications, 1, `Expected failed refresh to expire session once, got ${expireNotifications}`);
assert.equal(useAuthStore.getState().token, null);
assert.equal(useAuthStore.getState().isSessionExpired, true);

console.log('ALL_AUTH_SINGLE_FLIGHT_TESTS_PASSED');
