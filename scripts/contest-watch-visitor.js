// Runs in the read-only mount; the article fragment renderer is provided by info-hub.
const $ = (id) => document.getElementById(id);
const clock = new Intl.DateTimeFormat("zh-CN",{
  timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit",
  hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false
});
const category = {overview:"竞赛总规则",general:"综合问题",questions:"赛项提问",rules:"赛项细则"};
const update = row => {
  const stamp = Date.parse(row?.source_updated_at) || Date.parse(row?.detected_at);
  return Number.isFinite(stamp) ? clock.format(stamp) : "时间未提供";
};
let catalog = [], picked = null, recordNumber = null, pane = "content", data = null, view = null;
let epoch = 0, syncing = false, signature, renderedId = null;
async function request(path) {
  const publicFeed = document.getElementById("contest-watch-app").hasAttribute("data-public-feed");
  const [,id,,version] = path.split("/");
  const query = new URLSearchParams();
  if (id) query.set("id",id);
  if (version) query.set("version",version);
  const route = publicFeed ? "/api/contest-feed" + (query.size ? "?" + query : "") : "/__view/api/watches" + path;
  const res = await fetch(route,{cache:"no-store"});
  if (!res.ok) throw new Error("无法读取赛事资料。");
  return res.json();
}
function setStatus(text) {
  if ($("visitor-sync").textContent !== text) $("visitor-sync").textContent = text;
}
function reveal(anchor) {
  const bounds = anchor.getBoundingClientRect();
  if (bounds.top < 76 || bounds.bottom > innerHeight) anchor.scrollIntoView({block:"start"});
}
function link(text,className) {
  const node = make("button",className,text);
  node.type = "button";
  return node;
}
function showDirectory() {
  const root = $("directory");
  root.replaceChildren();
  $("directory-stat").textContent = catalog.length + " 个网页";
  if (!catalog.length) root.append(make("p","blank","还没有可公开的赛事记录。"));
  for (const item of catalog) {
    const active = item.id === picked;
    const node = link(null,"entry" + (active ? " selected" : "") + (item.category === "overview" ? " pinned" : ""));
    node.setAttribute("aria-pressed",String(active));
    const title = make("span","entry-title");
    title.append(make("span","entry-name",item.title || "赛事资料"));
    node.append(title,make("div","entry-meta",(category[item.category] || "赛事资料") + " · " + update(item)));
    node.addEventListener("click", () => { if (picked !== item.id || recordNumber !== null || !data) {
      picked = item.id; recordNumber = null; pane = "content"; data = null; view = null;
      showDirectory();
      void load(true);
    }});
    root.append(node);
  }
}
function showHistory() {
  const root = $("history");
  root.replaceChildren();
  const list = data?.versions || [];
  $("history-stat").textContent = list.length + " 条";
  if (!list.length) root.append(make("p","blank","选择资料后可查看更新记录。"));
  for (const item of list) {
    const active = view?.version === item.version;
    const node = link(null,"revision" + (active ? " selected" : ""));
    node.setAttribute("aria-pressed",String(active));
    const text = make("span","revision-top");
    text.append(make("span","revision-time",update(item)));
    const added = Number(item.added) || 0, deleted = Number(item.deleted) || 0;
    const change = make("span","revision-change",item.version === 1 ? "首次记录" : undefined);
    if (item.version !== 1) change.append(make("span","plus","+"+added),make("span","minus","−"+deleted));
    text.append(change);
    node.append(text);
    node.addEventListener("click", () => {
      recordNumber = item.version === data?.latest?.version ? null : item.version;
      pane = item.version === 1 ? "content" : "diff";
      void load(true);
    });
    root.append(node);
  }
}
function render() {
  $("visitor-welcome").hidden = Boolean(data);
  $("visitor-detail").hidden = !data;
  $("content-tab").setAttribute("aria-pressed",String(pane === "content"));
  $("diff-tab").setAttribute("aria-pressed",String(pane === "diff"));
  const root = $("version-body");
  root.replaceChildren();
  $("view-time").textContent = view ? "更新时间：" + update(view) : "";
  if (!data || !view) { showHistory(); return; }
  $("page-title").textContent = data.watch.title;
  $("source-link").href = data.watch.url;
  if (pane === "content") {
    root.append(make("h3","view-title",view.title));
    const rich = view.article_html ? articleFragment(view.article_html,data.watch.url) : null;
    if (rich?.childNodes.length) {
      const article = make("article","article-copy");
      article.append(rich);
      root.append(article);
    } else root.append(make("p","visible-copy",view.content || "暂无正文。"));
  } else if (view.version === 1) root.append(make("p","blank","这是首次记录，暂无更早的内容可比较。"));
  else {
    const patch = make("div","diff");
    patch.setAttribute("aria-label","相对上一次记录的内容增删");
    for (const line of view.diff || []) {
      const kind = ({add:"add",delete:"delete",hunk:"hunk"})[line.op] || "context";
      const row = make("div","line " + kind);
      row.append(make("span","line-sign",({add:"+",delete:"−",hunk:"@"})[kind] || " "),
        make("span",null,line.text ?? ""));
      patch.append(row);
    }
    root.append(patch);
  }
  showHistory();
}
async function load(jump) {
  if (picked === null) return;
  const seq = ++epoch, id = picked, desired = recordNumber, mode = pane;
  try {
    const fresh = await request("/" + id);
    if (seq !== epoch) return;
    const wanted = desired ?? fresh.latest?.version;
    const next = wanted !== undefined && (wanted !== fresh.latest?.version || (mode === "diff" && wanted > 1))
      ? await request("/" + id + "/versions/" + wanted)
      : fresh.latest;
    if (seq !== epoch) return;
    const changed = renderedId !== id;
    data = fresh; view = next; renderedId = id;
    render();
    if (jump) reveal(document.querySelector(changed ? "#visitor-detail .detail-top" : "#visitor-detail .tabs"));
    setStatus("已连接 · 页面每 60 秒自动同步");
  } catch {
    if (seq === epoch) setStatus("暂时无法读取这篇资料，请稍后再试。");
  }
}
async function sync() {
  if (syncing) return;
  syncing = true;
  try {
    const {watches} = await request("");
    const before = catalog.find(item => item.id === picked)?.version;
    catalog = watches;
    const nextSignature = JSON.stringify(watches);
    if (nextSignature !== signature) {
      signature = nextSignature;
      if (picked !== null && !catalog.some(item => item.id === picked)) {
        ++epoch; picked = null; data = null; view = null; recordNumber = null; renderedId = null;
        render();
      }
      showDirectory();
    }
    const next = catalog.find(item => item.id === picked)?.version;
    if (picked !== null && (next !== before || data?.latest?.version !== next || !view?.article_html)) await load(false);
    else setStatus("已连接 · 页面每 60 秒自动同步");
  } catch {
    setStatus("暂时无法同步，保留当前画面并稍后重试。");
  } finally {
    syncing = false;
  }
}
$("content-tab").addEventListener("click",() => { if (pane !== "content") { pane = "content"; void load(false); } });
$("diff-tab").addEventListener("click",() => { if (pane !== "diff") { pane = "diff"; void load(false); } });
showHistory();
void sync();
setInterval(() => { if (!document.hidden) void sync(); },60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) void sync(); });
