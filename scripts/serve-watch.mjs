// Local-only bridge: reuse info-hub's reader without copying its content, DB or credentials.
import { createServer } from 'node:http';
import { createReadStream } from 'node:fs';
import { readFile, realpath, stat } from 'node:fs/promises';
import { isIP } from 'node:net';
import { createVisitorApi } from './contest-watch-visitor-api.mjs';
import { randomBytes } from 'node:crypto';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function loopbackPort(value, name) {
  if (!/^\d{1,5}$/.test(value) || Number(value) < 1 || Number(value) > 65535) {
    throw new Error(name + ' must be a port from 1 to 65535.');
  }
  return Number(value);
}

const mode = process.argv.slice(2);
if (mode.length > 1 || (mode.length && mode[0] !== '--visitor')) {
  throw new Error('Usage: node scripts/serve-watch.mjs [--visitor]');
}
const visitor = mode[0] === '--visitor';
const port = loopbackPort(process.env.PORT ?? (visitor ? '4175' : '4173'), 'PORT');
const bind = visitor ? (process.env.WATCH_VISITOR_BIND ?? '127.0.0.1') : '127.0.0.1';
if (isIP(bind) !== 4) throw new Error('WATCH_VISITOR_BIND must be an IPv4 address.');
const visitorHosts = visitor ? (process.env.WATCH_VISITOR_HOSTS ?? '').split(',').map(x => x.trim().toLowerCase()).filter(Boolean) : [];
if (visitorHosts.some(name => !/^[a-z0-9][a-z0-9.-]{0,252}(?::\d{1,5})?$/.test(name))) {
  throw new Error('WATCH_VISITOR_HOSTS must list the exact permitted Host values.');
}

const watchPort = loopbackPort(process.env.WATCH_PORT ?? '8765', 'WATCH_PORT');
if (port === watchPort) throw new Error('PORT and WATCH_PORT must differ.');
const host = '127.0.0.1:' + port;
const origin = 'http://' + host;
const upstream = 'http://127.0.0.1:' + watchPort;
const root = fileURLToPath(new URL('../dist/', import.meta.url));
const dist = await realpath(root).catch(() => { throw new Error('Run npm run build first.'); });
const theme = await readFile(new URL('./contest-watch-live.css', import.meta.url), 'utf8');
const mountedPage = '/contest-watch.html';
const apiPrefix = '/__watch';
const readerId = '[1-9]\\d{0,17}';
const readRoutes = new RegExp('^/api/(?:schedule|check-all|bark|watches(?:/' + readerId + '(?:/versions/' + readerId + ')?)?)$');
const writeRoutes = new RegExp('^/api/(?:check-all|bark(?:/test)?|demo|watches(?:/enable|/' + readerId + '/(?:read|check|rename))?)$');
const types = new Map(Object.entries({
  '.html':'text/html; charset=utf-8', '.css':'text/css; charset=utf-8',
  '.js':'application/javascript; charset=utf-8', '.json':'application/json; charset=utf-8',
  '.png':'image/png', '.jpg':'image/jpeg', '.jpeg':'image/jpeg', '.webp':'image/webp', '.gif':'image/gif',
  '.svg':'image/svg+xml', '.ico':'image/x-icon', '.pdf':'application/pdf',
  '.woff2':'font/woff2', '.woff':'font/woff', '.mp4':'video/mp4'
}));
const common = {'X-Content-Type-Options':'nosniff', 'Referrer-Policy':'no-referrer', 'Cache-Control':'no-store'};
const startSlot = '<!-- contest-watch:start -->';
const endSlot = '<!-- contest-watch:end -->';
const guestFiles = visitor ? await Promise.all([
  readFile(new URL('./contest-watch-visitor.html',import.meta.url),'utf8'),
  readFile(new URL('./contest-watch-visitor.js',import.meta.url),'utf8'),
  readFile(new URL('./contest-watch-public-urls.json',import.meta.url),'utf8')
]) : [];
const guestData = visitor ? createVisitorApi(JSON.parse(guestFiles[2]),{requestUpstream,watcherServer}) : null;
const visitorHostsAllowed = new Set([host,...visitorHosts]);
if (visitor && bind !== '0.0.0.0') visitorHostsAllowed.add(bind + ':' + port);


function send(req, res, code, type, body, extra = {}) {
  const payload = Buffer.from(body);
  res.writeHead(code, {...common,'Content-Type':type,'Content-Length':payload.length,...extra});
  res.end(req.method === 'HEAD' ? undefined : payload);
}
function error(req, res, code, message) {
  send(req, res, code, 'application/json; charset=utf-8', JSON.stringify({error:message}));
}
function watcherServer(response) {
  return /^InfoHubWatch\/1(?:\.\d+)?(?:\s|$)/.test(response.headers.get('server') ?? '');
}
function requestUpstream(route, options, timeout) {
  return fetch(upstream + route, {...options, redirect:'error', signal:AbortSignal.timeout(timeout)});
}
async function proxy(req, res, route) {
  const post = req.method === 'POST';
  if (!(post ? writeRoutes : readRoutes).test(route)) {
    return error(req,res,404,'此监控接口不存在或不支持该请求方法。');
  }
  const site = req.headers['sec-fetch-site'];
  if ((site && !['same-origin','none'].includes(site)) ||
      (req.headers.origin && req.headers.origin !== origin) ||
      (post && req.headers.origin !== origin)) {
    return error(req,res,403,'拒绝非同源的监控请求。');
  }
  let options = {method:req.method};
  if (post) {
    const size = Number(req.headers['content-length']);
    const mime = String(req.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
    if (mime !== 'application/json') return error(req,res,415,'请求内容必须为 JSON。');
    if (!Number.isInteger(size) || size < 1 || size > 8192) return error(req,res,400,'无效的请求长度。');
    let length = 0;
    const chunks = [];
    for await (const chunk of req) {
      length += chunk.length;
      if (length > 8192) { req.destroy(); return; }
      chunks.push(chunk);
    }
    options = {...options,headers:{'Content-Type':'application/json',Origin:upstream},body:Buffer.concat(chunks)};
  }
  try {
    const result = await requestUpstream(route, options, 42000);
    const type = result.headers.get('content-type') ?? '';
    if (!watcherServer(result) || !/^application\/json(?:;|$)/i.test(type)) {
      await result.body?.cancel();
      return error(req,res,502,'本机监控服务返回了无法识别的响应。');
    }
    res.writeHead(result.status,{...common,'Content-Type':'application/json; charset=utf-8'});
    if (req.method === 'HEAD' || !result.body) return res.end();
    await pipeline(Readable.fromWeb(result.body), res);
  } catch {
    if (res.headersSent) return res.destroy();
    return error(req,res,502,'无法连接本机 info-hub，请确认它已运行后重试。');
  }
}

async function serveVisitorData(req,res,route) {
  const site = req.headers['sec-fetch-site'];
  if (site && !['same-origin','none'].includes(site)) {
    return error(req,res,403,'拒绝跨站访问赛事数据。');
  }
  try {
    return send(req,res,200,'application/json; charset=utf-8',JSON.stringify(await guestData(route)));
  } catch (cause) {
    const status = cause.status === 404 ? 404 : 503;
    return error(req,res,status,status === 404 ? '没有可公开的记录。' : '赛事记录暂时无法同步，请稍后再试。');
  }
}
function replaceMount(shell,chunk) {
  const from = shell.indexOf(startSlot), to = shell.indexOf(endSlot);
  if (from < 0 || to <= from) throw new Error('Missing contest watch mount point.');
  return shell.slice(0,from) + chunk + shell.slice(to+endSlot.length);
}
function guestMount(js) {
  // Share only the existing HTML allow-list renderer. No admin handler is loaded.
  const from = js.indexOf('    const articleTags =');
  const to = js.indexOf('    function setNotice(');
  if (from < 0 || to <= from || !js.slice(from,to).includes('function articleFragment(')) {
    throw new Error('Missing article renderer.');
  }
  const make = 'const make=(tag,cls,text)=>{const el=document.createElement(tag);'
    + 'if(cls)el.className=cls;if(text!=null)el.textContent=String(text);return el;};';
  return '(() => {\n"use strict";\n' + make + '\n' + js.slice(from,to) + '\n' + guestFiles[1] + '\n})();';
}

function exactlyOnce(input, find, replacement) {
  const at = input.indexOf(find);
  if (at < 0 || input.indexOf(find,at + find.length) >= 0) throw new Error('Unexpected reader template.');
  return input.slice(0,at) + replacement + input.slice(at + find.length);
}
async function sendMountedPage(req,res,filename) {
  const shell = await readFile(filename,'utf8');
  let nonce;
  let page = shell;
  try {
    const result = await requestUpstream('/watch/csdn', {method:'GET'}, 2000);
    const type = result.headers.get('content-type') ?? '';
    const bytes = Number(result.headers.get('content-length'));
    if (!result.ok || !watcherServer(result) || !/^text\/html(?:;|$)/i.test(type) || !(bytes > 0 && bytes <= 1024*1024)) {
      await result.body?.cancel();
      throw new Error('Unexpected info-hub response.');
    }
    const html = await result.text();
    const css = /<style>([\s\S]*?)<\/style>/.exec(html)?.[1];
    const panel = /<main class="shell">([\s\S]*?)<\/main>\s*([\s\S]*?)<script>/.exec(html);
    const js = /<script>([\s\S]*?)<\/script>\s*<\/body>/.exec(html)?.[1];
    if (!css || !panel || !js || !panel[1].includes('id="version-body"') || !panel[2].includes('id="bark-dialog"')) {
      throw new Error('Reader template layout has changed.');
    }
    const scoped = css.replace(':root {', ':scope {').replace('body {', ':scope {');
    let script, body, dialogs = '';
    if (visitor) {
      script = guestMount(js);
      body = guestFiles[0];
    } else {
      script = exactlyOnce(js,'fetch(path,','fetch("/__watch" + path,');
      script = exactlyOnce(script,'bounds.top < 0','bounds.top < 72');
      const heading = '<div id="environment" class="env">本地工作台</div><h2>追踪工作台</h2>';
      body = '<div class="shell">' + exactlyOnce(panel[1], '<p class="eyebrow">CHANGE TRACKER / 01</p>\n        <h1>网页变更追踪</h1>', heading) + '</div>';
      dialogs = panel[2];
    }
    nonce = randomBytes(18).toString('base64');
    const label = visitor ? 'CSDN 赛事资料' : 'CSDN 监控工作台';
    const chunk = [
      '<style>@scope (#contest-watch-app) {' + scoped + '\n}\n' + theme + '</style>',
      '<section id="contest-watch-app" aria-label="' + label + '">',
      body, dialogs, '<script nonce="' + nonce + '">' + script + '</script>', '</section>'
    ].join('\n');
    page = replaceMount(shell,chunk);
  } catch {
    // If the local backend is absent or incompatible, the page keeps its native start instructions.
    nonce = null;
    const text = visitor
      ? '<h2>赛事资料暂不可用</h2><p>服务器恢复后刷新此页，即可继续浏览。</p>'
      : '<h2>本机监控服务未连接</h2><p>请运行 info-hub 的启动脚本，再刷新本页。</p>';
    page = replaceMount(shell,'<section class="notice-card watch-training-link" role="status">'+text+'</section>');
  }
  const headers = nonce ? {'Content-Security-Policy': [
    "default-src 'self'","style-src 'self' 'unsafe-inline'","script-src 'self' 'nonce-"+nonce+"'",
    "img-src 'self' data: https://csdnimg.cn https://*.csdnimg.cn",
    "object-src 'none'","base-uri 'none'","form-action 'self'","frame-ancestors 'none'"
  ].join('; ')} : {};
  return send(req,res,200,'text/html; charset=utf-8',page,headers);
}

const server = createServer(async (req,res) => {
  try {
    if (!visitorHostsAllowed.has(String(req.headers.host).toLowerCase())) return error(req,res,403,'请用预览终端显示的本机地址访问。');
    const raw = req.url ?? '';
    if (!raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\') || raw.includes('#')) {
      return error(req,res,400,'无效的请求路径。');
    }
    const pathname = decodeURIComponent(raw.split('?')[0]);
    if (pathname.includes('\\') || pathname.includes('\0') || pathname.split('/').some(part => part === '..' || part === '.')) {
      return error(req,res,400,'无效的请求路径。');
    }
    const api = !visitor && pathname.startsWith(apiPrefix + '/api/');
    if (!['GET','HEAD',...(api ? ['POST'] : [])].includes(req.method)) {
      return error(req,res,405,'不支持该请求方法。');
    }
    if (visitor && pathname.startsWith('/__view/api/')) return await serveVisitorData(req,res,pathname.slice('/__view'.length));
    if (api) return await proxy(req,res,pathname.slice(apiPrefix.length));
    const route = pathname.endsWith('/') ? pathname + 'index.html' : pathname;
    const file = await realpath(path.join(dist,route)).catch(() => null);
    if (!file || !file.startsWith(dist + path.sep)) return error(req,res,404,'未找到页面。');
    const meta = await stat(file);
    if (!meta.isFile()) return error(req,res,404,'未找到页面。');
    if (file.toLowerCase() === path.join(dist,mountedPage).toLowerCase()) return await sendMountedPage(req,res,file);
    res.writeHead(200,{...common,'Content-Type':types.get(path.extname(file).toLowerCase()) ?? 'application/octet-stream','Content-Length':meta.size});
    if (req.method === 'HEAD') return res.end();
    await pipeline(createReadStream(file),res);
  } catch (cause) {
    if (res.headersSent) return res.destroy();
    return error(req,res,cause instanceof URIError ? 400 : 500,'本地预览无法处理此请求。');
  }
});
server.listen(port,bind,() => {
  console.log((visitor ? 'Visitor only: ' : 'Local management: ') + origin+mountedPage);
  console.log('Listen: '+bind+':'+port+'; existing backend: '+upstream);
});
