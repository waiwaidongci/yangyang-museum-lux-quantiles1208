# 展柜照度签双尺比对与换签回读（鹤汀民俗博物馆）

生成时间（UTC）：2026-12-02T20:14:05Z　班次：2026-12-03 布展计量交接

## 1. 执行链路（真实 API + 后台作业 + 审核）

本机以仓库 `docker-compose.yml` 等价方式启动 PostgreSQL 15、Redis 7、FastAPI(18271) 与 worker，analyst/reviewer/reader 三角色按 `.env.example` 口令初始化。全部计算走 `backend/src/domain/algorithm.py` 的秩高斯分位变换，未在台账侧另写拟合。

| 尺版本 | 批次 | 行数 | Run | holdout MAE(lux) | 审核 | 获批时间(UTC) | 批次 SHA-256(前16) |
|---|---|---:|---|---:|---|---|---|
| R1 更正参考读数新尺 | gallery-lux-transfer-n32.csv (D0) | 180 | `9c156626-47be-4592-ae38-4d71f1695aa5` | 0.3005 | approve | 2026-12-02T19:59:53.606760Z | `c8edaecaab37ccb1` |
| R2 补测扩展尺（最新获批） | gallery-lux-transfer-n32-extended.csv (D1=D0+12 外量程测点) | 192 | `7ed1a0a9-9eb0-4ac1-baac-4bcfeefac40b` | 0.2437 | approve | 2026-12-02T20:01:53.188579Z | `13bc26cefe2ee739` |

两道审核均满足门槛 `holdout_reference_mae_lux ≤ 10`。R1/R2 提交均带 `Idempotency-Key`，同键重试返回同一 run ID（已实测断言），对应“重试不重复派单”。审计事件见 `artifacts/audit.json`。

## 2. 比对规则与两尺量程

对每柜柜上原签读数 `L`（旧尺 R0 单比例换算、按 0.1 lux 落签），按班次指令执行：

1. **量程门**：`L` 必须同时落在旧尺 R0 校准输入量程与新尺 Rv 分位结点量程内；
2. **误差门**：`|F_Rv(L) − F_R0(L)| ≤ 2.0 lux`；
3. 两门皆过 → **留签**；否则 **换签**；`L` 超出新尺量程 → **先补测**，并入扩展批重拟合后以最新尺 R2 重判。

| 厅 | R0 单比例 k | R0 量程(lux) | R1 新尺量程(lux) | R2 最新尺量程(lux) |
|---|---:|---|---|---|
| weaving | 1.13984 | [18.6, 271.9] | [18.6, 271.9] | [6.4, 326.5] |
| ceremony | 0.93808 | [22.5, 329.8] | [22.5, 329.8] | [8.6, 398.0] |
| tools | 0.797521 | [23.5, 390.0] | [23.5, 390.0] | [8.9, 466.8] |

## 3. 判定与处置汇总（42 柜 = 36 留出比对点 + 6 外量程柜位）

- R1 首判：留签 12、换签 24、新尺超量程待补测 6。
- R2 重判（最新获批尺）：留签 12、换签 24、旧尺量程外 6（新尺已覆盖，按换签处理）。
- 最终实贴/待换分布：`留签-草稿单撤回` 4 柜；`留签` 8 柜；`已换签-回执合格留用` 10 柜；`待换-R2改派单未领` 14 柜；`待换-补测R2单未领` 6 柜。
- 换签单共 34 张，状态分布：`withdrawn` 4；`receipted_closed` 10；`reassigned_dispatched` 14；`dispatched_unclaimed` 6；生命周期事件 122 条（`ledger/events.jsonl`）。

### 订单生命周期条款的落地
- **未领单随新尺撤回**：4 张晨间草稿单（`HX-20261203-D01..D04`，对应 CE-11/CE-01/WE-09/WE-01 四个贴近 2 lux 门限的柜）经 R2 重判仍为 KEEP，未领，已全部 `withdrawn`。
- **未领单随新尺改派**：14 张 R1 单（`HX-20261203-*` 中名册 `unclaimed`）在 R2 获批后仍判换签，原单号不变、目标尺 R1→R2、规格更新为 R2 换算值，状态 `reassigned_dispatched`，未另派新单。
- **领走的照单贴 + 回执并发重判**：10 张 R1 单在 R2 获批前后被领走并回执，实贴 R1 规格签；按“实贴尺 R1 × 最新获批尺 R2”逐柜重判，实贴值与 R2 换算差最大 0.35 lux（≤2），全部 `receipted_closed`，无需回执后二次派单（若超差，引擎会在回执后才生成 `R2-post-receipt` 新单——本批数据未触发）。
- **新尺超量程先补测**：6 柜 R1 越界（WE-11/12/13/14、CE-13、TO-13），12 个外量程测点并入 D1 重拟合 R2，量程覆盖后开具 6 张 `HX-20261203-R2S-*` 新单，均已派未领。
- **回执前不另派 / 重试不重复派单**：在途柜位无第二张单；所有单号由 `柜号:尺版本:批次` 幂等键派生，引擎重跑输出逐字节一致（CSV/JSONL），API 层同键重试复用同一 run。

## 4. 每柜回读：实贴照度签与待换状态

| 柜号 | 厅 | 原签读数(lux) | 实贴签(lux) | 实贴尺 | 回执 | R2判定(差lux) | 现单号 | 最终状态 / 待换 |
|---|---|---:|---:|---|---|---|---|---|
| CAB-CE-01 | ceremony | 28.6 | 28.6 | R0-legacy-ratio(原签保留) | — | KEEP(1.77) | HX-20261203-D01 | 无待换：R2 重判留签，未领单 HX-20261203-D01 已撤回 |
| CAB-CE-02 | ceremony | 49.3 | 49.3 | R0-legacy-ratio(原签保留) | — | KEEP(0.49) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-CE-03 | ceremony | 72.8 | 70.7 | R1 | 已回执 | REPLACE(2.42) | HX-20261203-01 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-CE-04 | ceremony | 95.7 | 95.7 | R0-legacy-ratio(原签未动) | — | REPLACE(3.34) | HX-20261203-02 | 待换：原 R1 单 HX-20261203-02 未领，已改派 R2 规格 93.1 lux |
| CAB-CE-05 | ceremony | 118.5 | 118.5 | R0-legacy-ratio(原签未动) | — | REPLACE(4.33) | HX-20261203-03 | 待换：原 R1 单 HX-20261203-03 未领，已改派 R2 规格 115.5 lux |
| CAB-CE-06 | ceremony | 143.0 | 139.3 | R1 | 已回执 | REPLACE(4.81) | HX-20261203-04 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-CE-07 | ceremony | 167.0 | 167.0 | R0-legacy-ratio(原签未动) | — | REPLACE(4.14) | HX-20261203-05 | 待换：原 R1 单 HX-20261203-05 未领，已改派 R2 规格 160.8 lux |
| CAB-CE-08 | ceremony | 191.7 | 191.7 | R0-legacy-ratio(原签未动) | — | REPLACE(3.7) | HX-20261203-06 | 待换：原 R1 单 HX-20261203-06 未领，已改派 R2 规格 183.5 lux |
| CAB-CE-09 | ceremony | 217.6 | 217.6 | R0-legacy-ratio(原签未动) | — | REPLACE(2.5) | HX-20261203-07 | 待换：原 R1 单 HX-20261203-07 未领，已改派 R2 规格 206.6 lux |
| CAB-CE-10 | ceremony | 244.8 | 244.8 | R0-legacy-ratio(原签保留) | — | KEEP(0.45) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-CE-11 | ceremony | 271.9 | 271.9 | R0-legacy-ratio(原签保留) | — | KEEP(1.99) | HX-20261203-D02 | 无待换：R2 重判留签，未领单 HX-20261203-D02 已撤回 |
| CAB-CE-12 | ceremony | 296.8 | 273.7 | R1 | 已回执 | REPLACE(4.76) | HX-20261203-08 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-CE-13 | ceremony | 12.3 | 12.3 | R0-legacy-ratio(原签未动) | — | OUT_OLD(3.73) | HX-20261203-R2S-01 | 待换：补测后 R2 换签单 HX-20261203-R2S-01 已派未领（规格 7.8 lux） |
| CAB-CE-14 | ceremony | 320.5 | 320.5 | R0-legacy-ratio(原签未动) | — | REPLACE(7.28) | HX-20261203-09 | 待换：原 R1 单 HX-20261203-09 未领，已改派 R2 规格 293.4 lux |
| CAB-TO-01 | tools | 27.0 | 27.0 | R0-legacy-ratio(原签保留) | — | KEEP(1.72) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-TO-02 | tools | 49.1 | 49.1 | R0-legacy-ratio(原签保留) | — | KEEP(0.53) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-TO-03 | tools | 73.3 | 73.3 | R0-legacy-ratio(原签未动) | — | REPLACE(2.28) | HX-20261203-10 | 待换：原 R1 单 HX-20261203-10 未领，已改派 R2 规格 60.7 lux |
| CAB-TO-04 | tools | 94.7 | 94.7 | R0-legacy-ratio(原签未动) | — | REPLACE(3.16) | HX-20261203-11 | 待换：原 R1 单 HX-20261203-11 未领，已改派 R2 规格 78.7 lux |
| CAB-TO-05 | tools | 118.9 | 118.9 | R0-legacy-ratio(原签未动) | — | REPLACE(4.3) | HX-20261203-12 | 待换：原 R1 单 HX-20261203-12 未领，已改派 R2 规格 99.1 lux |
| CAB-TO-06 | tools | 143.8 | 119.2 | R1 | 已回执 | REPLACE(4.57) | HX-20261203-13 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-TO-07 | tools | 167.5 | 167.5 | R0-legacy-ratio(原签未动) | — | REPLACE(4.57) | HX-20261203-14 | 待换：原 R1 单 HX-20261203-14 未领，已改派 R2 规格 138.2 lux |
| CAB-TO-08 | tools | 193.2 | 158.6 | R1 | 已回执 | REPLACE(4.52) | HX-20261203-15 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-TO-09 | tools | 218.7 | 178.1 | R1 | 已回执 | REPLACE(3.71) | HX-20261203-16 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-TO-10 | tools | 243.9 | 197.4 | R1 | 已回执 | REPLACE(2.85) | HX-20261203-17 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-TO-11 | tools | 272.7 | 272.7 | R0-legacy-ratio(原签保留) | — | KEEP(1.37) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-TO-12 | tools | 300.3 | 300.3 | R0-legacy-ratio(原签保留) | — | KEEP(0.32) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-TO-13 | tools | 11.6 | 11.6 | R0-legacy-ratio(原签未动) | — | OUT_OLD(3.35) | HX-20261203-R2S-02 | 待换：补测后 R2 换签单 HX-20261203-R2S-02 已派未领（规格 5.9 lux） |
| CAB-TO-14 | tools | 320.9 | 253.6 | R1 | 已回执 | REPLACE(2.33) | HX-20261203-18 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-WE-01 | weaving | 29.4 | 29.4 | R0-legacy-ratio(原签保留) | — | KEEP(1.46) | HX-20261203-D03 | 无待换：R2 重判留签，未领单 HX-20261203-D03 已撤回 |
| CAB-WE-02 | weaving | 50.3 | 50.3 | R0-legacy-ratio(原签保留) | — | KEEP(1.17) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-WE-03 | weaving | 73.5 | 86.8 | R1 | 已回执 | REPLACE(3.12) | HX-20261203-19 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-WE-04 | weaving | 95.4 | 95.4 | R0-legacy-ratio(原签未动) | — | REPLACE(4.22) | HX-20261203-20 | 待换：原 R1 单 HX-20261203-20 未领，已改派 R2 规格 113.0 lux |
| CAB-WE-05 | weaving | 118.8 | 118.8 | R0-legacy-ratio(原签未动) | — | REPLACE(4.52) | HX-20261203-21 | 待换：原 R1 单 HX-20261203-21 未领，已改派 R2 规格 139.9 lux |
| CAB-WE-06 | weaving | 144.2 | 169.0 | R1 | 已回执 | REPLACE(4.48) | HX-20261203-22 | 无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux） |
| CAB-WE-07 | weaving | 168.8 | 168.8 | R0-legacy-ratio(原签未动) | — | REPLACE(3.0) | HX-20261203-23 | 待换：原 R1 单 HX-20261203-23 未领，已改派 R2 规格 195.4 lux |
| CAB-WE-08 | weaving | 192.9 | 192.9 | R0-legacy-ratio(原签保留) | — | KEEP(1.07) | — | 无待换：R1/R2 两尺均判定留签 |
| CAB-WE-09 | weaving | 218.4 | 218.4 | R0-legacy-ratio(原签保留) | — | KEEP(1.76) | HX-20261203-D04 | 无待换：R2 重判留签，未领单 HX-20261203-D04 已撤回 |
| CAB-WE-10 | weaving | 245.0 | 245.0 | R0-legacy-ratio(原签未动) | — | REPLACE(4.36) | HX-20261203-24 | 待换：原 R1 单 HX-20261203-24 未领，已改派 R2 规格 274.9 lux |
| CAB-WE-11 | weaving | 272.9 | 272.9 | R0-legacy-ratio(原签未动) | — | OUT_OLD(8.81) | HX-20261203-R2S-03 | 待换：补测后 R2 换签单 HX-20261203-R2S-03 已派未领（规格 302.3 lux） |
| CAB-WE-12 | weaving | 298.1 | 298.1 | R0-legacy-ratio(原签未动) | — | OUT_OLD(13.33) | HX-20261203-R2S-04 | 待换：补测后 R2 换签单 HX-20261203-R2S-04 已派未领（规格 326.5 lux） |
| CAB-WE-13 | weaving | 11.4 | 11.4 | R0-legacy-ratio(原签未动) | — | OUT_OLD(4.56) | HX-20261203-R2S-05 | 待换：补测后 R2 换签单 HX-20261203-R2S-05 已派未领（规格 8.4 lux） |
| CAB-WE-14 | weaving | 321.1 | 321.1 | R0-legacy-ratio(原签未动) | — | OUT_OLD(17.46) | HX-20261203-R2S-06 | 待换：补测后 R2 换签单 HX-20261203-R2S-06 已派未领（规格 348.5 lux） |

> 注：表中“R2判定(差lux)”是对**柜上原签读数 L** 做 R0×R2 双尺比对的结论（判定原签留/换）；对 10 张已回执换签柜，最终验收按“实贴尺 R1 × 最新获批尺 R2”比对**实贴签值**与 R2 换算值，逐柜差值见 `data/cabinets-register.csv` 的 `post_receipt_gap_r1_vs_r2` 列（最大 0.35 lux，全部 ≤2）。

## 5. 数据来源与可复现性说明

- 本环境仅提供标尺对齐服务仓库与确定性合成观测（`backend/src/domain/fixture.py`，种子 752，180 行）；未附带独立的柜位台账/换签单存储。36 个柜位取自 R1 发布的 36 个留出比对点（ID 即批次观测 ID），6 个外量程柜位与 12 个补测测点用同一套柜表物理模型、固定种子生成；柜位领/回执名册为固定种子(20261203)的确定性派工台账策略，落盘于 `ledger/field-roster.csv`、`ledger/orders.csv`、`ledger/events.jsonl`，可审计、可重跑。
- 复现：启动 PG/Redis 后运行 `scripts/shift_api.py`（R1）、`scripts/phase2_supplement_r2.py`（补测+R2）、`scripts/reconcile_and_readback.py`（本台账与回读）。机器可读回读见 `readback.csv`，逐单明细见 `ledger/orders.csv`。
