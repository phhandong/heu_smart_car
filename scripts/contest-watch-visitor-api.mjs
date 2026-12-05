// This API only projects published contest fields. It does not forward requests.
const readerId = '[1-9]\\d{0,17}';
const detailRoute = new RegExp('^/api/watches/(' + readerId + ')(?:/versions/(' + readerId + '))?$');
const sameKey = (item, id) => String(item.id) === id;
const fields = (record, keys) => Object.fromEntries(keys.map(key => [key, record[key]]));
const metadata = ['version','detected_at','source_updated_at','added','deleted'];
const cleanRecord = (record, includeDiff = false) => {
  if (!record) return null;
  const result = fields(record,[...metadata,'title','content','article_html']);
  if (includeDiff) result.diff = Array.isArray(record.diff) ? record.diff
    .filter(line => ['add','delete','equal','context','hunk'].includes(line.op))
    .map(line => fields(line,['op','text'])) : [];
  return result;
};
const isPublished = (record, approved) => record?.archive_basis === 'license' &&
  record.archive_enabled === true && !record.is_demo &&
  !['blocked','authorization_pending'].includes(record.status) &&
  Number.isSafeInteger(record.id) && Number.isSafeInteger(record.latest_version) &&
  record.latest_version > 0 && approved.has(record.url);
const publicWatch = (item,label) => ({
  id:item.id, url:item.url, title:label, category:item.category,
  version:item.latest_version, detected_at:item.latest_detected_at, source_updated_at:item.latest_source_updated_at
});
function fault(status) {
  return Object.assign(new Error('Visitor data unavailable.'),{status});
}
function memo(loader,maxAge,maxKeys) {
  const records = new Map();
  return (key) => {
    const now = Date.now();
    let entry = records.get(key);
    if (entry && entry.expires > now) return entry.value;
    entry = {expires:Infinity,value:Promise.resolve().then(() => loader(key))};
    records.set(key,entry);
    if (records.size > maxKeys) records.delete(records.keys().next().value);
    entry.value.then(() => { entry.expires = Date.now() + maxAge; },
      () => { if (records.get(key) === entry) records.delete(key); });
    return entry.value;
  };
}
export function createVisitorApi(approved,{requestUpstream,watcherServer}) {
  const allowed = new Map(approved.map(item => [item.url,item.title]));
  async function read(route) {
    const response = await requestUpstream(route,{method:'GET'},4500);
    if (watcherServer(response) && response.status === 404) {
      await response.body?.cancel();
      throw fault(404);
    }
    if (!response.ok || !watcherServer(response) || !/^application\/json(?:;|$)/i.test(response.headers.get('content-type') ?? '')) {
      await response.body?.cancel();
      throw fault(502);
    }
    return response.json();
  }
  const catalog = memo(async () => {
    const {watches} = await read('/api/watches');
    return watches.filter(item => isPublished(item,allowed)).map(item => publicWatch(item,allowed.get(item.url)));
  },12000,1);
  const detail = memo(async (id) => {
    const result = await read('/api/watches/' + id);
    if (!isPublished(result.watch,allowed) || !sameKey(result.watch,id)) throw fault(404);
    return {watch:publicWatch(result.watch,allowed.get(result.watch.url)),
      versions:result.versions.map(item => fields(item,metadata)), latest:cleanRecord(result.latest)};
  },9000,64);
  return async (route) => {
    if (route === '/api/watches') return {watches:await catalog('all')};
    const match = detailRoute.exec(route);
    if (!match) throw fault(404);
    const [,id,version] = match;
    const published = (await catalog('all')).find(item => sameKey(item,id));
    if (!published) throw fault(404);
    const data = await detail(id);
    if (published.url !== data.watch.url) throw fault(404);
    if (!version) return data;
    if (!data.versions.some(item => String(item.version) === version)) throw fault(404);
    return cleanRecord(await read('/api/watches/' + id + '/versions/' + version),true);
  };
}
