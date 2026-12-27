# 实验台账

总览运行 `python3 client.py report`，单批次在 `report` 后加 ID。下文命令从仓库根目录运行。安装为 autoresearch-execution 技能后，将 `client.py` 替换为该技能的 `scripts/research_ledger.py`。UI 与 CLI 均读取 209 的统一报告。

Mac 双击 `打开实验台账.command` 可打开页面，常驻转发使用 `scripts/install-mac-tunnel.sh`。浏览器地址为 `http://127.0.0.1:18429/`。手动转发命令如下。

~~~sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18429:/home/lh/research-ledger/ledger.sock 209
~~~

## 启动与补登记

正式实验每批使用一个稳定 ID。复用已有实验清单，台账只保存其位置与执行摘要。发起任何新批次前准备 JSON，必填字段如下。

~~~json
{
  "id": "project-batch-date",
  "project": "项目",
  "title": "批次名",
  "purpose": "本批要验证的比较或问题",
  "hosts": ["59"],
  "task_plan": "配置与运行清单的位置、数据集与种子范围",
  "resources": {
    "任务清单": "59:/home/lh/project/run/manifest.json",
    "代码版本": "<revision>",
    "Codex 聊天": "codex://threads/<id>"
  }
}
~~~

用 CLI 调用 launch，先收到 209 回执，再在执行主机启动。后台或队列提交选择 submit。会等待完成的命令选择 foreground。命令参数在分隔符之后逐项传递，现有流水线可以用明确的 sh -c 命令。对同一批次的每台机器分别调用。相同机器上的启动重试先核对已有回执，用明确的新 attempt ID。已启动作业用 register 补登记，无需重新启动。

~~~sh
python3 client.py launch batch.json --host 59 --cwd /home/lh/project --mode submit -- ./submit.sh
python3 client.py register batch.json
python3 client.py report project-batch-date
~~~

日常分析先从报告定位阶段、未完成项、各机器的采集时间和最近变化，再按清单核对产物。Git 版本、种子、检查点和科学结论仍以项目的权威证据为准。

## 进度上报

209、58、59、60、247、248 会定时采集本账号的报告目录。受跟踪的执行命令可从 RESEARCH_LEDGER_REPORT 取得批次在该机器上的报告文件路径。队列启动器及其后代进程可原子写入 JSON。用 status（例如 running、blocked、failed、computed、verified、delivered）、stage、observed_at（UTC ISO 时间）与可取的 done、total、running、waiting、failed；可选 detail、signals（文本数组）、resources（标签到路径或链接）、tasks（含 id、label、status 的对象数组）。有显式队列阶段时，从实际队列和已完成产物取得数据。

更新证据或补登阶段可手工提交 JSON。未配置上报的主机由此提供进展，直到接通自动上报。

~~~sh
python3 client.py observe project-batch-date 59 snapshot.json
~~~

使用 report 核对完成状态。测试解锁、结果核验和交付分别按项目规定取证。

## 本地回执与历史保留

归档前先确认所有启动端都使用能查询归档索引的新版客户端。旧版启动器只检查散落的回执文件。请在保存回执的执行主机上运行，`--host` 填本机在台账中的 ID。命令通过现有的 209 报告接口核对状态，省略批次 ID 时检查本机登记的全部批次。

~~~sh
python3 client.py archive-receipts project-batch-date --host 59 --dry-run
python3 client.py archive-receipts project-batch-date --host 59 --older-than-days 30 --apply
python3 client.py archived-receipt project-batch-date initial
~~~

默认仅预览。只有指定 `--apply` 才会归档。默认要求整批回执和报告都已超过 30 天，各主机均已结束，本机终态已采集，启动锁空闲。失败或暂停的批次还需已解决、被替代或已归档。缺少结束回执、存在待运行任务、多个后台提交无法区分或进程仍在时保留原文件。输出数字为符合条件的回执数。

归档库 `~/.local/state/research-ledger/receipts_archive.sqlite3` 保存原始回执及本次归档时的批次报告。查询结果中的报告反映整批最后的状态。请随主机状态一起备份并保留该库，启动器依赖其中的批次和尝试 ID 防止重复执行。归档仅清理已核对的本机文件，不修改中央台账和实验产物。

中央台账的 `python3 ledger.py prune-history` 会直接精简历史。默认保留最近 30 天、每批最新 200 条、各来源首尾记录及阶段、状态、总量或失败数变化前后的记录。可用 `--keep-days` 和 `--keep-per-batch` 设置正整数。当前观测及其心跳单独保存。

采集器安装脚本默认保留 3 个版本，`--keep-releases` 至少为 1。当前版本、刚安装的版本、持有目录锁的版本及无法识别的目录受到保护。旧版采集器没有目录锁，首次升级请避开旧版采集时段。
