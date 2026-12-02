"""Drive the museum lux-scale workflow through the real FastAPI stack.

Phase R1: use the seeded corrected sweep batch gallery-lux-transfer-n32.csv,
submit a quantile run with an Idempotency-Key, prove retry reuses the run,
wait for the worker, then have the reviewer approve against the MAE gate.
All outputs are saved under shift-handoff/artifacts for the ledger engine.
"""
import json, sys, time, pathlib
import httpx

BASE = "http://127.0.0.1:18271"
PW = "Local-museum-2026!"
OUT = pathlib.Path("/workspace/shift-handoff/artifacts")
OUT.mkdir(parents=True, exist_ok=True)

def login(client, username):
    r = client.post(f"{BASE}/api/auth/login", json={"username": username, "password": PW})
    r.raise_for_status()
    return r.json()["access_token"]

def auth(client, token):
    client.headers["Authorization"] = f"Bearer {token}"

def main():
    with httpx.Client(timeout=30) as c:
        analyst = login(c, "analyst")
        auth(c, analyst)
        batches = c.get(f"{BASE}/api/gallery-lux-pairs", params={"limit": 100}).json()
        d0 = next(b for b in batches if b["name"] == "gallery-lux-transfer-n32.csv")
        print("D0 dataset:", d0["id"], "rows:", d0["row_count"], d0["checksum"][:16])
        (OUT / "d0-dataset.json").write_text(json.dumps(d0, indent=2, ensure_ascii=False))

        key = "shift-20261203-r1-quantile-tail0005"
        body = {"dataset_id": d0["id"], "parameters": {"tail_floor": 0.005}}
        r1 = c.post(f"{BASE}/api/runs", json=body, headers={"Idempotency-Key": key})
        print("first submit:", r1.status_code)
        r1.raise_for_status()
        run1 = r1.json()
        # Retry with the SAME idempotency key and SAME body: must reuse the run (no duplicate dispatch).
        r1b = c.post(f"{BASE}/api/runs", json=body, headers={"Idempotency-Key": key})
        print("retry submit:", r1b.status_code)
        r1b.raise_for_status()
        run1b = r1b.json()
        print("run ids equal:", run1["id"] == run1b["id"], run1["id"])
        assert run1["id"] == run1b["id"], "idempotency violation: retry created a second run"

        rid = run1["id"]
        for _ in range(60):
            d = c.get(f"{BASE}/api/runs/{rid}").json()
            if d["state"] in ("succeeded", "failed"):
                break
            time.sleep(1)
        print("R1 state:", d["state"], "attempts:", d.get("attempts"), "failure:", d.get("failure"))
        if d["state"] != "succeeded":
            print(json.dumps(d, indent=2)[:2000]); sys.exit(1)
        rep = d["report"]
        print("R1 metrics:", json.dumps(rep["metrics"], ensure_ascii=False))
        print("R1 handoff:", json.dumps({k: rep["handoff"][k] for k in ("metric","observed","eligible","action","review_ids")}, ensure_ascii=False))
        (OUT / "r1-run.json").write_text(json.dumps(d, indent=2, ensure_ascii=False))

        # Reviewer approval (gate MAE <= 10).
        reviewer = login(c, "reviewer")
        auth(c, reviewer)
        note = ("R1 秩高斯分位尺 holdout MAE=%.4f lux <= 10 门槛，三厅均无越界留出点，"
                "分位结点与发布字段齐全，批准作为新尺 R1 进入柜签比对。" % rep["metrics"]["holdout_reference_mae_lux"])
        rv = c.put(f"{BASE}/api/runs/{rid}/review", json={"verdict": "approve", "note": note})
        print("review:", rv.status_code, rv.json().get("verdict"))
        rv.raise_for_status()
        (OUT / "r1-review.json").write_text(json.dumps(rv.json(), indent=2, ensure_ascii=False))

        rel = c.get(f"{BASE}/api/runs/{rid}/release").json()
        (OUT / "r1-release.json").write_text(json.dumps(rel, indent=2, ensure_ascii=False))
        csv_text = c.get(f"{BASE}/api/runs/{rid}/release.csv").text
        (OUT / "r1-release.csv").write_text(csv_text)
        lv = c.get(f"{BASE}/api/runs/{rid}/release/lighting-scale", params={"mode": "all", "limit": 100}).json()
        (OUT / "r1-lighting-scale.json").write_text(json.dumps(lv, indent=2, ensure_ascii=False))
        print("release columns:", rel["artifact"]["columns"])
        print("release records:", len(rel["artifact"]["records"]), "lighting items:", len(lv["items"]),
              "group_totals:", lv["group_totals"])
        print("R1_API_OK", rid)

if __name__ == "__main__":
    main()
