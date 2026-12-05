// Compose the same visitor-only UI for static production and keep markers for local preview.
import { readFile,writeFile } from 'node:fs/promises';
import { join } from 'node:path';

const root = process.cwd();
const dest = join(root,'dist','contest-watch.html');
const scriptAsset = 'assets/js/contest-watch-cloud.js';
const cssAsset = 'assets/css/contest-watch-cloud.css';
const start = '<!-- contest-watch:start -->', end = '<!-- contest-watch:end -->';
const mark = (html,left,right,inner,keep) => {
  const a = html.indexOf(left), b = html.indexOf(right);
  if (a < 0 || b <= a) throw new Error('Contest watch build markers missing.');
  return html.slice(0,a)+(keep?left:'')+inner+(keep?right:'')+html.slice(b+right.length);
};
const [html,body,logic,renderer,style,theme] = await Promise.all([
  readFile(dest,'utf8'),
  ...['contest-watch-visitor.html','contest-watch-visitor.js','contest-watch-article-renderer.js',
      'contest-watch-base.css','contest-watch-live.css'].map(name=>readFile(join(root,'scripts',name),'utf8'))
]);
const mount = '\n<link rel="stylesheet" href="'+cssAsset+'">\n<section id="contest-watch-app" data-public-feed aria-label="CSDN 赛事资料">\n'
  + body + '</section>\n<script defer src="'+scriptAsset+'"></script>\n';
const make = 'const make=(tag,cls,text)=>{const el=document.createElement(tag);if(cls)el.className=cls;if(text!=null)el.textContent=String(text);return el;};\n';
await writeFile(dest,mark(html,start,end,mount,true).replace('按更新时间回看原文和增删，不漏掉未读更新。','按更新时间回看原文和增删。'),'utf8');
await writeFile(join(root,'dist',scriptAsset),'(() => {\n"use strict";\n'+make+renderer+'\n'+logic+'\n})();\n','utf8');
await writeFile(join(root,'dist',cssAsset),'@scope (#contest-watch-app) {\n'+style+'\n}\n'+theme,'utf8');
console.log('Public contest watch built (read-only; archive supplied separately).');
