// Live acceptance for the `ipfs-reference` Compose profile (verified IPFS
// playback from the instance's own node): the one thing the unit suites and
// `config -q` cannot say, which is that a real video really gets enrolled and
// really reads back, block by block, through the public /ipfs/* route.
//
// What it walks, against a stack started with IPFS_REFERENCE_ENABLED=true and
// IPFS_VERIFIED_PLAYBACK=true:
//   owner claim (or login) -> channel -> resumable upload of an ffmpeg fixture
//   -> transcode to `published` -> hold-back set to 0 days -> the enroller pins
//   it -> the playback session carries ipfs_verified -> EVERY block of the tree
//   is fetched as a raw block from <edge>/ipfs/<cid>, its SHA-256 is compared
//   with the digest inside its own CID, the UnixFS files are reassembled and
//   compared byte for byte with the authoritative HLS route -> the gateway's
//   refusals are probed -> the video goes private -> the enroller withdraws it
//   and the root block is gone from the route.
//
// WHAT IT DOES NOT PROVE — do not over-read a pass:
//   * No browser and no player. It checks the bytes a hash-checking client
//     would accept; it does not run vidra-user's hls.js loader, so it says
//     nothing about first-frame time, seeking or the fallback in the player.
//   * One small video. Nothing about the daily budget, the viewer throughput
//     limit, a long video's sharded directory or a large catalogue.
//   * The hold-back is set to 0 here so the test finishes; the shipped default
//     is 7 days and this run says nothing about that clock.
//   * No swarm: the profile's node has none, so nothing here is about other
//     IPFS peers.
//
// Inputs, all from the environment:
//   VIDRA_BASE_URL     origin of the api          (e.g. http://127.0.0.1:8080)
//   VIDRA_EDGE_URL     origin Caddy serves        (e.g. http://127.0.0.1)
//   VIDRA_SETUP_TOKEN  the one-time owner-claim token from the api boot log,
//                      OR VIDRA_LOGIN_IDENTIFIER + VIDRA_LOGIN_PASSWORD of an
//                      existing admin
//   argv[2] | VIDRA_FIXTURE  path to an mp4 fixture (see stack-e2e.yml for the
//                      ffmpeg command that mints one)
//   VIDRA_ENROL_DEADLINE_SECONDS  optional, default 900: how long to wait for
//                      the enroller, whose pass interval defaults to 5 minutes
import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';

const need = name => {
  const value = (process.env[name] ?? '').trim();
  assert.ok(value, `${name} must be set in the environment`);
  return value;
};
const trimSlash = url => url.replace(/\/+$/, '');
const baseURL = trimSlash(need('VIDRA_BASE_URL'));
const edgeURL = trimSlash(need('VIDRA_EDGE_URL'));
const fixture = readFileSync(process.argv[2] ?? need('VIDRA_FIXTURE'));
const enrolDeadlineMs = Number(process.env.VIDRA_ENROL_DEADLINE_SECONDS ?? 900) * 1000;

const started = Date.now();
const log = (...parts) => console.log(`[ipfs-reference ${((Date.now() - started) / 1000).toFixed(1)}s]`, ...parts);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// Every failure must be diagnosable from the output alone: method, URL, status
// and the start of the body.
const call = async (url, { method = 'GET', body, token, headers = {} } = {}) => {
  const init = { method, headers: { ...headers }, redirect: 'manual' };
  if (token) init.headers.Authorization = `Bearer ${token}`;
  if (Buffer.isBuffer(body)) {
    init.body = body;
    init.headers['Content-Type'] = 'application/octet-stream';
  } else if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(url, init);
  const bytes = Buffer.from(await response.arrayBuffer());
  let json = null;
  try { json = JSON.parse(bytes.toString('utf8')); } catch { /* not JSON */ }
  return { status: response.status, headers: response.headers, bytes, json, method, url };
};
const api = (path, options) => call(`${baseURL}${path}`, options);
const expectStatus = (result, wanted, what) => {
  const ok = [].concat(wanted).includes(result.status);
  assert.ok(ok, `${what}: ${result.method} ${result.url} answered ${result.status}, wanted ${wanted}. Body: ${result.bytes.toString('utf8').slice(0, 400)}`);
  return result;
};
const until = async (what, { deadlineMs, intervalMs = 3000 }, probe) => {
  const stop = Date.now() + deadlineMs;
  let last;
  for (;;) {
    last = await probe();
    if (last.done) return last;
    assert.ok(Date.now() < stop, `${what}: not reached within ${deadlineMs / 1000}s. Last observation: ${JSON.stringify(last)}`);
    await sleep(intervalMs);
  }
};

// ------------------------------------------------------- content addressing
// Just enough of multibase/CID/dag-pb/UnixFS to do what a verifying client
// does, with no dependency: decode a CID, check a block against it, and read a
// directory or file node's links.
const B32 = 'abcdefghijklmnopqrstuvwxyz234567';
const base32Decode = text => {
  const out = [];
  let bits = 0, value = 0;
  for (const ch of text) {
    const index = B32.indexOf(ch);
    assert.ok(index >= 0, `not base32: ${text}`);
    value = (value << 5) | index; bits += 5;
    if (bits >= 8) { bits -= 8; out.push((value >>> bits) & 0xff); }
  }
  return Buffer.from(out);
};
const base32Encode = bytes => {
  let out = '', bits = 0, value = 0;
  for (const byte of bytes) {
    value = (value << 8) | byte; bits += 8;
    while (bits >= 5) { bits -= 5; out += B32[(value >>> bits) & 31]; }
  }
  return bits ? out + B32[(value << (5 - bits)) & 31] : out;
};
const varint = (bytes, at) => {
  let value = 0n, shift = 0n, offset = at;
  for (;;) {
    assert.ok(offset < bytes.length, 'truncated varint');
    const byte = bytes[offset++];
    value |= BigInt(byte & 0x7f) << shift;
    if (!(byte & 0x80)) return [Number(value), offset];
    shift += 7n;
  }
};
const DAG_PB = 0x70, RAW = 0x55, SHA2_256 = 0x12;
const parseCID = bytes => {
  let at = 0, version, codec, hash, length;
  [version, at] = varint(bytes, at);
  [codec, at] = varint(bytes, at);
  [hash, at] = varint(bytes, at);
  [length, at] = varint(bytes, at);
  assert.equal(version, 1, 'the frozen add parameters are CID v1');
  assert.equal(hash, SHA2_256, 'the frozen add parameters hash with sha2-256');
  assert.equal(length, 32);
  assert.equal(bytes.length, at + 32, 'trailing bytes after the CID');
  return { codec, digest: bytes.subarray(at), text: `b${base32Encode(bytes)}` };
};
const cidFromText = text => {
  assert.ok(text.startsWith('b'), `expected a base32 CIDv1, got ${text}`);
  return parseCID(base32Decode(text.slice(1)));
};
// Protobuf, wire types 0 (varint) and 2 (length-delimited) only: all dag-pb
// and UnixFS use.
const fields = bytes => {
  const out = [];
  let at = 0;
  while (at < bytes.length) {
    let key, value;
    [key, at] = varint(bytes, at);
    if ((key & 7) === 0) { [value, at] = varint(bytes, at); } else {
      assert.equal(key & 7, 2, `unexpected protobuf wire type ${key & 7}`);
      let size;
      [size, at] = varint(bytes, at);
      value = bytes.subarray(at, at + size); at += size;
    }
    out.push([key >> 3, value]);
  }
  return out;
};
const UNIXFS_DIRECTORY = 1, UNIXFS_FILE = 2;
const decodeNode = bytes => {
  const node = { links: [], type: null };
  for (const [number, value] of fields(bytes)) {
    if (number === 2) {
      const link = { name: '' };
      for (const [n, v] of fields(value)) {
        if (n === 1) link.cid = parseCID(v);
        if (n === 2) link.name = v.toString('utf8');
      }
      node.links.push(link);
    } else if (number === 1) {
      node.type = fields(value).find(([n]) => n === 1)?.[1] ?? null;
    }
  }
  return node;
};

// One block, the way the browser's verifier asks for it: by CID alone, as a
// raw block, and believed only if its SHA-256 is the digest in the CID.
const blocks = { fetched: 0, bytes: 0, cids: [] };
const fetchBlock = async cid => {
  const result = expectStatus(await call(`${edgeURL}/ipfs/${cid.text}?format=raw`), 200, `raw block ${cid.text}`);
  assert.ok(createHash('sha256').update(result.bytes).digest().equals(cid.digest),
    `block ${cid.text} does not hash to its CID: the gateway served bytes a verifying client must refuse`);
  blocks.fetched += 1; blocks.bytes += result.bytes.length; blocks.cids.push(cid.text);
  return result;
};
// The whole tree under root: path -> file bytes, every block verified.
const readTree = async (cid, path, files) => {
  const block = await fetchBlock(cid);
  if (cid.codec === RAW) { files.set(path, block.bytes); return; }
  assert.equal(cid.codec, DAG_PB, `unexpected codec 0x${cid.codec.toString(16)} at ${path || '/'}`);
  const node = decodeNode(block.bytes);
  if (node.type === UNIXFS_DIRECTORY) {
    for (const link of node.links) await readTree(link.cid, path ? `${path}/${link.name}` : link.name, files);
    return;
  }
  // A file larger than one 1 MiB chunk: its links are its chunks, in order.
  assert.equal(node.type, UNIXFS_FILE, `unexpected UnixFS type ${node.type} at ${path}`);
  const parts = new Map();
  for (const [i, link] of node.links.entries()) await readTree(link.cid, String(i), parts);
  files.set(path, Buffer.concat(node.links.map((_, i) => parts.get(String(i)))));
};

// ------------------------------------------------------------------ account
const nonce = randomBytes(4).toString('hex');
let token;
if ((process.env.VIDRA_SETUP_TOKEN ?? '').trim()) {
  const owner = { username: `own${nonce}`, email: `own${nonce}@example.invalid`, password: `Pw-${randomBytes(12).toString('hex')}` };
  const claimed = expectStatus(
    await api('/api/v1/setup/claim-owner', { method: 'POST', body: { token: need('VIDRA_SETUP_TOKEN'), ...owner } }),
    [200, 201], 'owner claim').json;
  token = claimed.token;
  log(`owner claimed: ${owner.username}`);
} else {
  const login = expectStatus(
    await api('/api/v1/auth/login', { method: 'POST', body: { identifier: need('VIDRA_LOGIN_IDENTIFIER'), password: need('VIDRA_LOGIN_PASSWORD') } }),
    200, 'login').json;
  token = login.token;
  log('logged in as the existing admin');
}
assert.ok(token, 'no session token');

// The instance must say enrolment is on, or nothing below can happen and the
// wait for the enroller would time out with no explanation.
const instance = expectStatus(await api('/api/v1/instance'), 200, 'GET /instance').json;
assert.equal(instance.ipfs_playback?.reference_enrolment, true,
  `GET /instance does not report reference enrolment: ${JSON.stringify(instance.ipfs_playback)}. Is IPFS_VERIFIED_PLAYBACK=true set on the api?`);

// Hold-back 0: a video uploaded a minute ago is otherwise 7 days from eligible.
expectStatus(
  await api('/api/v1/admin/instance-settings', { method: 'PATCH', token, body: { ipfs_reference_holdback_days: 0 } }),
  200, 'set the hold-back to 0 days');
log('hold-back set to 0 days for this run');

// ------------------------------------------------- channel, upload, transcode
const handle = `ref${nonce}`;
expectStatus(await api('/api/v1/channels', { method: 'POST', token, body: { handle, display_name: `IPFS reference ${nonce}` } }), 201, 'create channel');
const draft = expectStatus(
  await api(`/api/v1/channels/${handle}/videos`, { method: 'POST', token, body: { title: `ipfs reference ${nonce}`, privacy: 'public' } }),
  201, 'create draft video').json;
const videoID = draft.id;
const session = expectStatus(
  await api(`/api/v1/videos/${videoID}/upload-session`, { method: 'POST', token, body: { size: fixture.length, filename: 'ipfs-reference.mp4' } }),
  201, 'open upload session').json;
for (let n = 0; n < session.total_chunks; n += 1) {
  const slice = fixture.subarray(n * session.chunk_size, Math.min((n + 1) * session.chunk_size, fixture.length));
  expectStatus(await api(`/api/v1/uploads/${session.upload_id}/chunks/${n}`, { method: 'PUT', token, body: slice }), 200, `PUT chunk ${n}`);
}
expectStatus(await api(`/api/v1/uploads/${session.upload_id}/complete`, { method: 'POST', token }), [200, 202], 'complete upload');
const video = await until('transcode + publish', { deadlineMs: 600000 }, async () => {
  const detail = expectStatus(await api(`/api/v1/videos/${videoID}`, { token }), 200, 'poll video').json;
  assert.notEqual(detail.state, 'failed', `the video failed: ${JSON.stringify(detail)}`);
  return { done: detail.state === 'published' && Boolean(detail.hls_url), state: detail.state, hls_url: detail.hls_url ?? null };
});
log(`video ${videoID} published, hls ${video.hls_url}`);

// ------------------------------------------------------------------ enrolment
// Anonymous on purpose: ipfs_verified is offered to a logged-out viewer or to
// no one.
const openSession = async (auth) => expectStatus(
  await api(`/api/v1/videos/${videoID}/playback-session`, { method: 'POST', token: auth }), [200, 404], 'open playback session');
const enrolled = await until('enrolment', { deadlineMs: enrolDeadlineMs, intervalMs: 5000 }, async () => {
  const opened = await openSession();
  return { done: Boolean(opened.json?.ipfs_verified), status: opened.status };
});
const verified = (await openSession()).json.ipfs_verified;
assert.equal(verified.path, 'master.m3u8');
assert.equal(verified.gateway_path, `/ipfs/${verified.root_cid}/master.m3u8`);
log(`ENROLLED: root ${verified.root_cid} (observed after ${JSON.stringify(enrolled)})`);

// -------------------------------------------- read the tree back, verified
const root = cidFromText(verified.root_cid);
assert.equal(root.codec, DAG_PB, 'the root must be the wrapping directory');
const files = new Map();
await readTree(root, '', files);
assert.ok(files.has('master.m3u8'), `the tree has no master.m3u8: ${[...files.keys()].join(', ')}`);
assert.ok(files.get('master.m3u8').toString('utf8').startsWith('#EXTM3U'));
log(`tree read through ${edgeURL}/ipfs/: ${files.size} files, ${blocks.fetched} blocks, ${blocks.bytes} bytes, every block hash-checked`);

// The verified bytes must be the bytes the ordinary HLS route serves. Media
// is compared byte for byte. A playlist is compared as text with the `?v=`
// token removed from the authoritative copy: the api appends that
// cache-busting query to every URI in a playlist as it serves it, while the
// node holds the object as it is stored, without it.
const authoritative = new URL((await openSession()).json.authoritative_hls_url ?? video.hls_url, `${baseURL}/`);
let compared = 0, chunked = 0;
for (const [path, bytes] of files) {
  const direct = expectStatus(await call(new URL(path, authoritative).href), 200, `authoritative ${path}`);
  const expected = path.endsWith('.m3u8')
    ? Buffer.from(direct.bytes.toString('utf8').replace(/\?v=[A-Za-z0-9]+/g, ''))
    : direct.bytes;
  assert.ok(expected.equals(bytes), `${path}: the verified IPFS copy differs from the authoritative HLS file (${bytes.length} vs ${expected.length} bytes)`);
  compared += 1;
  if (bytes.length > 1 << 20) chunked += 1;
}
log(`BYTES PROVEN: ${compared} files identical to the authoritative HLS route; ${chunked} of them larger than one 1 MiB chunk`);

// ------------------------------------------------------- the gateway's rules
const rootURL = `${edgeURL}/ipfs/${verified.root_cid}`;
const served = expectStatus(await call(`${rootURL}?format=raw`), 200, 'root block');
assert.equal(served.headers.get('cache-control'), 'private, no-store', 'a shared cache could keep a block that withdrawal removes');
assert.equal(served.headers.get('x-content-type-options'), 'nosniff');
expectStatus(await call(`${rootURL}/master.m3u8`), 406, 'a deserialized (unverifiable) response');
expectStatus(await call(`${rootURL}?format=tar`), 406, 'a format that is neither raw nor CAR');
expectStatus(await call(`${rootURL}?format=raw`, { method: 'POST' }), 405, 'a write method');
expectStatus(await call(`${rootURL}?format=car`), 200, 'a CAR response');
log('gateway rules hold: raw and CAR only, GET/HEAD only, private no-store, nosniff');

// ----------------------------------------------------------------- withdrawal
// Leaving the eligibility view must take the pin AND the blocks with it.
expectStatus(await api(`/api/v1/videos/${videoID}`, { method: 'PATCH', token, body: { privacy: 'private' } }), 200, 'make the video private');
assert.equal((await openSession(token)).json?.ipfs_verified, undefined, 'a private video still offers its root');
const withdrawn = await until('withdrawal', { deadlineMs: enrolDeadlineMs, intervalMs: 5000 }, async () => {
  const gone = await call(`${rootURL}?format=raw`);
  return { done: gone.status !== 200, status: gone.status };
});
// Not only the root: a block left behind is still served to anyone who kept
// its CID, so every block this run read must be gone.
const left = [];
for (const cid of blocks.cids) {
  const result = await call(`${edgeURL}/ipfs/${cid}?format=raw`);
  if (result.status === 200) left.push(cid);
}
assert.deepEqual(left, [], `withdrawal left ${left.length} of ${blocks.cids.length} blocks readable`);
log(`WITHDRAWN: the root answers ${withdrawn.status} and none of the ${blocks.cids.length} blocks is readable any more`);
log('OK');
