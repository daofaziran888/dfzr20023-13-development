"""饲料批量到货验收、批次入库回执与领料协同的端到端测试。

覆盖场景：
- 同车 A12/A13 批量验收，逐条得到实际入库 / 待补报告结果；
- 重复提交整车验收幂等，A12 的 100kg 不会二次入库，响应丢失可取原回执；
- 报告号与采购批次强绑定，同车另一批的报告不能让 A13 可领；
- A13 报告未确认时 80kg 领料保持待核验，不能发料、不能登记为已消耗；
- 报告补传后 FIFO 重排，已预留重量受保护，断线重发不重复扣量；
- 库存不足退回重新领料；投喂记录按批次入库回执办理。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


class FeedWarehouseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tempdir.name) / "warehouse.sqlite3")
        cls._patcher = patch.dict(os.environ, {"WORKBENCH_DB": db_path})
        cls._patcher.start()
        from app.main import app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        cls.tempdir.cleanup()

    def accept_truck(self, **overrides):
        payload = {
            "vehicle": "闽D-T001",
            "items": [
                {"batch_no": "A12", "feed_type": "沉性颗粒饲料", "qty": 100,
                 "report_no": "QC-A12-001", "report_confirmed": True},
                {"batch_no": "A13", "feed_type": "沉性颗粒饲料", "qty": 100,
                 "report_no": "", "report_confirmed": False},
            ],
        }
        payload.update(overrides)
        return self.client.post("/api/feed-warehouse/arrivals/accept", json=payload)

    # ---------------- 批量验收与回执 ----------------

    def test_01_batch_accept_returns_per_batch_results(self):
        resp = self.accept_truck()
        self.assertEqual(resp.status_code, 200)
        data = resp.json()["data"]
        self.assertEqual(data["入库批次数"], 1)
        self.assertEqual(data["待补批次数"], 1)
        by_batch = {item["采购批次号"]: item for item in data["结果"]}
        self.assertEqual(by_batch["A12"]["回执状态"], "实际入库")
        self.assertEqual(by_batch["A12"]["实际入库kg"], 100.0)
        self.assertEqual(by_batch["A13"]["回执状态"], "待补报告")
        self.assertEqual(by_batch["A13"]["实际入库kg"], 0.0)

    def test_02_receipts_split_available_and_waiting(self):
        data = self.client.get("/api/feed-warehouse/receipts").json()
        available = {r["采购批次号"]: r for r in data["available"]}
        waiting = {r["采购批次号"]: r for r in data["waiting_report"]}
        self.assertIn("A12", available)
        self.assertIn("A13", waiting)
        self.assertEqual(data["available_kg"], 100.0)
        self.assertEqual(data["waiting_kg"], 100.0)

    def test_03_duplicate_accept_is_idempotent_and_keeps_original_receipt(self):
        first = self.client.get("/api/feed-warehouse/receipts/A12").json()["receipt"]
        resp = self.accept_truck()
        results = {item["采购批次号"]: item for item in resp.json()["data"]["结果"]}
        self.assertTrue(results["A12"]["幂等"])
        self.assertTrue(results["A13"]["幂等"])
        self.assertEqual(results["A12"]["回执编号"], first["回执编号"])
        # A12 仍然只有 100kg，重复提交没有再入一次
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A12"]["实际入库kg"], 100.0)
        # 首次响应丢失后，可按采购批次取得同一份原回执
        again = self.client.get("/api/feed-warehouse/receipts/A12").json()["receipt"]
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["回执编号"], "RCV-A12")

    def test_04_accept_requires_vehicle_and_items(self):
        resp = self.client.post("/api/feed-warehouse/arrivals/accept",
                                json={"vehicle": "", "items": []})
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("车次", body["message"])

    def test_05_each_arrival_must_bind_batch_and_report_independently(self):
        # A13 必须用自己批次的报告确认；A12 的报告存在不改变 A13 的待补状态
        a13_before = self.client.get("/api/feed-warehouse/receipts/A13").json()["receipt"]
        self.assertEqual(a13_before["回执状态"], "待补报告")
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A13"]["可领kg"], 0.0)

    # ---------------- 领料请求与报告补传同窗 ----------------

    def test_06_requisition_before_report_waits_and_cannot_issue(self):
        resp = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A13-01", "batch_no": "A13",
            "feed_type": "沉性颗粒饲料", "qty": 80, "team": "一班"})
        body = resp.json()["data"]
        self.assertEqual(body["请求"]["状态"], "待核验")
        self.assertIn("库管", body["办理结论"])
        # 仓库未实际放货：待核验状态不能发料
        issue = self.client.post("/api/feed-warehouse/requisitions/issue",
                                 json={"token": "HH-A13-01"})
        self.assertFalse(issue.json()["ok"])

    def test_07_second_shift_request_is_also_queued(self):
        resp = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A13-02", "batch_no": "A13",
            "feed_type": "沉性颗粒饲料", "qty": 50, "team": "二班"})
        self.assertEqual(resp.json()["data"]["请求"]["状态"], "待核验")

    def test_08_requisition_retry_is_idempotent_without_double_allocation(self):
        first = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A13-01", "batch_no": "A13",
            "feed_type": "沉性颗粒饲料", "qty": 80, "team": "一班"}).json()["data"]
        self.assertTrue(first["幂等"])
        self.assertEqual(first["请求"]["id"], 1)

    def test_09_a12_requisition_reserves_and_issues_once(self):
        resp = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A12-01", "batch_no": "A12",
            "feed_type": "沉性颗粒饲料", "qty": 100, "team": "一班"})
        self.assertEqual(resp.json()["data"]["请求"]["状态"], "已预留")
        issue = self.client.post("/api/feed-warehouse/requisitions/issue",
                                 json={"token": "HH-A12-01"})
        self.assertEqual(issue.json()["data"]["最终入扣kg"], 100.0)
        # 重复发料幂等，不再扣量
        again = self.client.post("/api/feed-warehouse/requisitions/issue",
                                 json={"token": "HH-A12-01"})
        self.assertTrue(again.json()["ok"])
        self.assertTrue(again.json()["data"]["幂等"])
        # 断线重发领料请求仍指向已发料的原请求
        retry = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A12-01", "batch_no": "A12",
            "feed_type": "沉性颗粒饲料", "qty": 100, "team": "一班"}).json()["data"]
        self.assertTrue(retry["幂等"])
        self.assertEqual(retry["请求"]["状态"], "已发料")
        self.assertEqual(retry["请求"]["实发kg"], 100.0)
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A12"]["已发料kg"], 100.0)
        self.assertEqual(ledger["A12"]["可领kg"], 0.0)

    def test_10_report_confirmation_releases_only_its_own_batch_fifo(self):
        resp = self.client.post("/api/feed-warehouse/reports/confirm",
                                json={"batch_no": "A13", "report_no": "QC-A13-SUP-001"})
        body = resp.json()["data"]
        self.assertFalse(body["幂等"])
        decided = {item["请求令牌"]: item for item in body["重排领料请求"]}
        # 先到的一班 80kg 获得预留；二班 50kg 因只剩 20kg 被退回重新领料
        self.assertEqual(decided["HH-A13-01"]["状态"], "已预留")
        self.assertEqual(decided["HH-A13-01"]["预留kg"], 80.0)
        self.assertEqual(decided["HH-A13-02"]["状态"], "待重新领料")
        receipt = self.client.get("/api/feed-warehouse/receipts/A13").json()["receipt"]
        self.assertEqual(receipt["回执状态"], "实际入库")
        self.assertEqual(receipt["报告号"], "QC-A13-SUP-001")

    def test_11_report_confirmation_is_idempotent(self):
        resp = self.client.post("/api/feed-warehouse/reports/confirm",
                                json={"batch_no": "A13", "report_no": "QC-A13-SUP-001"})
        self.assertTrue(resp.json()["data"]["幂等"])

    def test_12_reserved_weight_protected_against_later_request(self):
        # 新的合法请求只能看到扣除一班预留后的余额，不能占用 80kg
        resp = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A13-03", "batch_no": "A13",
            "feed_type": "沉性颗粒饲料", "qty": 30, "team": "三班"})
        self.assertEqual(resp.json()["data"]["请求"]["状态"], "待重新领料")
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A13"]["已预留kg"], 80.0)
        self.assertEqual(ledger["A13"]["可领kg"], 20.0)

    def test_13_issue_first_shift_then_retry_does_not_consume_second_shift(self):
        issue = self.client.post("/api/feed-warehouse/requisitions/issue",
                                 json={"token": "HH-A13-01"})
        self.assertEqual(issue.json()["data"]["最终入扣kg"], 80.0)
        # 手持终端断线重发：仍返回原已发料请求，重量不重复扣
        retry = self.client.post("/api/feed-warehouse/requisitions", json={
            "token": "HH-A13-01", "batch_no": "A13",
            "feed_type": "沉性颗粒饲料", "qty": 80, "team": "一班"}).json()["data"]
        self.assertTrue(retry["幂等"])
        self.assertEqual(retry["请求"]["状态"], "已发料")
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A13"]["已发料kg"], 80.0)
        self.assertEqual(ledger["A13"]["可领kg"], 20.0)

    def test_14_query_requisition_reports_next_step_and_final_deduction(self):
        data = self.client.get("/api/feed-warehouse/requisitions/HH-A13-01").json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["最终入扣kg"], 80.0)
        waiting = self.client.get("/api/feed-warehouse/requisitions/HH-A13-02").json()
        self.assertFalse(waiting["能否续办"])
        self.assertIn("重新领料", waiting["办理结论"])

    def test_15_reapply_creates_new_request_and_closes_original(self):
        resp = self.client.post("/api/feed-warehouse/requisitions/reapply",
                                json={"token": "HH-A13-02"})
        body = resp.json()["data"]
        self.assertEqual(body["请求"]["请求令牌"], "HH-A13-02-R1")
        self.assertEqual(body["请求"]["重提次数"], 1)
        original = self.client.get("/api/feed-warehouse/requisitions/HH-A13-02").json()["请求"]
        self.assertEqual(original["状态"], "已取消")

    # ---------------- 投喂记录按批次回执办理 ----------------

    def test_16_feed_log_cannot_consume_unconfirmed_batch_even_with_same_name_stock(self):
        # 新到一批 A14 与已入库 A12 同名饲料，但 A14 报告未确认
        self.client.post("/api/feed-warehouse/arrivals/accept", json={
            "vehicle": "闽D-T002",
            "items": [{"batch_no": "A14", "feed_type": "沉性颗粒饲料",
                       "qty": 100, "report_no": "", "report_confirmed": False}]})
        resp = self.client.post("/api/feed_log", json={"values": {
            "饲料类型": "沉性颗粒饲料", "投喂量": "80kg",
            "投喂时间": "2026-12-05 08:00", "投喂区域": "AQUA-001",
            "入库回执号": "RCV-A14"}})
        self.assertFalse(resp.json()["ok"])
        self.assertIn("质检报告未确认", resp.json()["message"])

    def test_17_feed_log_against_receipt_respects_available_stock(self):
        resp = self.client.post("/api/feed_log", json={"values": {
            "饲料类型": "沉性颗粒饲料", "投喂量": "999kg",
            "投喂时间": "2026-12-05 08:00", "投喂区域": "AQUA-001",
            "入库回执号": "RCV-A12"}})
        self.assertFalse(resp.json()["ok"])
        self.assertIn("可领", resp.json()["message"])

    def test_18_feed_log_via_issued_requisition_does_not_double_deduct(self):
        # A13 一班已发料 80kg，凭领料单登记投喂不再重复占用库存
        resp = self.client.post("/api/feed_log", json={"values": {
            "饲料类型": "沉性颗粒饲料", "投喂量": "80kg",
            "投喂时间": "2026-12-05 09:00", "投喂区域": "AQUA-002",
            "领料单号": "REQ-0001"}})
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["entry"]["入库回执号"], "RCV-A13")
        ledger = {x["采购批次号"]: x
                  for x in self.client.get("/api/feed-warehouse/stock").json()["items"]}
        self.assertEqual(ledger["A13"]["已发料kg"], 80.0)

    def test_19_feed_log_rejects_unissued_requisition(self):
        # 三班请求因库存不足处于待重新领料，未实际发料不能登记投喂
        req_no = self.client.get(
            "/api/feed-warehouse/requisitions/HH-A13-03").json()["请求"]["领料单号"]
        resp = self.client.post("/api/feed_log", json={"values": {
            "饲料类型": "沉性颗粒饲料", "投喂量": "10kg",
            "投喂时间": "2026-12-05 10:00", "投喂区域": "AQUA-002",
            "领料单号": req_no}})
        self.assertFalse(resp.json()["ok"])

    def test_20_arrival_status_synced_to_requisition_listing(self):
        items = self.client.get("/api/feed-warehouse/requisitions").json()["items"]
        by_token = {item["请求令牌"]: item for item in items}
        self.assertEqual(by_token["HH-A13-01"]["状态"], "已发料")
        self.assertEqual(by_token["HH-A13-03"]["状态"], "待重新领料")
        # 待补报告的到货在补报确认后同步为已入库
        arrivals = self.client.get("/api/feed-warehouse/arrivals").json()["items"]
        a13 = next(item for item in arrivals if item["采购批次号"] == "A13")
        self.assertEqual(a13["验收状态"], "已入库")


if __name__ == "__main__":
    unittest.main()
