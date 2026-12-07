# 赛事追踪迁移：在 Linux 服务器运行

此目录是**待审查的源代码**，不包含数据库、抓取历史、日志、个人配置或凭据。评审基线：济海追风仓库 PR #5，提交 75c4369。部署使用 Python 3.11+、Node.js 20+ 及 systemd（如 Ubuntu/Debian）。不要在审核前部署到现有生产环境。

- **8765，仅本机**：抓取、缓存正文与增删记录、自动／手动检查、私人管理和 Bark。自动抓取沿用北京时间 08:00–22:00，每 30 分钟一次，同域限速和重试规则不变。
- **4175，仅本机**：用原官网风格展示访客只读目录、原文、更新记录。无写接口，不提供已读数据、检查日志或 Bark 设置。页面每 60 秒读取一次已入库的内容，不会触发抓取。
- **持久化**：/var/lib/contest-watch/watch.sqlite3，部署代码或重启服务均不覆盖。Bark 设置单独保存在同目录的 watch.bark.json。本次历史迁移不带 Bark 设置和旧通知队列；可在新服务器的管理页重新配置。
- **现有 Vercel 官网（可选）**：由服务器向专用 Private Blob 主动同步已有的公开快照，无需开放 8765/4175 的入站端口。若改用服务器上的独立 HTTPS 访客地址，只反代 4175，并将反代 Host 设置为 127.0.0.1:4175；不要转发 8765。

## 1. 准备服务器代码

审核后将含本目录的仓库放到 /opt/heu_smart_car。如只使用本目录，也可以独立运行 Python 管理页；整站访客页和官网同步脚本来自仓库根目录。

~~~sh
cd /opt/heu_smart_car
npm ci
npm run build
cd /opt/heu_smart_car/server/contest-watcher
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin contest-watch
sudo install -d -m 0700 -o contest-watch -g contest-watch /var/lib/contest-watch
~~~

服务账户已存在则跳过 useradd。保持代码对服务账户只读。若部署路径或 Node 路径不同，修改单元的绝对路径；默认调用 /usr/bin/node。

## 2. 二选一：恢复旧数据／新建空库

**迁移旧历史**：正式切换时先停旧电脑的抓取与云端同步，再导出一次并核对 SHA-256。用 SFTP/SCP 将备份传到服务器私人目录，不要放进 Git 或站点根目录。仅在首次安装且目标没有数据库时执行：

~~~sh
sudo test ! -e /var/lib/contest-watch/watch.sqlite3 && \
  sudo install -m 0600 -o contest-watch -g contest-watch \
  "$HOME/watch-history.sqlite3" /var/lib/contest-watch/watch.sqlite3
~~~

**不要历史**：仅导入目录。若服务器已有数据库，勿覆盖；先停服务并备份目标，再单独处理。

~~~sh
sudo test ! -e /var/lib/contest-watch/watch.sqlite3 && \
  sudo -u contest-watch .venv/bin/python -m src.watch --db \
  /var/lib/contest-watch/watch.sqlite3 --import-catalog config/watch_smartcar22.json
~~~

导出器用 SQLite 在线快照读取原库，再重建目录、版本、检查日志三张表，保留原文、历史增删、时间和已读。不会复制 Bark 配置文件、已发送状态或待发送队列。拒绝覆盖已存在的输出，拒绝在 Git 工作区内导出。以下命令在 Windows 解压后的 contest-watcher 目录运行，先建立私人输出目录，路径按实际调整：

~~~powershell
& 'E:\info-hub\.venv\Scripts\python.exe' -m tools.export_history --source 'E:\info-hub\runs\web-watch\watch.sqlite3' --output 'E:\path-to-private-backups\watch-history.sqlite3'
~~~

## 3. 启动、验收与管理

~~~sh
sudo install -m 0644 systemd/contest-watcher.service systemd/contest-visitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now contest-watcher.service contest-visitor.service
sudo systemctl status contest-watcher.service contest-visitor.service
curl -f http://127.0.0.1:8765/api/schedule
curl -f http://127.0.0.1:4175/__view/api/watches
~~~

远程管理走 SSH 隧道。管理端校验 Host 和 Origin，映射两端都使用 8765。如果旧电脑同一端口仍运行，先关闭旧的抓取服务，避免重复抓取和发送。另加 4175 可在同一浏览器验证服务器的访客版。

~~~sh
ssh -N -L 8765:127.0.0.1:8765 -L 4175:127.0.0.1:4175 SERVER_USER@SERVER_HOST
# 本机浏览器访问 http://127.0.0.1:8765/watch/csdn 或 http://127.0.0.1:4175/contest-watch.html
~~~

## 4. 可选：同步到现有公网官网

先让仓库管理员合并、部署 PR 并连接专用 Private Blob Store。先执行试跑以核对允许列表；此命令不上传：

~~~sh
cd /opt/heu_smart_car
npm run publish:watch -- --dry-run
~~~

管理员在服务器创建权限 0700 的 /etc/contest-watch 目录和权限 0600 的 /etc/contest-watch/publisher.env，只在该文件中配置 WATCH_BLOB_READ_WRITE_TOKEN；不要把实际值提交或发送到聊天。旧服务器的同步须在本服务启动前停止。服务启动会立即尝试上传允许公开的存档，随后每分钟检查一次。

~~~sh
sudo install -m 0644 server/contest-watcher/systemd/contest-publisher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now contest-publisher.service
sudo journalctl -u contest-publisher.service -n 30
~~~

打开官网 /contest-watch.html 验证目录、正文和历史；不要把管理端接到公网。回退时先停 contest-publisher、contest-visitor、contest-watcher，保留 /var/lib/contest-watch 数据目录。云端最后一次成功同步的存档不因停本服务被删除。
