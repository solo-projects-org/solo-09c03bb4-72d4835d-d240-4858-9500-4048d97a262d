# 降噪铺装试验 · Holm 判定与检验单撤回系统

降噪铺装试验结果发布后，统计员需要核对「撤回的检验单会影响哪些路段」。
本应用把试验 CSV 导入 SQLite 并**固定原表**，用 **Holm 逐步拒绝法**在
**α = 0.05** 下判定各路段，并把每次「检验单撤回 + 勘误」作为一笔原子记录入账。

## 业务规则与实现口径

1. **原表固定**：CSV 仅可导入一次（路段编号唯一、一检验单可涵盖多段路、
   每段一个单侧 p 值）。重复导入返回 409，撤回流程从不写 `segments` 表。
2. **Holm 校正（缺测仍计入总数）**：原检验总数 `m` 永远等于原表行数。
   被撤回的路段视为**缺测**，其 p 值不参与排序检验，但仍计入 `m`；
   第 j 个有效 p 值（j 只在有效 p 值中排序）的阈值为 `α/(m−j+1)`。
3. **现行判定**：首页按当前全部勘误实时重算，展示每段的序位、阈值与
   显著 / 不显著 / 缺测状态。
4. **撤回以入账前判定为基准**，勘误中分两类列出不再显著的路段：
   - **因证据撤回**：本单覆盖、入账前为显著的路段（入账后变缺测）；
     入账前已不显著的同单路段单独列示，不混入该清单。
   - **因校正结果改变**：证据保留、仅因 Holm 重算而由显著变不显著的路段，
     附入账前后的序位与阈值对比。
5. **撤回与勘误一并生效，失败沿用上次判定**：整笔操作在一个 SQLite 事务内
   完成；任何异常都回滚，已发布的判定与勘误台账保持不变。
6. **重复撤回返回原勘误**：同一检验单号再次撤回时直接返回首条勘误
   （`duplicate=true`），不新增记录；旧勘误可按检验单号回查
   （页面 `/sheets/<单号>` 或 API `/api/sheets/<单号>`）。
7. 每条勘误保存**入账前/入账后全量快照**，供审计核对。

## 目录结构

```
app/
  __init__.py     Flask 工厂、HTML 路由与 JSON API
  holm.py         Holm 逐步拒绝校正（纯函数，可独立测试）
  importer.py     CSV 解析与严格校验（中英文表头均可）
  services.py     固定导入、撤回+勘误事务、快照对比、台账查询
  db.py schema.sql SQLite 连接（WAL）与建表脚本
  templates/ static/  网页
sample/trial_sample.csv   可直接试跑的 8 路段样例
scripts/selftest.sh       真实 HTTP 端到端试跑脚本
tests/                    pytest 用例（11 个）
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
| POST | `/api/import` | 上传字段 `csv_file` 导入并固定原表 |
| POST | `/api/withdraw` | JSON `{sheet_no, reason}`，撤回+勘误原子入账 |
| GET | `/api/withdrawals` | 勘误台账 |
| GET | `/api/withdrawals/<id>` | 单条勘误（含两份快照与两类清单） |
| GET | `/api/sheets/<sheet_no>` | 按检验单号回查旧勘误 |

## 已实现功能

- CSV 严格校验（表头别名、BOM/空白容错、编号唯一、p 值范围、行列数），
  校验失败不写入任何数据；
- 原表一次导入后冻结，重复导入 409 拒绝；
- Holm 逐步拒绝法，m 固定为原检验总数，缺测不计入排序但计入 m；
- 撤回事务化，勘误区分「证据撤回（显著/不显著）」与「校正变化」两类，
  保留前后快照与序位/阈值对比；
- 重复撤单幂等返回原勘误；支持按单号回查；
- 网页现行判定、导入、撤回表单、台账与勘误详情页；
- Docker Compose 一键启动，SQLite 持久化卷，WAL 支持多 worker。

## 实测结果（本环境）

- `pytest -q`：**11 passed**（含基准 Holm、两类清单、m 固定、
  重复撤单幂等、单号回查、失败回滚沿用上次判定、HTML 渲染、并列 p 确定性序位）；
- `scripts/selftest.sh`：真实 HTTP 全流程通过——撤回 S1 后 R004 由显著变为
  不显著（校正变化），重复撤回 S1 返回 id=1 原勘误且 `duplicate=true`，
  再撤回 S2 后缺测 5、`total_tests` 始终为 8，不存在的单号返回 400 且状态不变；
- `gunicorn --check-config wsgi:app` 通过；compose YAML 校验通过。

## 未完成项 / 约束

- 本环境未安装 Docker，镜像未在本机实际构建（Dockerfile/compose 已按
  python:3.11-slim + gunicorn 编写并通过配置检查），需在有 Docker 的环境验证；
- 无登录鉴权与操作人审计字段（当前为单机统计员工具，勘误记录仅含时间戳与原因）；
- 不支持「撤销一次撤回」：勘误只追加；如需重来使用 `flask reset-db` 清库；
- 撤回以整个检验单为单位，不支持单内部分路段撤回。
