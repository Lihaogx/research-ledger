# 实验台账

六台服务器共用一份采集代码。浏览器和命令行读取 209 上同一份 SQLite 台账，可以按研究批次查看进度、执行回合、机器资源和待处置事项。

| 位置 | 数据流 |
| --- | --- |
| 58、59、60、247、248 | cron 每分钟执行已有的 `publish.sh`。本机 `probe.py <host>` 采集项目进度和整机资源，通过限定命令的 SSH 密钥交给 209 的 `ingest.py <host>`。 |
| 209 | `publish-local.sh` 每 90 秒上报本机数据。`research-ledger.service` 以用户身份运行 `ledger.py serve`，通过 `/home/lh/research-ledger/ledger.sock` 提供页面与 API。 |
| Mac | 浏览器通过 SSH 转发访问 `http://127.0.0.1:18429/`。仓库中的 `client.py` 和技能目录中的 `scripts/research_ledger.py` 使用相同 CLI，通过 SSH 直接调用 209。 |

## 本地开发与验证

需要 Python 3.8 或以上版本和 Bash。Node 仅用于前端检查。以下测试使用仓库内的临时数据库、Unix socket 和采集样例。

```sh
python3 -m unittest discover -s tests -v
node --check app.js
node --test tests/frontend.test.cjs
for f in scripts/*.sh publish-local.sh 打开实验台账.command; do bash -n "$f" || exit 1; done
git diff --check
```

在两个终端中分别运行以下命令，可查看本地空台账和健康端点。停止服务后可删除临时目录。

```sh
mkdir -p -m 700 .local-ledger
RESEARCH_LEDGER_DB=.local-ledger/ledger.sqlite3 python3 ledger.py serve --socket .local-ledger/ledger.sock
```

```sh
curl --unix-socket .local-ledger/ledger.sock http://localhost/healthz
curl --unix-socket .local-ledger/ledger.sock http://localhost/api/report
```

完整报告提供 ETag 和 gzip。SQLite 提交以及目录配置文件的替换会使缓存失效。没有新上报时，服务最多缓存 60 秒，以更新采集超时和滚动时间窗口。资源统计只计入实时采样。GPU 空闲表示利用率低于 5% 且计算进程列表为空，≥16 GiB 表示单卡剩余显存达到阈值。点击服务器卡片可切换机器筛选。

## 部署

从 Mac 的仓库根目录运行。默认先执行本地单元测试，再同步 209 代码、五台执行机的采集模块和已安装的 Mac 技能 CLI，最后重启 209 的用户服务并通过 Unix socket 检查健康状态。

```sh
scripts/deploy.sh --dry-run
scripts/deploy.sh
scripts/deploy.sh --server-only
scripts/deploy.sh --collectors-only --hosts "59 247"
```

`--dry-run` 在本地打印目标和文件清单。`--skip-tests` 跳过本地测试。`--sync-mac-skill` 可在部分部署时同时同步技能 CLI。执行部署需要可用的非交互式 SSH 主机别名、两端的 Python，以及 Mac 和 209 上的 rsync。

209 的同步清单仅包含后端、采集器、客户端、静态资源、`publish-local.sh` 和 `WORKFLOW.md`。执行机将三个模块写入按内容哈希命名的发布目录，校验 Python 语法后原子切换 `.collector-current`。原有 cron 继续使用原路径，已运行的新版采集器从其启动时的发布目录导入模块。

生产状态由所在主机保管。209 上的 `ledger.sqlite3*`、`ledger.sock`、`collector-key*`、`research_catalog.json`、`coverage.json` 和可选的 `allowed_hosts.json` 独立于部署清单。执行机保管 `sender-key*`、`known_hosts`、`publish.sh`、`reports/` 和 `attempts/`。`allowed_hosts.json` 使用 SSH 别名字符串数组，缺省允许上述六台主机。forced command 传入的主机别名决定上报身份。

## Mac 自动隧道

首次使用前确认 SSH 别名 `209` 的主机密钥和免交互认证已配置。关闭占用 18429 端口的手动 SSH 转发，再运行：

```sh
scripts/install-mac-tunnel.sh
```

用户 LaunchAgent 在登录后启动，断线后由 launchd 重新连接，重启间隔至少 10 秒。安装后请保留仓库路径，移动仓库后重新运行安装命令。双击 `打开实验台账.command` 会检查健康端点，必要时启动隧道，再打开浏览器。单次手动转发可运行 `scripts/tunnel.sh`。卸载使用 `scripts/install-mac-tunnel.sh --uninstall`。

## 批次与历史

登记、启动、上报和查看批次的命令及 JSON 示例见 [WORKFLOW.md](WORKFLOW.md)。同一批次与主机的阶段或计数变化立即入历史，仅信号或详情变化最短间隔为五分钟。需要压缩数据库中的旧历史记录时，在目标台账目录执行：

```sh
python3 ledger.py prune-history --keep-days 30 --keep-per-batch 200
```

命令在一个事务中删除符合条件的历史行，返回删除行数。最近 30 天、各批次最后 200 条、各来源首末记录，以及阶段、状态、分母和失败数变化前后的记录均保留。运行前可用 SQLite 在线备份保存当前数据库。
