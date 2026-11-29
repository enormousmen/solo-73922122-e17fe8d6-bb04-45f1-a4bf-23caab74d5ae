# 运单扫描维护 · 对账报表长读事务与 WAL 截断

Flask + SQLite（WAL）演示/运维小工具：值班员维护运单扫描记录，同时观察“打开的报表用长读事务占住 WAL，导致 `PRAGMA wal_checkpoint(TRUNCATE)` 受阻”的完整过程。

## 功能

- **维护页 `/`**
  - 实时显示 `journal_mode`、WAL 文件大小、主库大小、扫描记录数、占用 WAL 的报表数。
  - “立即尝试截断”按钮执行 `PRAGMA wal_checkpoint(TRUNCATE)`，原样展示 SQLite 返回的 `(busy, log, checkpointed)`、WAL 前/后字节数与耗时。
  - 打开/解除/关闭报表，查看当前所有报表状态。
  - 补录扫描（独立写连接）与更正扫描（版本 +1，写入审计表）；列表下方可直接点行载入更正表单。
- **报表页 `/reports/<token>`**
  - 打开时建立一条长读事务并记录快照；分页报表按运单扫描时间排序（最新/最早可选）。
  - 每次翻页展示“第 x / y 页”，页内行序与内容以打开报表时为准。
  - “解除报表对 WAL 的占用”按钮：正常解除后读事务回滚、连接关闭，随即尝试截断并显示结果；可勾选“模拟解除途中失败”，失败后报表、快照与当前页不变，WAL 仍被占用，可重试。解除支持延迟（0.3/0.8/1.5s），便于在两个标签页间制造交错。
  - “关闭报表”丢弃快照；重新打开报表即可看到期间已提交的补录/更正。**关闭不等待任何在途解除延迟**：若另一标签页的解除仍在延迟中，关闭立即生效，旧解除到点后发现报表已关闭，会跳过 `wal_checkpoint(TRUNCATE)`（保留关闭后补录产生的 WAL），返回 `superseded_by_close=true`，且不覆盖关闭记录；报表页提示“报表已关闭”。即使旧解除已先完成截断，其迟到结果也不会盖掉关闭记录。
- **API**（均可直接用 curl 驱动，见下）：
  - `GET /api/health`、`GET /api/state`
  - `POST /api/checkpoint`
  - `POST /api/scans`、`POST /api/scans/<id>`
  - `POST /api/reports`、`GET /api/reports`、`GET /api/reports/<token>`
  - `GET /api/reports/<token>/pages/<n>`、`POST /api/reports/<token>/next|prev`
  - `POST /api/reports/<token>/release`（`{"simulate_failure": true, "delay_ms": 300}`）、`POST /api/reports/<token>/close`

## 设计要点

- **WAL 占用是真实的长读事务**：报表持有的 SQLite 连接执行 `BEGIN` 后保持不提交；在 WAL 模式下这个读事务会阻止 `wal_checkpoint(TRUNCATE)`，SQLite 返回 `busy=1`。
- **快照一致性有两层**：报表打开时把有序结果集读入内存作为兜底快照；报表未解除时每页都通过那条读事务查询（`served_from=wal-read-transaction`），解除后同一快照从内存分页（`served_from=memory-snapshot`），因此解除前后行序和内容完全一致。
- **`wal_autocheckpoint=0`**：关闭自动检查点，WAL 的增长和截断结果才可复现。因此刚打开报表、WAL 还是 0 字节时不会受阻；补录/更正产生新帧后，报表下一页读取会钉住这些帧，随后的截断即返回 busy。
- **截断使用 300ms busy_timeout**：受阻时值班员约 0.3 秒内看到 `busy=1`，而不是卡住数秒。
- **写入串行化**：所有写操作与检查点走同一把线程锁；外部进程持写锁时补录返回 503 提示稍后重试，不影响已打开报表。
- **报表注册表在进程内存**：所以容器以单 worker + 多线程（gunicorn gthread）运行；空闲超时（默认 30 分钟）自动关闭并释放 WAL，最多同时打开 8 份报表。
- **延迟解除与关闭的交错安全**：解除请求先登记 `release_in_flight` 再睡眠，期间另一标签页可以立即关闭同一报表。解除醒来后在报表锁内分两道关卡复核状态：截断前发现已关闭则完全跳过 `wal_checkpoint`（关闭后补录的 WAL 帧得以保留）；截断后才发现已关闭（关闭动作与截断在极窄窗口内重叠）则只携带原始 SQLite 结果返回，绝不写回 `last_release` 覆盖关闭记录。两种情况下响应都带 `superseded_by_close=true`，事件流记录 `release-superseded`，前端提示“报表已关闭”。模拟失败路径被关闭抢先时同样走该分支，不会在已关闭报表上追加 `release-fail` 事件。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000/
```

数据持久化在命名卷 `waybill-data`，首次启动自动建表并写入 23 条演示扫描记录。

常用环境变量（compose 已透传，可在 `.env` 中覆盖）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `APP_PORT` | `8000` | 宿主机端口 |
| `WAYBILL_DB_PATH` | `/app/data/waybills.db` | 数据库路径 |
| `REPORT_TTL_SECONDS` | `1800` | 报表空闲自动关闭时间，`0` 表示不超时 |
| `MAX_OPEN_REPORTS` | `8` | 同时打开的报表上限 |
| `DEFAULT_PAGE_SIZE` | `5` | 默认每页行数（1-50） |
| `SWEEP_INTERVAL_SECONDS` | `5` | 超时清理线程间隔，`0` 关闭 |
| `SEED_DEMO_DATA` | `true` | 空库时写入演示数据 |

停止 / 清空数据：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 连同数据卷一起删除
```

## 本地开发 / 测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
# 不进容器直接跑：
WAYBILL_DB_PATH=$PWD/data/waybills.db gunicorn --workers 1 --worker-class gthread --threads 8 wsgi:app
```

## curl 复现一遍

```bash
B=http://localhost:8000
TOK=$(curl -s -X POST $B/api/reports -H 'Content-Type: application/json' \
  -d '{"order":"newest","page_size":5}' | jq -r .token)

curl -s -X POST $B/api/scans -H 'Content-Type: application/json' \
  -d '{"waybill_no":"YD20261201001","scan_type":"揽收","location":"上海虹桥分拨中心","scanned_at":"2026-12-01 08:00:00","note":"值班补录"}'

curl -s -X POST $B/api/checkpoint | jq '.checkpoint'          # busy=1
curl -s $B/api/reports/$TOK/pages/2 | jq '.page.rows[].id'    # 仍是快照
curl -s -X POST $B/api/reports/$TOK/release -H 'Content-Type: application/json' \
  -d '{"simulate_failure":true,"delay_ms":300}' | jq '{ok,reason}'
curl -s -X POST $B/api/reports/$TOK/release -H 'Content-Type: application/json' \
  -d '{}' | jq '.checkpoint'                                  # busy=0, after_bytes=0
curl -s $B/api/reports/$TOK/pages/3 | jq '.page.rows[].id'    # 快照行序不变
curl -s -X POST $B/api/reports/$TOK/close | jq '.report.status'
```

## 两个标签页交错演示（延迟解除 vs 关闭）

1. 维护页打开一份报表，进入报表页 A；在维护页补录一条扫描（让报表真正钉住 WAL 帧）。
2. 报表页 A 把“解除延迟”选为 1.5s，点击“解除报表对 WAL 的占用”，按钮进入等待。
3. 另开标签页 B 打开同一份报表（或在维护页点该报表的“关闭报表”），立即点击“关闭报表”——关闭在 1 秒内返回，不等解除延迟结束。
4. 回到维护页再补录一条扫描（关闭后的补录）。
5. 标签页 A 的旧解除到点返回：页面提示“**报表已关闭**……已跳过 WAL 截断并保留关闭记录”，事件流依次为 `open → release-start → close → release-superseded`；维护页 WAL 大小不会被旧请求清零。
6. 对照：不交错时正常解除后，报表页仍可按打开时的快照继续翻页（`served_from=memory-snapshot`）；其他报表的翻页全程不受影响。

自动化交错测试见 `tests/test_release_close_interleave.py`（真实线程模拟两个标签页，含“截断已发生后关闭仍不被覆盖”的窄窗口用例）。
