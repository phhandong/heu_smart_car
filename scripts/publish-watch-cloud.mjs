import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import { get, put } from '@vercel/blob';
import { manifestPath,maxObjectBytes,positiveId,digestPattern,payloadPath,publishedItem } from './contest-feed-contract.mjs';

const opts = process.argv.slice(2);
if (opts.length !== 1 || !['--once','--dry-run','--loop'].includes(opts[0])) {
  throw new Error('Usage: npm run publish:watch -- --dry-run | --once | --loop');
}
const [mode] = opts;
const token = process.env.WATCH_BLOB_READ_WRITE_TOKEN;
if (mode !== '--dry-run' && !token) throw new Error('Set WATCH_BLOB_READ_WRITE_TOKEN in this terminal; do not put it in the repository.');
const port = process.env.WATCH_READONLY_PORT ?? '4175';
if (!/^\d{1,5}$/.test(port) || +port < 1 || +port > 65535) throw new Error('Invalid WATCH_READONLY_PORT.');
const origin = 'http://127.0.0.1:' + port + '/__view/api/watches';
const approved = new Set(JSON.parse(await readFile(new URL('./contest-watch-public-urls.json',import.meta.url),'utf8')).map(item => item.url));
const watchKeys = ['id','url','title','category','version','detected_at','source_updated_at'];
const metaKeys = ['version','detected_at','source_updated_at','added','deleted'];
const contentKeys = [...metaKeys,'title','content','article_html'];
const pick = (record,keys) => Object.fromEntries(keys.map(key => [key,record?.[key]]));
let seen;
let committedManifest;
async function load(route = '') {
  const reply = await fetch(origin + route,{redirect:'error',signal:AbortSignal.timeout(6500)});
  if (!reply.ok) throw new Error('The local read-only feed is unavailable or changed during capture.');
  return reply.json();
}
async function previousIndex() {
  if (mode === '--dry-run') return null;
  const old = await get(manifestPath,{access:'private',token,useCache:false,abortSignal:AbortSignal.timeout(10000)});
  if (!old || old.statusCode !== 200) return null;
  if (old.blob.size > maxObjectBytes) throw new Error('Existing cloud manifest too large.');
  const json = await new Response(old.stream).json();
  if (json.schema !== 1 || !Array.isArray(json.watches)) throw new Error('Existing cloud manifest is incompatible.');
  return json;
}
function encode(data) {
  const bytes = Buffer.from(JSON.stringify(data),'utf8');
  if (bytes.length > maxObjectBytes) throw new Error('A snapshot exceeds the configured 2 MiB limit.');
  return bytes;
}
async function send(path,bytes) {
  if (mode === '--dry-run') return;
  await put(path,bytes,{access:'private',token,addRandomSuffix:false,allowOverwrite:true,
    contentType:'application/json',cacheControlMaxAge:60,abortSignal:AbortSignal.timeout(18000)});
}
function knownObjects(index) {
  const hashes = new Set();
  for (const item of index?.watches ?? []) {
    const value = publishedItem(index,String(item.id),approved)?.objects;
    for (const hash of [value?.detail,...Object.values(value?.versions ?? {})]) {
      if (typeof hash === 'string' && digestPattern.test(hash)) hashes.add(hash);
    }
  }
  return hashes;
}
async function sync(previous) {
  const file = await load();
  if (!Array.isArray(file.watches)) throw new Error('Unexpected directory schema.');
  if (file.watches.some(item => !approved.has(item.url) || !positiveId(item.id))) {
    throw new Error('Refusing to publish an unapproved or invalid entry.');
  }
  const watches = [], objects = Object.create(null), known = knownObjects(previous);
  let written = 0, totalVersions = 0, bytesCount = 0;
  async function store(record) {
    const bytes = encode(record);
    const id = createHash('sha256').update(bytes).digest('hex');
    if (!known.has(id)) {
      await send(payloadPath(id),bytes);
      known.add(id); written++; bytesCount += bytes.length;
    }
    return id;
  }
  for (const row of file.watches) {
    const {watch,versions,latest} = await load('/' + row.id);
    if (!watch || watch.id !== row.id || row.url !== watch.url || !approved.has(watch.url) ||
        !positiveId(watch.version) || latest?.version !== watch.version ||
        !Array.isArray(versions) || versions.some(record => !positiveId(record.version))) {
      throw new Error('Local catalogue changed during collection; left the previous public snapshot in place.');
    }
    const priorBundle = publishedItem(previous,String(row.id),approved);
    const prior = priorBundle?.item?.url === watch.url ? priorBundle.objects : null;
    const meta = pick(watch,watchKeys);
    watches.push(meta);
    const detail = await store({watch:meta,versions:versions.map(row => pick(row,metaKeys)),latest:pick(latest,contentKeys)});
    const hashes = Object.create(null);
    for (const row of versions) {
      const n = String(row.version);
      const existing = prior?.versions?.[n];
      if (typeof existing === 'string' && digestPattern.test(existing) &&
          !(row.version === latest.version && detail !== prior.detail)) {
        hashes[n] = existing;
      } else {
        const saved = await load('/' + watch.id + '/versions/' + n);
        if (saved?.version !== row.version || !Array.isArray(saved.diff)) throw new Error('Unexpected revision payload.');
        const diff = saved.diff.filter(line => ['add','delete','equal','context','hunk'].includes(line.op)).map(line => pick(line,['op','text']));
        hashes[n] = await store({...pick(saved,contentKeys),diff});
      }
      totalVersions++;
    }
    objects[watch.id] = {detail,versions:hashes};
  }
  const snapshot = {schema:1,watches,objects};
  const unchanged = previous && JSON.stringify([previous.watches,previous.objects]) === JSON.stringify([watches,objects]);
  if (!unchanged) {
    snapshot.synced_at = new Date().toISOString();
    await send(manifestPath,encode(snapshot)); // The public pointer only changes once all objects exist.
  } else snapshot.synced_at = previous.synced_at;
  console.log('mode='+mode+' watches='+watches.length+' revisions='+totalVersions+
    ' new_objects='+written+' payload_bytes='+bytesCount+' manifest='+(unchanged ? 'unchanged' : mode === '--dry-run' ? 'not_uploaded' : 'updated'));
  return snapshot;
}
try {
  seen = await previousIndex();
  committedManifest = await sync(seen);
} catch (error) {
  // Third-party errors may contain authenticated URLs. Never print their response details.
  console.error('Sync failed. Check the visitor service and the dedicated Blob store access. No existing manifest was removed.');
  if (mode !== '--loop') process.exitCode = 1;
}
if (mode === '--loop') {
  while (true) {
    await sleep(60000);
    try {
      committedManifest = await sync(committedManifest ?? await previousIndex());
    } catch {
      console.error('Sync failed; keeping the last cloud snapshot and trying again in one minute.');
    }
  }
}
