import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { createContestFeed } from '../api/contest-feed.mjs';
import { manifestPath,payloadPath } from './contest-feed-contract.mjs';

const url = 'https://blog.csdn.net/fixtures/article/details/123';
const notAllowed = 'https://blog.csdn.net/fixtures/article/details/456';
const hash = 'a'.repeat(64), rev = 'b'.repeat(64);
const manifest = {schema:1,synced_at:'2026-11-30T00:00:00Z',
  watches:[{id:1,url,title:'Test rule'},{id:2,url:notAllowed,title:'Private'}],
  objects:{1:{detail:hash,versions:{1:rev}},2:{detail:hash,versions:{1:rev}}}};
const objects = new Map([[manifestPath,manifest],[payloadPath(hash),{latest:{content:'fixture'}}],[payloadPath(rev),{content:'fixture revision'}]]);
function stub(objects,calls = []) {
  return createContestFeed(async key => {
    calls.push(key);
    const value = objects.get(key);
    if (!value) return null;
    const bytes = Buffer.from(JSON.stringify(value));
    return {size:bytes.length,stream:new Response(bytes).body};
  },new Set([url]));
}
const ask = (query = '',method = 'GET') => new Request('https://site.example/api/contest-feed'+query,{method});
test('only approved numbered entries and their versions are exposed',async () => {
  const serve = stub(objects);
  const list = await (await serve(ask())).json();
  assert.deepEqual(list.watches, [{id:1,url,title:'Test rule'}]);
  assert.equal((await serve(ask('?id=2'))).status,404);
  assert.equal((await serve(ask('?id=1&version=2'))).status,404);
  assert.equal((await (await serve(ask('?id=1'))).json()).latest.content,'fixture');
  assert.equal((await (await serve(ask('?id=1&version=1'))).json()).content,'fixture revision');
  assert.equal(await (await serve(ask('?id=1','HEAD'))).text(),'');
});
test('write, malformed index and arbitrary storage paths cannot be proxied',async () => {
  const calls=[];
  const serve=stub(objects,calls);
  assert.equal((await serve(ask('','POST'))).status,405);
  assert.equal((await serve(ask('?id=1&id=2'))).status,400);
  assert.equal((await serve(ask('?id=path%2Fmanifest'))).status,400);
  assert.equal((await serve(ask('?path=secret'))).status,400);
  assert.deepEqual(calls,[]);
  const corrupt = {...manifest,objects:{1:{detail:'../private'}}};
  const rejected=stub(new Map([[manifestPath,corrupt]]),calls);
  assert.equal((await rejected(ask('?id=1'))).status,404);
  assert.deepEqual(calls,[manifestPath]);
});
test('missing storage is a read-only not-yet-synced result',async () => {
  assert.equal((await stub(new Map())(ask())).status,503);
});
test('public build omits management controls and uses a same-origin feed',async () => {
  const html=await readFile(new URL('../dist/contest-watch.html',import.meta.url),'utf8');
  const js=await readFile(new URL('../dist/assets/js/contest-watch-cloud.js',import.meta.url),'utf8');
  assert.match(html,/data-public-feed/);
  assert.match(html,/监控目录/);
  assert.doesNotMatch(html,/Bark|check-all-button|bark-button|127\.0\.0\.1/);
  assert.match(js,/\/api\/contest-feed/);
  assert.doesNotMatch(js,/\bmethod\s*:\s*["']POST|\/api\/bark|\/__watch\//);
});
