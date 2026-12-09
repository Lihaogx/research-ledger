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
