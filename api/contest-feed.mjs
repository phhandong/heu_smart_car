import { readFile } from 'node:fs/promises';
import { get } from '@vercel/blob';
import { manifestPath, maxObjectBytes, positiveId, digestPattern, payloadPath, publishedItem } from '../scripts/contest-feed-contract.mjs';

const approved = new Set(JSON.parse(await readFile(new URL('../scripts/contest-watch-public-urls.json',import.meta.url),'utf8')).map(item => item.url));
const jsonHeaders = {'Content-Type':'application/json; charset=utf-8','X-Content-Type-Options':'nosniff'};
function message(code,error,extra = {}) {
  return new Response(JSON.stringify({error}),{status:code,headers:{...jsonHeaders,'Cache-Control':'no-store',...extra}});
}
const idKey = 'id', verKey = 'version';
export function createContestFeed(read,allowed = approved) {
  return async function feed(req) {
    if (!['GET','HEAD'].includes(req.method)) return message(405,'此接口只支持阅读。',{Allow:'GET, HEAD'});
    const params = new URL(req.url).searchParams;
    const id = params.get(idKey), version = params.get(verKey);
    if ([...params.keys()].some(key => key !== idKey && key !== verKey) ||
        params.getAll(idKey).length > 1 || params.getAll(verKey).length > 1 ||
        (id !== null && !positiveId(id)) || (version !== null && (id === null || !positiveId(version)))) {
      return message(400,'无效的赛事资料编号。');
    }
    const headers = {...jsonHeaders,'Cache-Control':'public, max-age=0, must-revalidate','Vercel-CDN-Cache-Control':'public, s-maxage=15'};
    try {
      const meta = await read(manifestPath);
      if (!meta || meta.size > maxObjectBytes) return message(503,'赛事存档尚未同步。');
      const index = await new Response(meta.stream).json();
      if (index.schema !== 1 || !Array.isArray(index.watches)) return message(503,'赛事存档尚未同步。');
      if (id === null) {
        const watches = index.watches.filter(w => positiveId(w.id) && publishedItem(index,String(w.id),allowed));
        return new Response(req.method === 'HEAD' ? null : JSON.stringify({watches,synced_at:index.synced_at}),{headers});
      }
      const record = publishedItem(index,id,allowed);
      const key = version === null ? record?.objects?.detail : record?.objects?.versions?.[version];
      if (typeof key !== 'string' || !digestPattern.test(key)) return message(404,'没有可公开的记录。');
      const result = await read(payloadPath(key));
      if (!result || result.size > maxObjectBytes) return message(503,'赛事存档暂不可用。');
      if (req.method === 'HEAD') await result.stream.cancel();
      return new Response(req.method === 'HEAD' ? null : result.stream,{headers});
    } catch {
      return message(503,'赛事存档暂不可用，请稍后再试。');
    }
  };
}

const feed = createContestFeed(async pathname => {
  const blob = await get(pathname,{access:'private',abortSignal:AbortSignal.timeout(4500)});
  if (!blob || blob.statusCode !== 200) return null;
  return {size:blob.blob.size,stream:blob.stream};
});
export default {fetch:feed};
