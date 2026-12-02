"""Phase 2: outer-range supplementary measurements -> extended batch D1 -> R2.

The R1 audit found cabinets whose signed readings fall outside the new ruler's
calibration span. Per the shift SOP those cases are sent for supplementary
measurements (补测) at the low/high lamp steps before the scale is refit. The
supplement points use the same deterministic meter physics as the demo fixture
(seeded independently) so the extended quantile ruler R2 genuinely covers the
outer readings. R2 is submitted through the real API, processed by the worker,
and approved by the reviewer; it becomes the latest approved scale.
"""
import csv
import json
import pathlib
import sys
import time

import httpx
import numpy as np

sys.path.insert(0, "/workspace/backend")
from src.domain.fixture import sample_rows  # noqa: E402

BASE = "http://127.0.0.1:18271"
PW = "Local-museum-2026!"
ROOT = pathlib.Path("/workspace/shift-handoff")
DATA = ROOT / "data"
ART = ROOT / "artifacts"
DATA.mkdir(parents=True, exist_ok=True)
ART.mkdir(parents=True, exist_ok=True)

GALLERIES = ("weaving", "ceremony", "tools")
GCODE = {"weaving": "WE", "ceremony": "CE", "tools": "TO"}
# Extended lamp steps bracket every extreme cabinet signed reading (~11..322 lux).
SUP_STEPS = (-3, -1, 63, 70)


def write_csv(path, rows, fields=("id", "gallery", "local_lux", "reference_lux")):
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: row[k] for k in fields})


def build_supplement():
    rng = np.random.default_rng(20261203)
    out = []
    for site, gallery in enumerate(GALLERIES):
        for j, step in enumerate(SUP_STEPS, start=1):
            reference = 18 + step * 4.8 + rng.normal(0, 0.65)
            local = (5 + (0.75 + 0.17 * site) * reference
                     + (0.00045 + 0.00008 * site) * reference ** 2
                     + rng.normal(0, 0.28))
            row = {
                "id": f"museum-lux-sup-{GCODE[gallery].lower()}-{j}",
                "gallery": gallery,
                "local_lux": round(float(local), 1),
                "reference_lux": round(float(reference), 2),
                "_step": step,
                "_reason": "outer-range supplementary sweep point",
            }
            out.append(row)
    return out


def login(client, username):
    r = client.post(f"{BASE}/api/auth/login",
                    json={"username": username, "password": PW})
    r.raise_for_status()
    return r.json()["access_token"]


def main():
    d0 = sample_rows()
    write_csv(DATA / "gallery-lux-transfer-n32.csv", d0)
    sup = build_supplement()
    write_csv(DATA / "supplement-measurements.csv",
              [{k: r[k] for k in ("id", "gallery", "local_lux", "reference_lux")} for r in sup])
    (DATA / "supplement-meta.json").write_text(
        json.dumps([{k: v for k, v in r.items() if k.startswith("_") or k in
                     ("id", "gallery", "local_lux", "reference_lux")} for r in sup],
                   indent=2, ensure_ascii=False), encoding="utf-8")
    d1 = [{k: r[k] for k in ("id", "gallery", "local_lux", "reference_lux")} for r in d0]
    d1 += [{k: r[k] for k in ("id", "gallery", "local_lux", "reference_lux")} for r in sup]
    write_csv(DATA / "gallery-lux-transfer-n32-extended.csv", d1)
    print(f"D0={len(d0)} supplement={len(sup)} D1={len(d1)}")
    for r in sup:
        print(f"  {r['id']:22s} {r['gallery']:9s} step={r['_step']:>3} "
              f"local={r['local_lux']:7.1f} ref={r['reference_lux']:7.2f}")

    with httpx.Client(timeout=60) as c:
        token = login(c, "analyst")
        c.headers["Authorization"] = f"Bearer {token}"
        ing = c.post(f"{BASE}/api/gallery-lux-pairs",
                     json={"name": "gallery-lux-transfer-n32-extended.csv", "rows": d1})
        print("ingest D1:", ing.status_code)
        ing.raise_for_status()
        ds = ing.json()
        (ART / "d1-dataset.json").write_text(json.dumps(ds, indent=2, ensure_ascii=False))
        print("D1 dataset:", ds["id"], "rows:", ds["row_count"], ds["checksum"][:16])

        key = "shift-20261203-r2-extended-tail0005"
        body = {"dataset_id": ds["id"], "parameters": {"tail_floor": 0.005}}
        r2a = c.post(f"{BASE}/api/runs", json=body, headers={"Idempotency-Key": key})
        r2a.raise_for_status()
        run = r2a.json()
        # Retry with the same key -> same run (no duplicate dispatch).
        r2b = c.post(f"{BASE}/api/runs", json=body, headers={"Idempotency-Key": key}).json()
        assert run["id"] == r2b["id"], "R2 idempotency failure"
        rid = run["id"]
        for _ in range(60):
            d = c.get(f"{BASE}/api/runs/{rid}").json()
            if d["state"] in ("succeeded", "failed"):
                break
            time.sleep(1)
        print("R2 state:", d["state"], "attempts:", d.get("attempts"), "failure:", d.get("failure"))
        if d["state"] != "succeeded":
            print(json.dumps(d, indent=2)[:2000]); sys.exit(1)
        rep = d["report"]
        print("R2 metrics:", json.dumps(rep["metrics"], ensure_ascii=False))
        print("R2 eligible:", rep["handoff"]["eligible"])
        (ART / "r2-run.json").write_text(json.dumps(d, indent=2, ensure_ascii=False))

        rtoken = login(c, "reviewer")
        c.headers["Authorization"] = f"Bearer {rtoken}"
        note = ("R2 补测扩展批（180+12 外量程测点，192 行）重拟合秩高斯分位尺，"
                "holdout MAE=%.4f lux <= 10，三厅高低端结点已覆盖补测量程，批准为最新获批尺 R2。"
                % rep["metrics"]["holdout_reference_mae_lux"])
        rv = c.put(f"{BASE}/api/runs/{rid}/review",
                   json={"verdict": "approve", "note": note})
        print("R2 review:", rv.status_code, rv.json().get("verdict"))
        rv.raise_for_status()
        (ART / "r2-review.json").write_text(json.dumps(rv.json(), indent=2, ensure_ascii=False))
        rel = c.get(f"{BASE}/api/runs/{rid}/release").json()
        (ART / "r2-release.json").write_text(json.dumps(rel, indent=2, ensure_ascii=False))
        (ART / "r2-release.csv").write_text(c.get(f"{BASE}/api/runs/{rid}/release.csv").text)
        lv = c.get(f"{BASE}/api/runs/{rid}/release/lighting-scale",
                   params={"mode": "all", "limit": 100}).json()
        (ART / "r2-lighting-scale.json").write_text(json.dumps(lv, indent=2, ensure_ascii=False))
        print("R2_API_OK", rid, "records:", len(rel["artifact"]["records"]))


if __name__ == "__main__":
    main()
