import assert from 'node:assert/strict';
import { Readable } from 'node:stream';
import { test } from 'node:test';
import { vercelInventorySource, verifyObjectCopy } from '../owner/copy-storage.js';
import { privateStorage } from '../owner/storage.js';
import { workspaceHandler } from '../owner/routes.js';
import { sha256, snapshotPath } from '../lib/inventory-service.js';

test('direct company URLs enforce the buyer workspace and preserve the old URL', async () => {
  const prefix = 'direct-buyers/inventory/';
  const buyer = 'a'.repeat(32);
  const key = 'cg_read_' + 'b'.repeat(43);
  const keyHash = sha256(key);
  const snapshot = { natural: [{ StockId: 'S1' }], lab_grown: [] };
  const control = { enabled: true, client_id: buyer, key_hash: keyHash, revision: 1,
    sha256: sha256(JSON.stringify(snapshot)), records: 1, published_at: new Date().toISOString() };
  control.snapshot = snapshotPath(control);
  const stored = new Map([
    [prefix + 'keys/' + keyHash + '.json', { client_id: buyer }],
    [prefix + 'control/' + buyer + '.json', control],
  ]);
  let reads = 0;
  const handle = workspaceHandler({
    auth: {},
    pool: { async query(_sql, [slug, id, hash]) {
      return { rows: slug === 'acme-gems' && id === buyer && hash === keyHash ? [{ id: 'acme' }] : [] };
    } },
    storage: {
      async json(path) { return stored.has(path) ? { value: stored.get(path) } : null; },
      async putJson(path, data) { stored.set(path, data); },
      async stream(path) {
        assert.equal(path, 'direct-buyers/' + control.snapshot);
        reads++;
        return Response.json(snapshot).body;
      },
    },
    env: {
      LEGACY_BRIDGE_TOKEN: 'fixture-token',
      WORKSPACE_DIRECT_BUYER_IDS: 'acme,yash',
      WORKSPACE_DIRECT_BUYER_ORIGIN: 'https://dax.example.test',
    },
  });
  const request = (path, options = {}) => handle(new Request('https://dax.example.test' + path, {
    headers: { 'x-api-key': key, 'Content-Type': 'application/json' }, ...options,
  }));
  assert.equal((await request('/yash/v1/inventory')).status, 401);
  assert.equal((await request('/yash/v1/feedback', { method: 'POST', body: '{"success_count":1}' })).status, 401);
  assert.equal(reads, 0);
  const result = await request('/acme-gems/v1/inventory');
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), snapshot);
  assert.equal((await request('/api/v1/inventory')).status, 200);
});

test('legacy private inventory is copied and verified across all source pages', async () => {
  const fixtures = new Map([
    ['inventory/control/buyer.json', Buffer.from('{"enabled":true}')],
    ['inventory/snapshots/buyer/revision.json', Buffer.from('{"natural":[{"Stock #":"3791"}],"lab_grown":[]}')],
  ]);
  const paths = [...fixtures.keys()];
  const source = vercelInventorySource('store_fixture', 'test-token', {
    async list({ storeId, token, prefix, cursor }) {
      assert.equal(storeId, 'store_fixture');
      assert.equal(token, 'test-token');
      assert.equal(prefix, 'inventory/');
      return cursor === 'page-2' ? { blobs: [{ pathname: paths[1] }], hasMore: false } :
        { blobs: [{ pathname: paths[0] }], hasMore: true, cursor: 'page-2' };
    },
    async get(path, { access, useCache }) {
      assert.equal(access, 'private');
      assert.equal(useCache, false);
      return { blob: { contentType: 'application/json' }, stream: Readable.toWeb(Readable.from([fixtures.get(path)])) };
    },
  });
  const copied = new Map([[paths[0], Buffer.from('different')], ['private-releases/keep', Buffer.from('installer')]]);
  const target = {
    async read(path) { return copied.has(path) ? Readable.from([copied.get(path)]) : null; },
    async write(path, body, size, contentType) {
      assert.equal(contentType, 'application/json');
      const chunks = [];
      for await (const chunk of body) chunks.push(chunk);
      const value = Buffer.concat(chunks);
      assert.equal(value.length, size);
      copied.set(path, value);
    },
  };
  await assert.rejects(verifyObjectCopy(source, target), /different checksum/);
  assert.equal(copied.get(paths[0]).toString(), 'different');
  assert.equal(await verifyObjectCopy(source, target, true), 2);
  assert.equal(await verifyObjectCopy(source, target), 2);
  assert.deepEqual(copied.get(paths[0]), fixtures.get(paths[0]));
  assert.deepEqual(copied.get(paths[1]), fixtures.get(paths[1]));
  assert.equal(copied.get('private-releases/keep').toString(), 'installer');
});

test('a portable snapshot upload grant signs its create-only precondition', async () => {
  const storage = privateStorage({
    WORKSPACE_S3_BUCKET: 'inventory-fixture',
    WORKSPACE_S3_ENDPOINT: 'https://storage.example.test',
    WORKSPACE_S3_ACCESS_KEY: 'fixture-access',
    WORKSPACE_S3_SECRET_KEY: 'fixture-secret',
  });
  const grant = new URL(await storage.authorize('inventory/snapshot.json', 24));
  assert.equal(grant.searchParams.get('X-Amz-Expires'), '300');
  assert(grant.searchParams.get('X-Amz-SignedHeaders').split(';').includes('if-none-match'));
  const stagingGrant = new URL(await storage.authorize('workspace-uploads/test.csv', 24, { createOnly: false }));
  assert.deepEqual(stagingGrant.searchParams.get('X-Amz-SignedHeaders').split(';'), ['content-length', 'content-type', 'host']);
});
