# 展柜照度标尺对齐 — 班次执行包（shift-handoff）

本目录是按班次指令完成「参考读数更正 → 重拟合分位标尺 → 新尺获批 → 柜上原签读数双尺比对 →
留签/换签 → 补测 → 换签单生命周期 → 每柜回读」的完整证据与结果包。

## 一句话结论

42 个柜位：**12 柜留签**（其中 4 张晨间未领草稿单随 R2 撤回）、**10 柜已按 R1 单实贴并回执、
R2 重判合格**、**14 张未领 R1 单已改派 R2（同单号）**、**6 柜先补测后由 R2 新单派工未领**；
无重复派单。最终每柜实贴签与待换状态见 [`readback.csv`](./readback.csv) 与
[`cabinet-label-readback.md`](./cabinet-label-readback.md)（含全量 42 行回读表）。

## 目录

| 路径 | 内容 |
|---|---|
| `cabinet-label-readback.md` | 主报告：真实执行链路、规则、量程、汇总、订单处置、42 柜全量回读表 |
| `readback.csv` | 机器可读的每柜回读（实贴照度签/实贴尺/回执/最新尺判定/单号/待换状态） |
| `data/gallery-lux-transfer-n32.csv` | D0：种子 752 的 180 行更正参考观测（与已入库批次 SHA-256 一致 `c8edaeca…`） |
| `data/gallery-lux-transfer-n32-extended.csv` | D1：D0 + 12 个外量程补测测点 = 192 行（SHA `13bc26ce…`） |
| `data/supplement-measurements.csv` / `supplement-meta.json` | 12 个补测测点及灯档/原因 |
| `data/cabinets-register.csv` | 42 柜台账：原签读数、R1/R2 判定、实贴状态、最终处置 |
| `artifacts/` | 真实 API 产物：R1/R2 run 详情、审核记录、release JSON/CSV、lighting-scale 视图、D0/D1 批次、audit  trail |
| `ledger/scale-specs.json` | R0 旧单比例尺、R1、R2 的 k/量程/全部结点与 run/审核元数据 |
| `ledger/decisions-r1.csv` / `decisions-r2.csv` | 每柜双尺换算明细与判定 |
| `ledger/orders.csv` | 34 张换签单终态（4 撤回 / 10 回执关闭 / 14 改派待领 / 6 补测新单待领） |
| `ledger/field-roster.csv` | 固定种子的领单/回执/未领派工名册 |
| `ledger/events.jsonl` | 122 条订单生命周期事件（创建/派单/领单/回执/重判/改派/撤回/补测） |
| `ledger/summary.json` | 计数与 run/审批时间锚点 |
| `scripts/shift_api.py` | R1：登录、核对 D0、带 Idempotency-Key 提交+重试、轮询、reviewer 批准、取 release |
| `scripts/phase2_supplement_r2.py` | 生成补测、导入 D1、提交 R2（同键重试）、reviewer 批准、取 release |
| `scripts/reconcile_and_readback.py` | 确定性台账引擎：双尺判定 + 订单状态机 + 全部 CSV/JSONL/报告（可重跑，输出逐字节稳定） |

## 真实服务执行方式（本环境无 docker CLI，已用等价本地进程）

- PostgreSQL 15 服务端二进制从 Debian bookworm 包解包至 `/home/node/local/root-pg`，
  `initdb` 后监听 `127.0.0.1:17771`，库/角色 `lab/lab`；
- Redis 7.0.15 以 multicall 二进制软链启动于 `127.0.0.1:6379`；
- 后端用 `/opt/solo2611/python/bin/python`（含 fastapi/psycopg/redis/numpy/scipy）运行
  `uvicorn src.app:app --port 18271`（`SEED_DEMO=true`，JWT/口令见仓库 `.env.example`），
  并启动 `python -m src.worker`；迁移与种子由 lifespan/seed 完成。
- 健康检查：`curl http://127.0.0.1:18271/healthz` → `healthy`。

复现三条脚本（环境变量见 `/home/node/shift-env.sh`）：

```bash
source /home/node/shift-env.sh
/opt/solo2611/python/bin/python -I scripts/shift_api.py
/opt/solo2611/python/bin/python -I scripts/phase2_supplement_r2.py
/opt/solo2611/python/bin/python -I scripts/reconcile_and_readback.py
```

R1 run `9c156626-47be-4592-ae38-4d71f1695aa5`（MAE 0.3005，19:59:53Z approve）；
R2 run `7ed1a0a9-9eb0-4ac1-baac-4bcfeefac40b`（MAE 0.2437，20:01:53Z approve，最新获批尺）。

## 判定口径（与班次指令逐条对应）

- 原签读数 `L` = 旧尺 R0（每厅过原点单比例 k，拟合段同算法 4/5 切分）对柜位表读的换算值，0.1 lux 落签；
- 留签 iff `L` ∈ R0 与 Rv 校准输入量程 且 `|F_Rv(L)−F_R0(L)| ≤ 2 lux`；否则换签；
- `L` 超出新尺量程 → 补测 → 扩展批重拟合 R2 → 以 R2 重判；
- 未领单：R2 留签则撤回，仍换签则**同单号改派** R2 规格；已领单照单贴，回执后按实贴 R1 值与 R2 重判；
- 所有单号/幂等键由柜号+尺版本+批次派生；脚本重跑不产生重复单（已两次运行 diff 验证一致）。

> 边界说明：任务环境只提供标尺服务仓库与确定性合成观测，未提供独立柜位/订单存储。
> 36 柜取自 R1 的 36 个真实留出比对记录，6 个外量程柜位与 12 补测测点由仓库 `fixture.py`
> 同款物理模型固定种子生成；领/回执名册为固定种子的确定性台账策略，全部落盘可审计。
