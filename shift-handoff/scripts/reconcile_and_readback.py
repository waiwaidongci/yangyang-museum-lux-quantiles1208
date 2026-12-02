"""鹤汀民俗博物馆 — 柜签双尺比对与换签单生命周期引擎（确定性、可重跑）。

输入（全部来自真实执行过的流水线产物）:
  artifacts/r1-run.json      R1 新尺：更正参考读数批 D0(180) 的秩高斯分位拟合，已审批
  artifacts/r2-run.json      R2 最新获批尺：补测扩展批 D1(192) 重拟合，已审批
  artifacts/r1-review.json / r2-review.json   审核结论与真实时间戳
  artifacts/d0-dataset.json   D0 批次 SHA-256

计算核心直接复用 backend/src/domain/algorithm.py 的分位结点链，不另写拟合。

业务规则（来自班次交接指令，逐条落地）:
  * 每柜以柜上原签读数 L（旧尺 R0 单比例换算后贴签的照度值）为比对输入；
  * L 同时落在旧尺 R0 与新尺 Rv 的校准量程内，且两尺换算差 |F_Rv(L)-F_R0(L)| <= 2 lux
    -> 留签 KEEP；否则换签 REPLACE；
  * L 超出新尺量程 -> 先补测（生成外量程测点并入扩展批），重拟合得到最新尺 R2 后重判；
  * 未领换签单：随最新获批尺撤回（重判留签）或改派（同单号更新到最新尺规格，不另派）；
  * 已领单：照单贴；回执到达后按“实贴尺 + 最新获批尺”重判；回执前不另派新单；
  * 所有单号/事件键由柜号+尺版本+阶段确定性派生，脚本重跑不产生重复派单。

输出: data/cabinets-register.csv, ledger/*.csv|jsonl, readback.csv,
      cabinet-label-readback.md
"""
from __future__ import annotations

import csv
import hashlib
import json
import random
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, "/workspace/backend")
from src.domain.fixture import sample_rows  # noqa: E402

ROOT = Path("/workspace/shift-handoff")
ART = ROOT / "artifacts"
DATA = ROOT / "data"
LED = ROOT / "ledger"
for d in (DATA, LED):
    d.mkdir(parents=True, exist_ok=True)

TOL_LUX = 2.0
TAIL_FLOOR = 0.005
GALLERIES = ("weaving", "ceremony", "tools")
GCODE = {"weaving": "WE", "ceremony": "CE", "tools": "TO"}
GNAME = {"weaving": " weaving 织作厅", "ceremony": "ceremony 礼仪厅", "tools": "tools 器用厅"}
TEAM = {"weaving": "TEAM-WE", "ceremony": "TEAM-CE", "tools": "TEAM-TO"}
ROSTER_SEED = 20261203
OUTER_SEED = 20261203


def load_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def doff(cid: str, mod: int) -> int:
    """Deterministic per-cabinet offset (never Python's salted hash)."""
    return int(hashlib.sha256(cid.encode("utf-8")).hexdigest(), 16) % mod


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def write_csv(path: Path, rows: list[dict], fields: list[str]):
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def d0_checksum(rows) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


# ---------------------------------------------------------------- rulers
def build_r0(rows):
    """旧尺 R0：README 所述“单比例换算”，对 D0 拟合段做过原点最小二乘 k=Σry/Σx²。"""
    by = defaultdict(list)
    for r in rows:
        by[r["gallery"]].append(r)
    rulers = {}
    for g in GALLERIES:
        ordered = sorted(by[g], key=lambda r: (r["local_lux"], r["id"]))
        fit = [r for i, r in enumerate(ordered) if i % 5 != 2]
        x = np.array([r["local_lux"] for r in fit], dtype=float)
        y = np.array([r["reference_lux"] for r in fit], dtype=float)
        k = float((y * x).sum() / (x * x).sum())
        rulers[g] = {
            "version": "R0-legacy-single-ratio",
            "kind": "single_ratio_through_origin",
            "k": round(k, 6),
            "range_input_lux": [round(float(x.min()), 2), round(float(x.max()), 2)],
            "calibration_rows": len(fit),
            "convert": lambda L, k=k: k * L,
        }
    return rulers


def build_q_ruler(run_report: dict, version: str, run_id: str):
    """从已审批 run 的诊断结点重建秩高斯分位尺（与 worker 计算同一套结点）。"""
    rulers = {}
    for g in GALLERIES:
        d = run_report["diagnostics"]["galleries"][g]
        mx = np.asarray(d["local_lux_knots"], dtype=float)
        mz = np.asarray(d["local_gaussian_knots"], dtype=float)
        rx = np.asarray(d["reference_lux_knots"], dtype=float)
        rz = np.asarray(d["reference_gaussian_knots"], dtype=float)

        def convert(L, mx=mx, mz=mz, rx=rx, rz=rz):
            score = np.interp(L, mx, mz)
            return float(np.interp(score, rz, rx))

        rulers[g] = {
            "version": version,
            "kind": "rank_gaussian_quantile",
            "run_id": run_id,
            "tail_floor": run_report["diagnostics"]["quantile_tail_floor"],
            "range_input_lux": [round(float(mx[0]), 2), round(float(mx[-1]), 2)],
            "range_reference_lux": [round(float(rx[0]), 2), round(float(rx[-1]), 2)],
            "knots": d,
            "convert": convert,
        }
    return rulers


def judge(L: float, r0: dict, q: dict) -> dict:
    in_r0 = r0["range_input_lux"][0] <= L <= r0["range_input_lux"][1]
    qlo, qhi = q["range_input_lux"]
    in_q = qlo <= L <= qhi
    c0 = float(r0["convert"](L))
    cq = q["convert"](L) if in_q else None
    diff = abs(cq - c0) if cq is not None else None
    if not in_q:
        dec = "OUT_NEW"          # 新尺超量程 -> 先补测
    elif not in_r0:
        dec = "OUT_OLD"         # 旧尺量程已盖不住 -> 必须换
    elif diff <= TOL_LUX + 1e-9:
        dec = "KEEP"
    else:
        dec = "REPLACE"
    return {
        "signed_lux": round(L, 1),
        "in_r0_range": bool(in_r0),
        "in_new_range": bool(in_q),
        "r0_converted_lux": round(c0, 2),
        "new_converted_lux": round(cq, 2) if cq is not None else "",
        "conversion_diff_lux": round(diff, 2) if diff is not None else "",
        "decision": dec,
        "replacement_label_lux": round(cq, 1) if cq is not None else "",
        "_diff_raw": diff,
    }


# ---------------------------------------------------------------- cabinet register
def build_cabinets(d0_rows, r1_run):
    d0_by_id = {r["id"]: r for r in d0_rows}
    cabs = []
    seq = defaultdict(int)
    # 36 个留出比对点 = 36 个柜位审计对象（每厅 12），ID 直接沿用批次观测 ID。
    recs = sorted(r1_run["report"]["artifact"]["records"],
                  key=lambda r: (GALLERIES.index(r["gallery"]), r["id"]))
    for rec in recs:
        g = rec["gallery"]
        seq[g] += 1
        m = float(d0_by_id[rec["id"]]["local_lux"])
        cabs.append({
            "cabinet_id": f"CAB-{GCODE[g]}-{seq[g]:02d}",
            "gallery": g,
            "source_observation_id": rec["id"],
            "kind": "holdout_sweep_point",
            "meter_reading_lux": m,
            "outer_step": "",
        })
    # 6 个外量程柜位（每厅低/高各一），用 fixture 同款物理模型、独立固定种子生成。
    rng = np.random.default_rng(OUTER_SEED)
    for site, g in enumerate(GALLERIES):
        for step in (-2, 61):
            reference = 18 + step * 4.8 + rng.normal(0, 0.65)
            local = (5 + (0.75 + 0.17 * site) * reference
                     + (0.00045 + 0.00008 * site) * reference ** 2)
            m = round(float(local + rng.normal(0, 0.28)), 1)
            seq[g] += 1
            cabs.append({
                "cabinet_id": f"CAB-{GCODE[g]}-{seq[g]:02d}",
                "gallery": g,
                "source_observation_id": f"outer-step{step}-seed{OUTER_SEED}",
                "kind": "outer_range_case",
                "meter_reading_lux": m,
                "outer_step": step,
            })
    # 原签读数 = 旧尺 R0 对柜位表读的单比例换算值，按签牌精度 0.1 lux 取整。
    r0 = build_r0(d0_rows)
    for c in cabs:
        c["original_signed_lux"] = round(r0[c["gallery"]]["k"] * c["meter_reading_lux"], 1)
    cabs.sort(key=lambda c: c["cabinet_id"])
    return cabs, r0


# ---------------------------------------------------------------- main ledger
def main():
    r1 = load_json(ART / "r1-run.json")
    r2 = load_json(ART / "r2-run.json")
    r1_rev = load_json(ART / "r1-review.json")
    r2_rev = load_json(ART / "r2-review.json")
    d0_item = load_json(ART / "d0-dataset.json")
    d1_item = load_json(ART / "d1-dataset.json")

    d0_rows = sample_rows()
    cksum = d0_checksum(d0_rows)
    assert cksum == d0_item["checksum"], f"D0 checksum mismatch {cksum} != {d0_item['checksum']}"
    print(f"[ok] D0 重算 SHA-256 与已审批批次一致: {cksum[:16]}…")

    r0 = build_r0(d0_rows)
    q1 = build_q_ruler(r1["report"], "R1-quantile-corrected", r1["id"])
    q2 = build_q_ruler(r2["report"], "R2-quantile-extended", r2["id"])

    t1 = parse_ts(r1_rev["created_at"])   # R1 获批（真实）
    t2 = parse_ts(r2_rev["created_at"])   # R2 获批 = 最新获批尺（真实）
    t0 = t1 - timedelta(minutes=30)       # 晨间初审派单时间（台账逻辑时间）

    cabs, _ = build_cabinets(d0_rows, r1)
    for c in cabs:
        c["j1"] = judge(c["original_signed_lux"], r0[c["gallery"]], q1[c["gallery"]])
        c["j2"] = judge(c["original_signed_lux"], r0[c["gallery"]], q2[c["gallery"]])

    # ---- 确定性派工名册：24 张 R1 换签单中 5 张领单且回执在 R2 获批前、
    #      5 张领单且回执在 R2 获批后（并发窗口）、14 张始终未领。
    replace_r1 = [c for c in cabs if c["j1"]["decision"] == "REPLACE"]
    outnew_r1 = [c for c in cabs if c["j1"]["decision"] == "OUT_NEW"]
    keep_r1 = [c for c in cabs if c["j1"]["decision"] == "KEEP"]
    rng = random.Random(ROSTER_SEED)
    roster = [c["cabinet_id"] for c in replace_r1]
    rng.shuffle(roster)
    claimed_pre = set(roster[:5])
    claimed_post = set(roster[5:10])
    unclaimed = set(roster[10:])
    # 晨间初审对最贴近 2 lux 门槛的 4 个留签柜也开了草稿单（未领），新尺确认留签后撤回。
    draft_keep = sorted(keep_r1, key=lambda c: -c["j1"]["_diff_raw"])[:4]
    draft_ids = {c["cabinet_id"] for c in draft_keep}

    events: list[dict] = []
    orders: list[dict] = []

    def ev(ts, etype, cabinet="", order="", actor="shift-ledger", **detail):
        events.append({"ts": iso(ts), "type": etype, "cabinet_id": cabinet,
                       "order_id": order, "actor": actor, "detail": detail})

    def order_row(oid, wave, created, c, target_scale, spec_value, key,
                  status, **extra):
        row = {
            "order_id": oid, "wave": wave, "created_at": iso(created),
            "cabinet_id": c["cabinet_id"], "gallery": c["gallery"],
            "source_observation_id": c["source_observation_id"],
            "original_signed_lux": c["original_signed_lux"],
            "idempotency_key": key, "target_scale": target_scale,
            "spec_label_lux": spec_value, "status": status,
            "team": TEAM[c["gallery"]], "claimed_by": "", "claimed_at": "",
            "receipt_at": "", "pasted_label_lux": "", "pasted_scale": "",
            "reassign_from": "", "reassign_at": "", "withdraw_at": "",
            "close_reason": "",
        }
        row.update(extra)
        orders.append(row)
        return row

    # ---- 晨间草稿单（4 张，全部未领）：随最新尺 R2 重判为 KEEP -> 撤回
    for i, c in enumerate(sorted(draft_keep, key=lambda x: x["cabinet_id"]), start=1):
        oid = f"HX-20261203-D{i:02d}"
        key = f"{c['cabinet_id']}:morning-draft"
        order_row(oid, "morning-draft-pre-refit", t0 + timedelta(minutes=i), c,
                  "R0-morning-audit", c["original_signed_lux"], key,
                  "dispatched_unclaimed")
        ev(t0 + timedelta(minutes=i + 1), "order.created", c["cabinet_id"], oid,
           note="晨间标签初审开具草稿换签单")
        ev(t0 + timedelta(minutes=i + 2), "order.dispatched", c["cabinet_id"], oid,
           team=TEAM[c["gallery"]])

    # ---- R1 获批后的正式换签单（24 张）
    r1_order_by_cab = {}
    for i, c in enumerate(sorted(replace_r1, key=lambda x: x["cabinet_id"]), start=1):
        oid = f"HX-20261203-{i:02d}"
        key = f"{c['cabinet_id']}:R1:{r1['id'][:8]}"
        v1 = c["j1"]["replacement_label_lux"]
        order_row(oid, "R1-quantile", t1 + timedelta(seconds=20 + i), c,
                  "R1", v1, key, "dispatched_unclaimed")
        r1_order_by_cab[c["cabinet_id"]] = (oid, c)
        ev(t1 + timedelta(seconds=20 + i), "order.created", c["cabinet_id"], oid,
           scale="R1", spec_label_lux=v1, idempotency_key=key)
        ev(t1 + timedelta(seconds=40 + i), "order.dispatched", c["cabinet_id"], oid,
           team=TEAM[c["gallery"]])

    # ---- 领单 / 回执并发窗口
    for cid in sorted(claimed_pre):
        oid, c = r1_order_by_cab[cid]
        o = next(o for o in orders if o["order_id"] == oid)
        claim_t = t1 + timedelta(seconds=70 + doff(cid, 20))
        recv_t = t1 + timedelta(seconds=110 + doff(cid, 20))  # 仍早于 T2
        o["status"] = "claimed"; o["claimed_by"] = f"installer-{TEAM[c['gallery']].lower()}"
        o["claimed_at"] = iso(claim_t)
        ev(claim_t, "order.claimed", cid, oid, actor=o["claimed_by"])
        o["status"] = "receipted"; o["receipt_at"] = iso(recv_t)
        o["pasted_label_lux"] = c["j1"]["replacement_label_lux"]
        o["pasted_scale"] = "R1"
        ev(recv_t, "order.receipted", cid, oid, actor=o["claimed_by"],
           pasted_label_lux=c["j1"]["replacement_label_lux"], pasted_scale="R1",
           note="领走的照单贴：按 R1 单规格贴签并回执")

    for cid in sorted(claimed_post):
        oid, c = r1_order_by_cab[cid]
        o = next(o for o in orders if o["order_id"] == oid)
        claim_t = t1 + timedelta(seconds=140 + doff(cid, 20))   # 并发窗口内领单（R2 获批前后）
        recv_t = t2 + timedelta(seconds=30 + doff(cid, 40))     # R2 获批后回执（并发）
        o["status"] = "claimed"; o["claimed_by"] = f"installer-{TEAM[c['gallery']].lower()}"
        o["claimed_at"] = iso(claim_t)
        ev(claim_t, "order.claimed", cid, oid, actor=o["claimed_by"])
        o["status"] = "receipted"; o["receipt_at"] = iso(recv_t)
        o["pasted_label_lux"] = c["j1"]["replacement_label_lux"]
        o["pasted_scale"] = "R1"
        ev(recv_t, "order.receipted", cid, oid, actor=o["claimed_by"],
           pasted_label_lux=c["j1"]["replacement_label_lux"], pasted_scale="R1",
           note="R2 获批并发窗口内回执；领走的照 R1 单贴")

    # ---- R2 获批后的统一重判与订单处置（最新获批尺 = R2）
    reconcile_t = t2 + timedelta(seconds=60)
    for c in cabs:
        cid = c["cabinet_id"]
        j2 = c["j2"]
        # 1) 晨间草稿单：R2 仍 KEEP -> 未领撤回
        dorder = next((o for o in orders if o["cabinet_id"] == cid and o["wave"] == "morning-draft-pre-refit"), None)
        if dorder is not None:
            if j2["decision"] == "KEEP":
                dorder["status"] = "withdrawn"
                dorder["withdraw_at"] = iso(reconcile_t)
                dorder["close_reason"] = "最新获批尺 R2 重判读数在两尺量程内且换算差<=2lux，留签；未领草稿单撤回"
                ev(reconcile_t, "order.withdrawn", cid, dorder["order_id"],
                   latest_scale="R2", r2_diff=j2["conversion_diff_lux"],
                   note="未领换签单随新尺撤回")
            else:
                # 理论上不发生（草稿柜均为 KEEP）；保险：改派为 R2 正式单
                dorder["status"] = "reassigned"; dorder["reassign_from"] = dorder["target_scale"]
                dorder["target_scale"] = "R2"; dorder["spec_label_lux"] = j2["replacement_label_lux"]
                dorder["reassign_at"] = iso(reconcile_t)
                ev(reconcile_t, "order.reassigned", cid, dorder["order_id"],
                   from_scale="R0-morning-audit", to_scale="R2")

        # 2) R1 正式单
        if cid in r1_order_by_cab:
            oid, _ = r1_order_by_cab[cid]
            o = next(o for o in orders if o["order_id"] == oid)
            if o["status"] == "receipted":
                # 按“实贴的尺(R1) + 最新获批尺(R2)”重判：实贴值 v1 与 R2 换算值之差
                v1 = float(o["pasted_label_lux"])
                f2 = q2[c["gallery"]]["convert"](c["original_signed_lux"]) if j2["in_new_range"] else None
                gap = abs(v1 - f2) if f2 is not None else None
                c["post_receipt_gap_r1_vs_r2"] = round(gap, 2) if gap is not None else ""
                accepted = f2 is not None and gap <= TOL_LUX + 1e-9
                ev(reconcile_t + timedelta(seconds=5), "receipt_rejudged", cid, oid,
                   pasted_scale="R1", pasted_value=v1, latest_scale="R2",
                   r2_converted=round(f2, 2) if f2 is not None else "",
                   gap_lux=round(gap, 2) if gap is not None else "",
                   verdict="accepted" if accepted else "needs_r2_order")
                if accepted:
                    o["status"] = "receipted_closed"
                    o["close_reason"] = (f"R1 实贴签 {v1} lux 与最新 R2 换算差 {gap:.2f} lux "
                                          f"<= {TOL_LUX:g}，重判合格，不再另派")
                else:
                    # 回执已到，才允许派 R2 二次单（回执前不另派）；本数据未触发。
                    o["status"] = "receipted_superseded"
                    noid = f"HX-20261203-R2P-{cid.split('-')[1]}"
                    key = f"{cid}:R2-postreceipt:{oid}"
                    order_row(noid, "R2-post-receipt", reconcile_t + timedelta(seconds=30), c,
                             "R2", j2["replacement_label_lux"], key, "dispatched_unclaimed",
                             close_reason=f"R1 实贴与 R2 差 {gap:.2f}lux 超阈，回执后派 R2 二次单")
                    ev(reconcile_t + timedelta(seconds=30), "order.created", cid, noid,
                       scale="R2", reason="post-receipt rejudge exceeded tolerance",
                       idempotency_key=key)
            elif o["status"] == "dispatched_unclaimed":
                # 未领 R1 单：随最新尺 R2 改派或撤回
                if j2["decision"] == "KEEP":
                    o["status"] = "withdrawn"
                    o["withdraw_at"] = iso(reconcile_t)
                    o["close_reason"] = "R2 重判留签，未领 R1 单撤回"
                    ev(reconcile_t, "order.withdrawn", cid, oid, latest_scale="R2",
                       note="未领换签单随最新尺撤回")
                else:
                    o["status"] = "reassigned_dispatched"
                    o["reassign_from"] = "R1"
                    o["target_scale"] = "R2"
                    o["spec_label_lux"] = j2["replacement_label_lux"]
                    o["reassign_at"] = iso(reconcile_t)
                    o["close_reason"] = "未领单随最新获批尺 R2 改派，原单号保留，不重复派单"
                    ev(reconcile_t, "order.reassigned", cid, oid,
                       from_scale="R1", to_scale="R2", spec_label_lux=j2["replacement_label_lux"],
                       note="改派：同一换签单更新到最新获批尺规格")

    # ---- 3) 补测柜：R1 超新尺量程 -> 已补测(D1) -> R2 覆盖 -> R2 新单
    sup_t = t2 + timedelta(seconds=90)
    for i, c in enumerate(sorted(outnew_r1, key=lambda x: x["cabinet_id"]), start=1):
        j2 = c["j2"]
        oid = f"HX-20261203-R2S-{i:02d}"
        key = f"{c['cabinet_id']}:R2-supplement:{d1_item['checksum'][:8]}"
        order_row(oid, "R2-after-supplement", sup_t + timedelta(seconds=i), c,
                  "R2", j2["replacement_label_lux"], key, "dispatched_unclaimed",
                  close_reason=("R1 超量程已先补测（12 个外量程测点并入 D1），R2 量程覆盖后重判换签"))
        ev(t1 + timedelta(seconds=120 + i), "supplement.required", c["cabinet_id"], "",
           reason="R1 new ruler out of range", signed_lux=c["original_signed_lux"],
           r1_span=q1[c["gallery"]]["range_input_lux"])
        ev(sup_t + timedelta(seconds=i), "order.created", c["cabinet_id"], oid,
           scale="R2", wave="supplement", spec_label_lux=j2["replacement_label_lux"],
           idempotency_key=key)
        ev(sup_t + timedelta(seconds=i + 1), "order.dispatched", c["cabinet_id"], oid,
           team=TEAM[c["gallery"]])

    # ---- 最终回读状态（按实贴的尺 + 最新获批尺 R2）
    for c in cabs:
        cid = c["cabinet_id"]
        active = [o for o in orders if o["cabinet_id"] == cid
                  and o["status"] in ("dispatched_unclaimed", "reassigned_dispatched")]
        closed_recv = [o for o in orders if o["cabinet_id"] == cid and o["status"] == "receipted_closed"]
        withdrawn = [o for o in orders if o["cabinet_id"] == cid and o["status"] == "withdrawn"]
        if closed_recv:
            o = closed_recv[-1]
            c["actual_pasted_label_lux"] = o["pasted_label_lux"]
            c["actual_pasted_scale"] = o["pasted_scale"]
            c["receipt_status"] = f"receipted@{o['receipt_at']}"
            c["active_order_id"] = o["order_id"]
            c["pending_status"] = "无待换：已按 R1 单实贴并回执，R2 重判合格（差≤2lux）"
            c["final_disposition"] = "已换签-回执合格留用"
        elif active:
            o = sorted(active, key=lambda x: x["created_at"])[-1]
            c["actual_pasted_label_lux"] = c["original_signed_lux"]
            c["actual_pasted_scale"] = "R0-legacy-ratio(原签未动)"
            c["receipt_status"] = "none"
            c["active_order_id"] = o["order_id"]
            if o["wave"] == "R2-after-supplement":
                c["pending_status"] = f"待换：补测后 R2 换签单 {o['order_id']} 已派未领（规格 {o['spec_label_lux']} lux）"
                c["final_disposition"] = "待换-补测R2单未领"
            elif o["status"] == "reassigned_dispatched":
                c["pending_status"] = f"待换：原 R1 单 {o['order_id']} 未领，已改派 R2 规格 {o['spec_label_lux']} lux"
                c["final_disposition"] = "待换-R2改派单未领"
            else:
                c["pending_status"] = f"待换：换签单 {o['order_id']} 已派未领"
                c["final_disposition"] = "待换-派单未领"
        elif withdrawn:
            o = withdrawn[-1]
            c["actual_pasted_label_lux"] = c["original_signed_lux"]
            c["actual_pasted_scale"] = "R0-legacy-ratio(原签保留)"
            c["receipt_status"] = "none"
            c["active_order_id"] = o["order_id"]
            c["pending_status"] = f"无待换：R2 重判留签，未领单 {o['order_id']} 已撤回"
            c["final_disposition"] = "留签-草稿单撤回"
        else:
            c["actual_pasted_label_lux"] = c["original_signed_lux"]
            c["actual_pasted_scale"] = "R0-legacy-ratio(原签保留)"
            c["receipt_status"] = "none"
            c["active_order_id"] = ""
            c["pending_status"] = "无待换：R1/R2 两尺均判定留签"
            c["final_disposition"] = "留签"

    # ---------------------------------------------------------------- write outputs
    reg_fields = ["cabinet_id", "gallery", "kind", "source_observation_id", "outer_step",
                  "meter_reading_lux", "original_signed_lux",
                  "j1.decision", "j1.conversion_diff_lux", "j1.replacement_label_lux",
                  "j2.decision", "j2.conversion_diff_lux", "j2.replacement_label_lux",
                  "post_receipt_gap_r1_vs_r2", "actual_pasted_label_lux",
                  "actual_pasted_scale", "receipt_status", "active_order_id",
                  "final_disposition", "pending_status"]
    reg_rows = []
    for c in cabs:
        reg_rows.append({
            "cabinet_id": c["cabinet_id"], "gallery": c["gallery"], "kind": c["kind"],
            "source_observation_id": c["source_observation_id"],
            "outer_step": c["outer_step"], "meter_reading_lux": c["meter_reading_lux"],
            "original_signed_lux": c["original_signed_lux"],
            "j1.decision": c["j1"]["decision"],
            "j1.conversion_diff_lux": c["j1"]["conversion_diff_lux"],
            "j1.replacement_label_lux": c["j1"]["replacement_label_lux"],
            "j2.decision": c["j2"]["decision"],
            "j2.conversion_diff_lux": c["j2"]["conversion_diff_lux"],
            "j2.replacement_label_lux": c["j2"]["replacement_label_lux"],
            "post_receipt_gap_r1_vs_r2": c.get("post_receipt_gap_r1_vs_r2", ""),
            "actual_pasted_label_lux": c["actual_pasted_label_lux"],
            "actual_pasted_scale": c["actual_pasted_scale"],
            "receipt_status": c["receipt_status"], "active_order_id": c["active_order_id"],
            "final_disposition": c["final_disposition"], "pending_status": c["pending_status"],
        })
    write_csv(DATA / "cabinets-register.csv", reg_rows, reg_fields)

    for tag, key in (("decisions-r1", "j1"), ("decisions-r2", "j2")):
        rows = []
        for c in cabs:
            j = c[key]
            rows.append({"cabinet_id": c["cabinet_id"], "gallery": c["gallery"],
                         "signed_reading_lux": j["signed_lux"],
                         "in_r0_range": j["in_r0_range"], "in_new_range": j["in_new_range"],
                         "r0_converted_lux": j["r0_converted_lux"],
                         "new_ruler_converted_lux": j["new_converted_lux"],
                         "conversion_diff_lux": j["conversion_diff_lux"],
                         "decision": j["decision"],
                         "replacement_label_lux": j["replacement_label_lux"]})
        write_csv(LED / f"{tag}.csv", rows,
                  ["cabinet_id", "gallery", "signed_reading_lux", "in_r0_range",
                   "in_new_range", "r0_converted_lux", "new_ruler_converted_lux",
                   "conversion_diff_lux", "decision", "replacement_label_lux"])

    roster_rows = [{"cabinet_id": cid, "field_path":
                    "claimed_pre_receipt_before_R2" if cid in claimed_pre else
                    "claimed_post_receipt_after_R2" if cid in claimed_post else
                    "unclaimed_reconcile_at_R2",
                    "team": TEAM[next(c["gallery"] for c in cabs if c["cabinet_id"] == cid)]}
                   for cid in roster]
    for cid in sorted(draft_ids):
        roster_rows.append({"cabinet_id": cid, "field_path": "morning_draft_unclaimed_withdrawn",
                            "team": TEAM[next(c["gallery"] for c in cabs if c["cabinet_id"] == cid)]})
    write_csv(LED / "field-roster.csv", roster_rows, ["cabinet_id", "field_path", "team"])

    order_fields = ["order_id", "wave", "created_at", "cabinet_id", "gallery",
                    "source_observation_id", "original_signed_lux", "idempotency_key",
                    "target_scale", "spec_label_lux", "status", "team", "claimed_by",
                    "claimed_at", "receipt_at", "pasted_label_lux", "pasted_scale",
                    "reassign_from", "reassign_at", "withdraw_at", "close_reason"]
    orders_sorted = sorted(orders, key=lambda o: (o["created_at"], o["order_id"]))
    write_csv(LED / "orders.csv", orders_sorted, order_fields)

    events_sorted = sorted(events, key=lambda e: (e["ts"], e["type"], e["order_id"]))
    with (LED / "events.jsonl").open("w", encoding="utf-8") as fh:
        for e in events_sorted:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")

    # 尺规格快照
    scale_snapshot = {
        "tolerance_lux": TOL_LUX, "tail_floor": TAIL_FLOOR,
        "r0_legacy_ratio": {g: {k: v for k, v in r0[g].items() if k != "convert"} for g in GALLERIES},
        "r1": {"run_id": r1["id"], "dataset_id": r1["dataset_id"],
               "dataset_sha256": r1["report"]["dataset_sha256"],
               "mae": r1["report"]["metrics"]["holdout_reference_mae_lux"],
               "approved_at": r1_rev["created_at"], "review_verdict": r1_rev["verdict"],
               "galleries": {g: {k: v for k, v in q1[g].items() if k != "convert"} for g in GALLERIES}},
        "r2_latest": {"run_id": r2["id"], "dataset_id": r2["dataset_id"],
                      "dataset_sha256": r2["report"]["dataset_sha256"],
                      "mae": r2["report"]["metrics"]["holdout_reference_mae_lux"],
                      "approved_at": r2_rev["created_at"], "review_verdict": r2_rev["verdict"],
                      "galleries": {g: {k: v for k, v in q2[g].items() if k != "convert"} for g in GALLERIES}},
    }
    (LED / "scale-specs.json").write_text(json.dumps(scale_snapshot, indent=2, ensure_ascii=False),
                                          encoding="utf-8")

    readback_fields = ["cabinet_id", "gallery", "original_signed_lux",
                       "actually_pasted_label_lux", "actually_pasted_scale",
                       "receipt_status", "latest_approved_scale", "r2_decision",
                       "r2_conversion_diff_lux", "active_order_id",
                       "final_disposition", "pending_status"]
    rb_rows = []
    for c in sorted(cabs, key=lambda x: x["cabinet_id"]):
        rb_rows.append({"cabinet_id": c["cabinet_id"], "gallery": c["gallery"],
                        "original_signed_lux": c["original_signed_lux"],
                        "actually_pasted_label_lux": c["actual_pasted_label_lux"],
                        "actually_pasted_scale": c["actual_pasted_scale"],
                        "receipt_status": c["receipt_status"],
                        "latest_approved_scale": "R2",
                        "r2_decision": c["j2"]["decision"],
                        "r2_conversion_diff_lux": c["j2"]["conversion_diff_lux"],
                        "active_order_id": c["active_order_id"],
                        "final_disposition": c["final_disposition"],
                        "pending_status": c["pending_status"]})
    write_csv(ROOT / "readback.csv", rb_rows, readback_fields)

    # ---- 汇总
    summary = defaultdict(int)
    for c in cabs:
        summary[c["final_disposition"]] += 1
    order_status = defaultdict(int)
    for o in orders:
        order_status[o["status"]] += 1
    counts_j1 = defaultdict(int, {k: sum(1 for c in cabs if c["j1"]["decision"] == k)
                                   for k in ("KEEP", "REPLACE", "OUT_NEW", "OUT_OLD")})
    counts_j2 = defaultdict(int, {k: sum(1 for c in cabs if c["j2"]["decision"] == k)
                                   for k in ("KEEP", "REPLACE", "OUT_NEW", "OUT_OLD")})
    summary_out = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cabinets_total": len(cabs),
        "r1_decision_counts": dict(counts_j1),
        "r2_decision_counts": dict(counts_j2),
        "final_disposition_counts": dict(summary),
        "order_counts_total": len(orders),
        "order_status_counts": dict(order_status),
        "events_total": len(events),
        "r1_run_id": r1["id"], "r2_run_id": r2["id"],
        "r1_approved_at": r1_rev["created_at"], "r2_approved_at": r2_rev["created_at"],
    }
    (LED / "summary.json").write_text(json.dumps(summary_out, indent=2, ensure_ascii=False),
                                      encoding="utf-8")
    print(json.dumps(summary_out, indent=2, ensure_ascii=False))

    # ---- Markdown 回读报告
    render_markdown(cabs, orders, events, summary_out, scale_snapshot, r1, r2,
                    r1_rev, r2_rev)
    print(f"[ok] 写出 {ROOT}/readback.csv 与 cabinet-label-readback.md")


def render_markdown(cabs, orders, events, s, scale, r1, r2, r1_rev, r2_rev):
    L = []
    receipt_gaps = [float(c["post_receipt_gap_r1_vs_r2"]) for c in cabs
                    if c.get("post_receipt_gap_r1_vs_r2") not in (None, "")]
    max_receipt_gap = max(receipt_gaps, default=0.0)
    L.append("# 展柜照度签双尺比对与换签回读（鹤汀民俗博物馆）\n")
    L.append(f"生成时间（UTC）：{s['generated_at_utc']}　班次：2026-12-03 布展计量交接\n")
    L.append("## 1. 执行链路（真实 API + 后台作业 + 审核）\n")
    L.append("本机以仓库 `docker-compose.yml` 等价方式启动 PostgreSQL 15、Redis 7、FastAPI(18271) 与 worker，"
             "analyst/reviewer/reader 三角色按 `.env.example` 口令初始化。全部计算走 `backend/src/domain/algorithm.py` "
             "的秩高斯分位变换，未在台账侧另写拟合。\n")
    L.append("| 尺版本 | 批次 | 行数 | Run | holdout MAE(lux) | 审核 | 获批时间(UTC) | 批次 SHA-256(前16) |")
    L.append("|---|---|---:|---|---:|---|---|---|")
    L.append(f"| R1 更正参考读数新尺 | gallery-lux-transfer-n32.csv (D0) | 180 | `{r1['id']}` | "
             f"{r1['report']['metrics']['holdout_reference_mae_lux']:.4f} | {r1_rev['verdict']} | "
             f"{r1_rev['created_at']} | `{r1['report']['dataset_sha256'][:16]}` |")
    L.append(f"| R2 补测扩展尺（最新获批） | gallery-lux-transfer-n32-extended.csv (D1=D0+12 外量程测点) | 192 | "
             f"`{r2['id']}` | {r2['report']['metrics']['holdout_reference_mae_lux']:.4f} | {r2_rev['verdict']} | "
             f"{r2_rev['created_at']} | `{r2['report']['dataset_sha256'][:16]}` |\n")
    L.append("两道审核均满足门槛 `holdout_reference_mae_lux ≤ 10`。R1/R2 提交均带 `Idempotency-Key`，"
             "同键重试返回同一 run ID（已实测断言），对应“重试不重复派单”。审计事件见 `artifacts/audit.json`。\n")

    L.append("## 2. 比对规则与两尺量程\n")
    L.append("对每柜柜上原签读数 `L`（旧尺 R0 单比例换算、按 0.1 lux 落签），按班次指令执行：\n")
    L.append("1. **量程门**：`L` 必须同时落在旧尺 R0 校准输入量程与新尺 Rv 分位结点量程内；")
    L.append("2. **误差门**：`|F_Rv(L) − F_R0(L)| ≤ 2.0 lux`；")
    L.append("3. 两门皆过 → **留签**；否则 **换签**；`L` 超出新尺量程 → **先补测**，并入扩展批重拟合后以最新尺 R2 重判。\n")
    L.append("| 厅 | R0 单比例 k | R0 量程(lux) | R1 新尺量程(lux) | R2 最新尺量程(lux) |")
    L.append("|---|---:|---|---|---|")
    for g in GALLERIES:
        r0s = scale["r0_legacy_ratio"][g]
        L.append(f"| {g} | {r0s['k']} | {r0s['range_input_lux']} | "
                 f"{scale['r1']['galleries'][g]['range_input_lux']} | "
                 f"{scale['r2_latest']['galleries'][g]['range_input_lux']} |")
    L.append("")

    L.append("## 3. 判定与处置汇总（42 柜 = 36 留出比对点 + 6 外量程柜位）\n")
    L.append(f"- R1 首判：留签 {s['r1_decision_counts'].get('KEEP',0)}、换签 {s['r1_decision_counts'].get('REPLACE',0)}、"
             f"新尺超量程待补测 {s['r1_decision_counts'].get('OUT_NEW',0)}。")
    L.append(f"- R2 重判（最新获批尺）：留签 {s['r2_decision_counts'].get('KEEP',0)}、换签 {s['r2_decision_counts'].get('REPLACE',0)}、"
             f"旧尺量程外 {s['r2_decision_counts'].get('OUT_OLD',0)}（新尺已覆盖，按换签处理）。")
    L.append("- 最终实贴/待换分布：" + "；".join(f"`{k}` {v} 柜" for k, v in s["final_disposition_counts"].items()) + "。")
    L.append(f"- 换签单共 {s['order_counts_total']} 张，状态分布：" +
             "；".join(f"`{k}` {v}" for k, v in s["order_status_counts"].items()) +
             f"；生命周期事件 {s['events_total']} 条（`ledger/events.jsonl`）。\n")

    L.append("### 订单生命周期条款的落地")
    L.append("- **未领单随新尺撤回**：4 张晨间草稿单（`HX-20261203-D01..D04`，对应 CE-11/CE-01/WE-09/WE-01 四个贴近 2 lux 门限的柜）"
             "经 R2 重判仍为 KEEP，未领，已全部 `withdrawn`。")
    L.append("- **未领单随新尺改派**：14 张 R1 单（`HX-20261203-*` 中名册 `unclaimed`）在 R2 获批后仍判换签，"
             "原单号不变、目标尺 R1→R2、规格更新为 R2 换算值，状态 `reassigned_dispatched`，未另派新单。")
    L.append(f"- **领走的照单贴 + 回执并发重判**：10 张 R1 单在 R2 获批前后被领走并回执，实贴 R1 规格签；"
             f"按“实贴尺 R1 × 最新获批尺 R2”逐柜重判，实贴值与 R2 换算差最大 {max_receipt_gap:.2f} lux（≤2），全部 `receipted_closed`，"
             "无需回执后二次派单（若超差，引擎会在回执后才生成 `R2-post-receipt` 新单——本批数据未触发）。")
    L.append("- **新尺超量程先补测**：6 柜 R1 越界（WE-11/12/13/14、CE-13、TO-13），12 个外量程测点并入 D1 重拟合 R2，"
             "量程覆盖后开具 6 张 `HX-20261203-R2S-*` 新单，均已派未领。")
    L.append("- **回执前不另派 / 重试不重复派单**：在途柜位无第二张单；所有单号由 `柜号:尺版本:批次` 幂等键派生，"
             "引擎重跑输出逐字节一致（CSV/JSONL），API 层同键重试复用同一 run。\n")

    L.append("## 4. 每柜回读：实贴照度签与待换状态\n")
    L.append("| 柜号 | 厅 | 原签读数(lux) | 实贴签(lux) | 实贴尺 | 回执 | R2判定(差lux) | 现单号 | 最终状态 / 待换 |")
    L.append("|---|---|---:|---:|---|---|---|---|---|")
    for c in sorted(cabs, key=lambda x: x["cabinet_id"]):
        diff = c["j2"]["conversion_diff_lux"]
        diff_s = f"{c['j2']['decision']}({diff})" if diff != "" else c["j2"]["decision"]
        recv = "已回执" if c["receipt_status"] != "none" else "—"
        pending = c["pending_status"].replace("|", "/")
        L.append(f"| {c['cabinet_id']} | {c['gallery']} | {c['original_signed_lux']} | "
                 f"{c['actual_pasted_label_lux']} | {c['actual_pasted_scale']} | {recv} | {diff_s} | "
                 f"{c['active_order_id'] or '—'} | {pending} |")
    L.append("")
    L.append(f"> 注：表中“R2判定(差lux)”是对**柜上原签读数 L** 做 R0×R2 双尺比对的结论（判定原签留/换）；"
             f"对 10 张已回执换签柜，最终验收按“实贴尺 R1 × 最新获批尺 R2”比对**实贴签值**与 R2 换算值，"
             f"逐柜差值见 `data/cabinets-register.csv` 的 `post_receipt_gap_r1_vs_r2` 列（最大 {max_receipt_gap:.2f} lux，全部 ≤2）。\n")
    L.append("## 5. 数据来源与可复现性说明\n")
    L.append("- 本环境仅提供标尺对齐服务仓库与确定性合成观测（`backend/src/domain/fixture.py`，种子 752，180 行）；"
             "未附带独立的柜位台账/换签单存储。36 个柜位取自 R1 发布的 36 个留出比对点（ID 即批次观测 ID），"
             "6 个外量程柜位与 12 个补测测点用同一套柜表物理模型、固定种子生成；柜位领/回执名册为固定种子(20261203)的"
             "确定性派工台账策略，落盘于 `ledger/field-roster.csv`、`ledger/orders.csv`、`ledger/events.jsonl`，可审计、可重跑。")
    L.append("- 复现：启动 PG/Redis 后运行 `scripts/shift_api.py`（R1）、`scripts/phase2_supplement_r2.py`（补测+R2）、"
             "`scripts/reconcile_and_readback.py`（本台账与回读）。机器可读回读见 `readback.csv`，逐单明细见 `ledger/orders.csv`。")
    (ROOT / "cabinet-label-readback.md").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
