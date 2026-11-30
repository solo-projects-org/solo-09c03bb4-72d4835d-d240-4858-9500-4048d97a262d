# 降噪铺装试验 · Holm 判定与检验单撤回系统

降噪铺装试验结果发布后，统计员需要核对「撤回的检验单会影响哪些路段」。
本应用把试验 CSV 导入 SQLite 并**固定原表**，用 **Holm 逐步拒绝法**在
**α = 0.05** 下判定各路段，并把每次「检验单撤回 + 勘误」作为一笔原子记录入账。
统计员拿到检验单号时，可在网页**按单查现行判定**——由库内查单索引直接生成，
不做整表重算。

## 业务规则与实现口径

1. **原表固定**：CSV 仅可导入一次（路段编号唯一、一检验单可涵盖多段路、
   每段一个单侧 p 值）。重复导入返回 409，撤回流程从不写 `segments` 表。
2. **Holm 校正（缺测仍计入总数）**：原检验总数 `m` 永远等于原表行数。
   被撤回的路段视为**缺测**，其 p 值不参与排序检验，但仍计入 `m`；
   第 j 个有效 p 值（j 只在有效 p 值中排序）的阈值为 `α/(m−j+1)`。
3. **现行判定**：首页按当前全部勘误实时重算，展示每段的序位、阈值与
   显著 / 不显著 / 缺测状态。
4. **按单查现行判定（查单索引）**：`/sheets/<单号>/judgment`（网页）与
   `/api/sheets/<单号>/judgment`（JSON）只读取**本单路段 + 查单索引**，
   每段仍显示按全试验计算的 Holm 序位、阈值与判定，缺测照旧，
   同 p 值仍按原表行序。索引结构（见下文「查单索引设计」）保证：
   - 取每段序位所读的索引记录数 **至多随总路段数对数增长**（Fenwick 前缀和，
     O(log N) 条）；
   - 撤单更新索引时只改写 **O(log N) 个索引节点**，仍参检路段的序位和阈值
     **不逐行写回**（它们本就不落库，查询时现算）；
   - 每次查单在一个显式只读事务内完成，**取同一已提交状态**（WAL 快照）；
   - 撤单与供查单的统计状态在**同一事务**内生效，写入失败整体回滚，
     查单结果照旧。
5. **撤回以入账前判定为基准**，勘误中分两类列出不再显著的路段：
   - **因证据撤回**：本单覆盖、入账前为显著的路段（入账后变缺测）；
     入账前已不显著的同单路段单独列示，不混入该清单。
   - **因校正结果改变**：证据保留、仅因 Holm 重算而由显著变不显著的路段，
     附入账前后的序位与阈值对比。
6. **撤回与勘误一并生效，失败沿用上次判定**：整笔操作（勘误入库 + 查单索引
   更新）在一个 SQLite 事务内完成；任何异常都回滚，已发布的判定与勘误台账
   保持不变。
7. **重复撤回返回原勘误**：同一检验单号再次撤回时直接返回首条勘误
   （`duplicate=true`），不新增记录；旧勘误可按检验单号回查
   （页面 `/sheets/<单号>` 或 API `/api/sheets/<单号>`）。
8. 每条勘误保存**入账前/入账后全量快照**，供审计核对。
9. **现有库可直接升级**：启动时自动建索引表并从现有 `segments` /
   `withdrawals` 重建索引（含重放已入账勘误），全表查询、JSON API 与
   勘误回查保持不变。

## 查单索引设计

索引与业务数据同库（`app/holm_index.py`，建表见 `app/schema.sql`）：

| 表 | 作用 |
|---|---|
| `holm_positions` | 静态全序：`segment_id → pos`，按 `(p_value, row_order)` 排列，同 p 值保持原表行序；导入时一次写入，之后不改 |
| `holm_bit` | 参与计数的 **Fenwick 树**：序位 = 前缀和，读 O(log N) 条记录 |
| `holm_seg` | **懒传播线段树**：叶子存 `R_i − rank_i`（`R_i` 为该 p 值仍不通过的最高序位，建索引时用与全表完全相同的浮点比较式 `p > α/(m−r+1)` 二分求得）；叶子 ≥ 0 即该序位不通过，最左失败叶即 Holm 逐步拒绝的截止位置 |
| `holm_meta` | `m`（固定检验总数）与 `α` |

- **查单**：本单 k 个路段各做 2 次 Fenwick 前缀和（序位 + 是否缺测），
  线段树自根向下走一次取截止序位；合计每段 O(log N) 条索引记录，
  只读不写，整体包在一个只读事务里（同一已提交快照）。
- **撤单**：每个被撤路段 = 1 次 Fenwick 更新 + 1 次后缀区间加（后续路段
  序位整体 −1）+ 1 次叶子摘除，共 O(log N) 个索引节点写入；
  与勘误 INSERT 同事务提交或回滚。
- **升级**：`init_db` 在启动时检查 `holm_meta`，缺失则从现有数据重建并
  重放勘误，单事务完成，多 worker 并发启动安全（`BEGIN IMMEDIATE` +
  busy timeout）。

## 目录结构

```
app/
  __init__.py     Flask 工厂、HTML 路由与 JSON API
  holm.py         Holm 逐步拒绝校正（纯函数，可独立测试）
  holm_index.py   查单索引：Fenwick 树 + 懒传播线段树 + 按单查判定
  importer.py     CSV 解析与严格校验（中英文表头均可）
  services.py     固定导入、撤回+勘误+索引事务、快照对比、台账查询
  db.py schema.sql SQLite 连接（WAL）、建表脚本与旧库升级
  templates/ static/  网页（含 sheet.html 查单页）
sample/trial_sample.csv   可直接试跑的 8 路段样例
scripts/selftest.sh       真实 HTTP 端到端试跑脚本（含撤单前后查单）
tests/                    pytest 用例（23 个）
Dockerfile docker-compose.yml
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
# 网页「导入原表」上传 sample/trial_sample.csv（容器内也挂载在 /sample）
```

数据保存在命名卷 `sqlite_data` 中；清空重来：

```bash
docker compose down -v && docker compose up --build
```

### 演示：撤单前后查单

```bash
# 导入样例（也可在网页上传）
curl -X POST http://localhost:8000/api/import -F "csv_file=@sample/trial_sample.csv"

# 撤单前查 S2：R004 序位 4、阈值 0.01、显著
curl -s http://localhost:8000/api/sheets/S2/judgment | python3 -m json.tool

# 撤回 S1（勘误与查单索引同一事务生效）
curl -X POST http://localhost:8000/api/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"sheet_no":"S1","reason":"仪器校准异常，S1 单作废"}'

# 撤单后再查 S2：R004 序位变 1、阈值 0.00625、因校正重算变不显著
curl -s http://localhost:8000/api/sheets/S2/judgment | python3 -m json.tool

# 被撤的 S1 本单查询：各段缺测；旧勘误仍可按单号回查
curl -s http://localhost:8000/api/sheets/S1/judgment | python3 -m json.tool
curl -s http://localhost:8000/api/sheets/S1 | python3 -m json.tool
```

网页端：首页「按检验单号查现行判定」输入单号即可，无需整表重算；
返回 JSON 中的 `index_reads` 展示本次查单实际读取的各类索引记录数。

## 本地运行（无 Docker）

```bash
pip install -r requirements.txt
export FLASK_APP=app
flask run --port 8000            # 默认数据库 data/noise_trial.db
flask reset-db                   # 清空原表与勘误，重新建库
```

## 一键试跑

```bash
# 方式一：自动化测试
pytest -q

# 方式二：起真实服务走完整 HTTP 流程（导入→判定→撤回→重复撤回→再撤回→单号回查→失败保护）
bash scripts/selftest.sh
```

样例（m=8）预期行为：

| 阶段 | 显著路段 | 缺测 | 说明 |
|---|---|---|---|
| 入账前 | R001–R004 | 0 | 阈值 0.00625、0.00714、0.00833、0.01000 |
| 撤回 S1 | 无 | R001–R003 | R004 因重算（新首位阈值 0.00625，p=0.007）变不显著 |
| 再撤回 S2 | 无 | R001–R005 | R004/R005 入账前已不显著，归入「证据撤回（不显著）」 |

## JSON API（便于核对/集成）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/state` | 现行 Holm 判定（含 m、缺测数、每段序位/阈值/状态） |
| GET | `/api/sheets/<sheet_no>/judgment` | **按单查现行判定**（查单索引，含 `index_reads` 索引读取量） |
| POST | `/api/import` | 上传字段 `csv_file` 导入并固定原表 |
| POST | `/api/withdraw` | JSON `{sheet_no, reason}`，撤回+勘误+索引原子入账 |
| GET | `/api/withdrawals` | 勘误台账 |
| GET | `/api/withdrawals/<id>` | 单条勘误（含两份快照与两类清单） |
| GET | `/api/sheets/<sheet_no>` | 按检验单号回查旧勘误 |

网页路由：`/`（全表现行判定）、`/sheets/<单号>/judgment`（按单查判定）、
`/import`、`/withdrawals`、`/withdrawals/<id>`、`/sheets/<单号>`（勘误回查跳转）。

## 已实现功能

- CSV 严格校验（表头别名、BOM/空白容错、编号唯一、p 值范围、行列数），
  校验失败不写入任何数据；
- 原表一次导入后冻结，重复导入 409 拒绝；
- Holm 逐步拒绝法，m 固定为原检验总数，缺测不计入排序但计入 m；
- **按检验单号查现行判定**：网页 + JSON API，只读本单路段与查单索引，
  每段序位读取 O(log N) 条索引记录；判定口径与全表重算完全一致
  （缺测照旧、同 p 值按原表行序）；
- 查单索引（Fenwick 树 + 懒传播线段树）随撤单在同一事务内更新，
  仍参检路段的序位/阈值不逐行写回；每次查单读取同一已提交快照；
- 撤回事务化，勘误区分「证据撤回（显著/不显著）」与「校正变化」两类，
  保留前后快照与序位/阈值对比；
- 重复撤单幂等返回原勘误；支持按单号回查；
- 现有数据库启动时自动升级（建索引表、重放勘误），全表查询、JSON API、
  勘误回查均保留；
- 网页现行判定、按单查判定、导入、撤回表单、台账与勘误详情页；
- Docker Compose 一键启动，SQLite 持久化卷，WAL 支持多 worker。

## 实测结果（本环境）

- `pytest -q`：**23 passed**——原有 11 项（基准 Holm、两类清单、m 固定、
  重复撤单幂等、单号回查、失败回滚沿用上次判定、HTML 渲染、并列 p 确定性
  序位）全部保持通过；新增 12 项覆盖：
  查单与全表逐段一致（撤单前后、随机化 150 段 × 12 次撤单回归）、
  缺测照旧、并列 p 行序、未知单号 404、未导入 404、查单页渲染、
  序位索引读取量对数有界（N=256→4096 实测 43→59 条）、
  撤单索引更新非逐行（N=5000 撤 4 段仅写 246 条索引记录，逐行写回需 5000 条）、
  只读快照隔离（撤单提交后旧快照仍读旧状态，新快照读新状态）、
  索引写入失败回滚后查单结果照旧、旧版库就地升级（含已入账勘误重放）
  及升级后再撤单；
- `scripts/selftest.sh`：真实 HTTP 全流程通过——撤单前查 S2（R004 序位 4、
  显著），撤 S1 后再查 S2（R004 序位 1、阈值 0.00625、不显著），
  查被撤的 S1 各段缺测，重复撤回返回 id=1 原勘误，未知单号查单 404；
- gunicorn 双 worker 真实启动（Docker 同款命令）走通导入→查单→撤单→查单；
  4 线程并发对同一旧库执行升级无锁错误、结果一致；
- `flask reset-db` / `show-db` 正常；`gunicorn --check-config wsgi:app` 通过；
  compose YAML 校验通过。

## 未完成项 / 约束

- 本环境未安装 Docker，镜像未在本机实际构建（Dockerfile/compose 已按
  python:3.11-slim + gunicorn 编写并通过配置检查；同等命令的 gunicorn
  双 worker 流程已在本机实测），需在有 Docker 的环境按上文步骤验证；
- 无登录鉴权与操作人审计字段（当前为单机统计员工具，勘误记录仅含时间戳与原因）；
- 不支持「撤销一次撤回」：勘误只追加；如需重来使用 `flask reset-db` 清库；
- 撤回以整个检验单为单位，不支持单内部分路段撤回；
- 并发撤不同单号时后提交者可能基于稍早基准入账（SQLite 单写者串行化，
  结果仍一致；单机工具场景可接受），未做跨请求长事务。
