# 济海追风 Wiki 维护说明

网站首页为实验室官网（源文件在 `site/`），原硬件学习导航位于 `/legacy-nav/`。Wiki 由 `content/wiki/` 内的 Markdown 文档生成。`recruitment`、`hardware`、`lab` 分别对应招新进度、硬件公告和实验室须知。

## 本地预览与发布

1. 安装 Node.js，运行 `npm ci`。
2. 运行 `npm run build`，静态网站输出到 `dist/`。
3. 用静态服务器预览 `dist/`，例如 `npx serve dist`。直接双击 HTML 文件无法正确测试以 `/` 开头的链接。
4. 从最新 `origin/main` 建批次分支和独立工作树；完成检查后推送该分支，向 `main` 发起 PR，交管理者审阅合并。Vercel 使用 `vercel.json` 中的构建命令和 `dist` 输出目录；先看预览部署，再按现有流程发布到正式环境。

## 更新内容

复制 [`content/wiki/_template.md`](content/wiki/_template.md) 到对应栏目，文件名使用英文小写字母、数字和短横线，例如 `training-update.md`。页面地址由栏目和文件名决定；发布后不要随意改名，以免旧链接失效。

每篇文档必须填写 `title`（标题）、`summary`（摘要）、`updated`（实际更新日期，`YYYY-MM-DD`）和 `order`（栏目内顺序）；`pinned` 是可选布尔值。招新主文档固定为 `content/wiki/recruitment/status.md`，其中 `stage` 同时显示在 Wiki 首页状态栏和正文的 `{{stage}}` 位置。更新招新进度时，还应核对正文中的下一步安排、时间地点及报名方式。

修改旧公告时更新 `updated`。过期公告可以保留原地址，在正文顶部注明“已结束”或“已作废”及替代信息。最近更新按日期取前五篇；新文档会自动进入栏目列表。

`npm run build` 会检查必要元数据、重复地址、站内页面链接及文内锚点。未知的时间、地点、联系人和规则写“待公布”，不要使用未经确认的信息。


## 官网内容与验证

- 培训日程、讲义、当前阶段和考核安排维护 `site/data/training-data.js`；开放调试时间与验收起始日期、值班时段分别填写。渲染器从数据读取教室与规则。
- 新闻只改 `site/data/news-data.js`，按事件日期倒序排列。构建脚本为首页和动态页生成静态新闻，禁用 JavaScript 时仍能阅读。
- `npm run build` 检查整站本地链接、资源、静态与数据生成的锚点，以及十个主页面的导航一致性。
- 本机安装 Playwright 和 Chromium 后运行 `npm run check:browser`：覆盖 1440 / 768 / 390 三种屏宽、浏览器生成的链接、当前规则、搜索筛选、打卡持久化、移动菜单、旧赛道链接跳转和无 JavaScript 新闻。可用 `SITE_QA_DIR` 指定截图和报告目录，`SITE_PREVIEW_URL` 指定待验收部署地址。

## 本机 CSDN 赛事追踪

培训中心下的 [赛事追踪](site/contest-watch.html) 复用已在本机运行的 info-hub，不迁移 SQLite、历史或 Bark 配置。

1. 在 info-hub 根目录双击 scripts/start_web_watch.cmd，保留命令窗口（默认端口 8765）。
2. 在本仓库执行 npm ci（首次）和 npm run build，再执行 npm run preview:watch（默认端口 4173）。
3. 打开 http://127.0.0.1:4173/contest-watch.html 。关闭浏览器不影响 info-hub；关闭其命令窗口会停止监控。站点预览窗口单独关闭。

预览服务只监听 127.0.0.1，仅转发指定监控接口，不向别的机器提供监控服务。公网部署使用独立的只读存档，不访问用户回环接口；不要提交监控数据库、凭据或推送配置。


## 访客只读页面

运行 npm run preview:visitor 后，可先在本机验证 http://127.0.0.1:4175/contest-watch.html 。抓取仍由原 info-hub 完成；访客查看的是服务器最新存档，网页每 60 秒自动读取，不会触发新抓取。普通静态构建没有云端接口时仅提示尚未同步。

- 访客模式物理分离：只读端口默认 4175，管理预览 4173 和 info-hub 8765 始终只在本机运行。访客端没有手动检查、添加、重命名、已读或 Bark 控件，也不能调用管理 API。
- 访客只显示 scripts/contest-watch-public-urls.json 中明确允许、仍启用开放许可归档且已有正文记录的赛事条目。私有自加条目、检查日志、个人未读状态、Bark 配置均不返回。
- 默认只监听 127.0.0.1，不修改防火墙。局域网共享时，可在运行访客命令前把环境变量 WATCH_VISITOR_BIND 设为这台电脑的局域网 IPv4；访问地址为该 IPv4 加端口 4175。可选 WATCH_VISITOR_HOSTS 是逗号分隔的确切 Host 值，不支持通配。
- 若要跨网络访问，可另设 HTTPS 反向代理到 127.0.0.1:4175（改写 Host 为 127.0.0.1:4175，或者在 WATCH_VISITOR_HOSTS 中指定对外域名），不要转发 4173 或 8765。电脑需保持开机、联网，并运行抓取和访客两个进程。

## 官网公网追踪：本机抓取、只读存档上传

`/contest-watch.html` 的线上版本通过同源的 `/api/contest-feed` 读取赛事存档。管理页、Bark 配置、本机已读、SQLite 和检查日志不会部署到 Vercel，本机也不用开放任何入站端口。电脑离线时，访客仍可打开最后一次成功同步的存档。

1. 仓库管理员审核合并后，在现有 Vercel 项目连接一个**专用 Private Blob Store**，并确认生产部署面向公众。连接后将项目的 Blob 凭证配置保留在 Vercel 的服务端环境，不要放进页面或仓库。
2. 本机保留 info-hub 和此仓库的访客服务（`npm run preview:visitor`）运行；执行 `npm ci` 更新依赖。可先运行 `npm run publish:watch -- --dry-run` 检查允许公开的数据量，不会上传。
3. 只在本机发布终端配置专用存储的 `WATCH_BLOB_READ_WRITE_TOKEN` 环境变量（私下配置，不要发到聊天或提交）。运行 `npm run publish:watch -- --once` 做首轮上传，随后用 `npm run publish:watch -- --loop` 每 60 秒检查一次存档变化。CSDN 抓取仍按原 info-hub 周期。
4. 通过官网 `/contest-watch.html` 验证目录、正文和更新时间；检查 `/api/contest-feed` 拒绝 POST。存档对象按内容去重，目录索引最后更新；同步失败会保留上次在线记录。云端缓存传播可能有约一分钟延迟。
5. 如需撤下某篇，修改 `scripts/contest-watch-public-urls.json` 后重新部署并同步；公网接口只返回允许列表中的文章。存储中已有的旧对象不会自动删除，由管理员按保留要求在专用存储中清理。

## 公开讲义

第三次软件培训提供交互式 HTML 和 PDF；第四次提供公开 PDF，其排版源在 `content/lectures/`。发布副本须按公开范围移除个人信息和内部影像，教学真源由材料工作区维护。

从本机材料工作区准备公开副本后，再生成第四次 PDF（Playwright 和 Chromium 为本机排版工具，不参与 Vercel 构建）：

```sh
python3 scripts/prepare-lectures.py --source-root <材料工作区路径>
node scripts/render-lecture.mjs content/lectures/sw-training-4.html site/assets/docs/sw-training-4.pdf
```

PDF 发布前须逐页渲染检查、提取文字扫描个人信息，并确认考核页与当前通知一致。未经核实的录播保留官方号获取渠道，不填写猜测的视频地址。
