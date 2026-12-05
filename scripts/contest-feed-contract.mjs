// Contract shared by the uploader and the public, read-only Vercel feed.
export const manifestPath = 'contest-watch/v1/manifest.json';
export const maxObjectBytes = 2 * 1024 * 1024;
export const positiveId = value => /^[1-9]\d{0,15}$/.test(String(value)) && Number.isSafeInteger(Number(value));
export const digestPattern = /^[a-f0-9]{64}$/;
export const payloadPath = digest => {
  if (!digestPattern.test(digest)) throw new Error('Invalid snapshot identifier.');
  return 'contest-watch/v1/data/' + digest + '.json';
};
export function publishedItem(index,id,allowed) {
  if (!index || index.schema !== 1 || !Array.isArray(index.watches)) return null;
  const item = index.watches.find(record => String(record.id) === id && allowed.has(record.url));
  return item && Object.hasOwn(index.objects ?? {},id) ? {item,objects:index.objects[id]} : null;
}
