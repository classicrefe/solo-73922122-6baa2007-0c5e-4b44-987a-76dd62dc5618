"""End-to-end API scenarios (run against a live uvicorn instance).

Scenarios
---------
A. 回避即时作废（含已交回单不再计数）+ 成功补派 + 单号新旧规则
B. 求解期间领单：求解生效前新领的单必须保留
C. 补不齐时逐稿报告缺评，回避仍然生效
D. 同一稿不能重复派给同一人 / 禁配拦截 / 限额拦截

Usage:  python -I tests/e2e_scenarios.py [base_url]
"""
import json
import sys
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS, FAILS = 0, []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAILS.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def wait_job(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"{BASE}/api/reassignments/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish")


def main():
    c = httpx.Client(base_url=BASE, timeout=10)
    print("health:", c.get(f"{BASE}/health").json())

    # ------------------------------------------------ scenario A
    print("\n=== A. 回避即时作废 + 补派 + 单号规则 ===")
    c.post(f"{BASE}/api/admin/reseed")
    before = c.get(f"{BASE}/api/batch").json()
    m1_before = next(m for m in before["manuscripts"] if m["id"] == "M1")
    check("A0 种子: M1 有两份有效评阅", len(m1_before["active_orders"]) == 2)

    rec = c.post(f"{BASE}/api/recusals",
                 json={"reviewer_id": "R1", "manuscript_id": "M1", "reason": "评阅人身份暴露"}).json()
    check("A1 回避立即作废旧单 ORD-001（已交回也作废）",
          rec["voided_order_nos"] == ["ORD-001"], json.dumps(rec, ensure_ascii=False))

    batch = c.get(f"{BASE}/api/batch").json()
    m1 = next(m for m in batch["manuscripts"] if m["id"] == "M1")
    check("A2 作废后 M1 缺 1 份，已交回单不再计数", m1["missing"] == 1, str(m1))
    forbidden = {(f["reviewer_id"], f["manuscript_id"]) for f in batch["forbidden_pairs"]}
    check("A3 禁配关系已登记", ("R1", "M1") in forbidden)
    nums = {n["no"]: n["status"] for n in batch["order_numbers"]}
    check("A4 旧号 ORD-001 退回号池", nums["ORD-001"] == "returned")
    other_active = [a["order_no"] for a in batch["assignments"]
                    if a["status"] in ("pending", "claimed", "submitted")]
    check("A5 其余 9 张单全部保留", set(other_active) == {f"ORD-{i:03d}" for i in range(2, 11)})

    job = c.post(f"{BASE}/api/reassignments", json={"delay_ms": 0}).json()
    report = wait_job(c, job["job_id"])["report"]
    check("A6 换审作业完成且无缺评", report["shortages"] == {}, json.dumps(report, ensure_ascii=False))
    check("A7 补派 1 张新单", len(report["new_orders"]) == 1, json.dumps(report["new_orders"]))
    new_no = report["new_orders"][0]["order_no"]
    check("A8 新单发到 M1 且不是 R1",
          report["new_orders"][0]["manuscript_id"] == "M1"
          and report["new_orders"][0]["reviewer_id"] != "R1")
    check("A9 换人发新号（ORD-011），旧号不复用", new_no == "ORD-011", new_no)
    check("A10 未改派的单沿用原号",
          set(report["kept_order_nos"]) == {f"ORD-{i:03d}" for i in range(2, 11)})
    batch = c.get(f"{BASE}/api/batch").json()
    m1 = next(m for m in batch["manuscripts"] if m["id"] == "M1")
    check("A11 补派后 M1 回到 2 份", m1["missing"] == 0 and len(m1["active_orders"]) == 2)
    nums = {n["no"]: n["status"] for n in batch["order_numbers"]}
    check("A12 新号 in_use，旧号保持 returned",
          nums["ORD-011"] == "in_use" and nums["ORD-001"] == "returned")

    # ------------------------------------------------ scenario B
    print("\n=== B. 求解期间照常领单/交回，生效前新领的单保留 ===")
    c.post(f"{BASE}/api/admin/reseed")
    c.post(f"{BASE}/api/recusals", json={"reviewer_id": "R1", "manuscript_id": "M1"})
    # give R2 head-room so ORD-005 can actually be claimed mid-solving
    c.put(f"{BASE}/api/reviewers/quota", json={"reviewer_id": "R2", "quota": 3})
    job = c.post(f"{BASE}/api/reassignments", json={"delay_ms": 1500}).json()
    time.sleep(0.3)  # 求解进行中
    # ORD-005 is R2's pending order; R2 currently uses 1 of 2 quota slots
    claim = c.post(f"{BASE}/api/orders/claim", json={"order_no": "ORD-005"}).json()
    check("B1 求解期间未领原单可正常领取", claim["status"] == "claimed", str(claim))
    submit = c.post(f"{BASE}/api/orders/submit", json={"order_no": "ORD-003"}).json()
    check("B2 求解期间已领单可正常交回", submit["status"] == "submitted", str(submit))
    done = wait_job(c, job["job_id"])["report"]
    check("B3 生效前新领的 ORD-005 被保留", "ORD-005" in done["kept_order_nos"],
          json.dumps(done, ensure_ascii=False))
    check("B4 交回的 ORD-003 被保留", "ORD-003" in done["kept_order_nos"])
    batch = c.get(f"{BASE}/api/batch").json()
    orders = {a["order_no"]: a["status"] for a in batch["assignments"]}
    check("B5 ORD-005 状态仍为 claimed", orders["ORD-005"] == "claimed")
    check("B6 ORD-003 状态仍为 submitted", orders["ORD-003"] == "submitted")
    check("B7 全批最终无缺评", batch["total_missing"] == 0, str(batch["total_missing"]))

    # ------------------------------------------------ scenario C
    print("\n=== C. 补不齐：逐稿缺评 + 回避照常生效 ===")
    c.post(f"{BASE}/api/admin/reseed")
    c.put(f"{BASE}/api/reviewers/quota", json={"reviewer_id": "R3", "quota": 3})
    # R1 与 M1 回避；再把 M1 的其余可能人选全部禁配，只剩无人可补
    c.post(f"{BASE}/api/recusals", json={"reviewer_id": "R1", "manuscript_id": "M1"})
    for r in ("R3", "R4"):
        c.post(f"{BASE}/api/recusals", json={"reviewer_id": r, "manuscript_id": "M1"})
    # R2 已在评 M1（ORD-002 claimed），且禁配不能重复同人，故 M1 缺 1
    done = wait_job(c, c.post(f"{BASE}/api/reassignments", json={"delay_ms": 0}).json()["job_id"])["report"]
    check("C1 报告 M1 缺 1 份", done["shortages"] == {"M1": 1}, json.dumps(done["shortages"]))
    check("C2 没有产生补派单", done["new_orders"] == [])
    batch = c.get(f"{BASE}/api/batch").json()
    m1 = next(m for m in batch["manuscripts"] if m["id"] == "M1")
    check("C3 批次视图同样显示 M1 缺 1", m1["missing"] == 1)
    # 即使手工派单也不能违反回避/不重派
    r1 = c.post(f"{BASE}/api/orders", json={"manuscript_id": "M1", "reviewer_id": "R1"})
    check("C4 禁配对手工派单返回 409", r1.status_code == 409, str(r1.status_code))
    r2 = c.post(f"{BASE}/api/orders", json={"manuscript_id": "M1", "reviewer_id": "R2"})
    check("C5 同人重派返回 409", r2.status_code == 409, str(r2.status_code))

    # ------------------------------------------------ scenario D
    print("\n=== D. 限额与重复领取保护 ===")
    c.post(f"{BASE}/api/admin/reseed")
    # R2 holds ORD-002(claimed) + ORD-005(pending): shrink the quota to 1
    c.put(f"{BASE}/api/reviewers/quota", json={"reviewer_id": "R2", "quota": 1})
    r = c.post(f"{BASE}/api/orders", json={"manuscript_id": "M4", "reviewer_id": "R2"})
    check("D1 超过本批评阅限额返回 409", r.status_code == 409, str(r.status_code))
    c.put(f"{BASE}/api/reviewers/quota", json={"reviewer_id": "R2", "quota": 3})
    ok = c.post(f"{BASE}/api/orders/claim", json={"order_no": "ORD-005"})
    check("D2 未领单可领取", ok.status_code == 200)
    again = c.post(f"{BASE}/api/orders/claim", json={"order_no": "ORD-005"})
    check("D3 重复领取返回 409", again.status_code == 409)
    bad = c.post(f"{BASE}/api/orders/claim", json={"order_no": "NOPE"})
    check("D4 不存在的单号返回 404", bad.status_code == 404)
    r = c.post(f"{BASE}/api/recusals", json={"reviewer_id": "R9", "manuscript_id": "M1"})
    check("D5 回避未知评阅人返回 404", r.status_code == 404)

    print(f"\n{'=' * 50}\n{PASS} checks passed, {len(FAILS)} failed")
    if FAILS:
        print(json.dumps(FAILS, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
