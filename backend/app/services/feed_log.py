"""投喂记录领域服务：关联养殖区和饲料采购，校验投喂量合理性。

投喂记录按批次入库回执办理：只有「实际入库」的回执对应的采购批次才能
登记消耗；报告未确认（待补报告）的批次即使仓库里另有同名饲料，也不能
被写成已经用掉的饲料。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.feed_warehouse import (
    RECEIPT_STORED,
    REQ_ISSUED,
    feed_warehouse_service,
)
from app.store import store


class FeedLogService(BaseModuleService):
    MODULE = "feed_log"
    ENTITY = "投喂批次"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "饲料类型", "投喂量", "投喂时间", "投喂区域", "操作员", "风向风力",
        "入库回执号", "领料单号", "备注",
    ]
    REQUIRED_FIELDS = ["饲料类型", "投喂量", "投喂时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交投喂批次": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def get_feed_availability(self, feed_type: str) -> dict[str, Any]:
        """查询饲料采购库存是否匹配投喂需求。"""
        purchases = store.rows("feed_purchase")
        matching = [r for r in purchases
                   if feed_type and feed_type.casefold() in str(r.get("饲料类型", "")).casefold()]
        total_purchased = sum(
            int(re.search(r"\d+", str(r.get("数量", "0"))).group())
            for r in matching
            if re.search(r"\d+", str(r.get("数量", "0")))
        )
        feed_logs = store.rows("feed_log")
        total_fed = sum(
            int(re.search(r"\d+", str(r.get("投喂量", "0"))).group())
            for r in feed_logs
            if feed_type and feed_type.casefold() in str(r.get("饲料类型", "")).casefold()
            and re.search(r"\d+", str(r.get("投喂量", "0")))
        )
        return {
            "feed_type": feed_type,
            "total_purchased_kg": total_purchased,
            "total_fed_kg": total_fed,
            "remaining_kg": max(0, total_purchased - total_fed),
        }

    def get_zone_feed_history(self, zone: str) -> list[dict[str, Any]]:
        """查询指定养殖区的投喂历史。"""
        all_logs = store.rows("feed_log")
        return [
            row for row in all_logs
            if str(row.get("投喂区域", "")) == zone
        ]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 回执校验与领料单回写跨 feed_log / feed_requisition 两个模块，统一事务提交。
        with store.edit_many(("feed_log", "feed_requisition")):
            return self._create_entry(values)

    def _validate_receipt(
        self, values: dict[str, Any], amount_kg: float, errors: list[str]
    ) -> dict[str, Any] | None:
        """投喂记录按批次入库回执办理，校验回执与领料单。"""
        receipt_no = str(values.get("入库回执号") or "").strip()
        requisition_no = str(values.get("领料单号") or "").strip()
        if not receipt_no and not requisition_no:
            return None

        receipts = store.rows("feed_receipt")
        requisitions = store.rows("feed_requisition")
        receipt = next((r for r in receipts if r.get("回执编号") == receipt_no), None)
        validated_req = next(
            (r for r in requisitions if r.get("领料单号") == requisition_no), None)

        if requisition_no:
            if validated_req is None:
                errors.append(f"领料单号 {requisition_no} 不存在")
                return None
            if validated_req["状态"] != REQ_ISSUED:
                errors.append(
                    f"领料单 {requisition_no} 当前为「{validated_req['状态']}」，"
                    "须实际发料后才能登记投喂消耗")
                return None
            if not receipt_no:
                receipt_no = validated_req["入库回执号"]
                values["入库回执号"] = receipt_no
                receipt = next((r for r in receipts if r.get("回执编号") == receipt_no), None)

        if receipt is None:
            errors.append(f"入库回执号 {receipt_no} 不存在")
            return None
        # 报告未确认的批次（待补报告）不能写成已消耗，同名饲料库存也不行
        if receipt["回执状态"] != RECEIPT_STORED:
            errors.append(
                f"批次 {receipt['采购批次号']} 质检报告未确认（待补报告），"
                "该批饲料不能登记为已消耗")
            return None
        if str(values.get("饲料类型") or "").strip() and \
                values["饲料类型"] != receipt["饲料类型"]:
            errors.append("投喂饲料类型与入库回执绑定的饲料类型不一致")
        available = feed_warehouse_service._available_kg(receipt["采购批次号"])
        # 凭已发料领料单登记时，库存已在实际发料环节扣减，这里只核对申请重量，
        # 不再重复占用可领库存；直接按回执登记时才校验批次可领余额。
        issued_through_req = (
            validated_req is not None and validated_req["状态"] == REQ_ISSUED
        )
        if not issued_through_req and amount_kg > available + 1e-9:
            errors.append(
                f"回执 {receipt_no} 批次当前可领仅 {available:g}kg，"
                f"不足以登记 {amount_kg:g}kg 投喂消耗")
        if issued_through_req and amount_kg > float(validated_req["实发kg"]) + 1e-9:
            errors.append(
                f"投喂量 {amount_kg:g}kg 超过领料单 {requisition_no} "
                f"实际发料 {float(validated_req['实发kg']):g}kg")
        return {"receipt": receipt, "requisition": validated_req}

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        errors = []
        amount = str(values.get("投喂量", ""))
        amount_kg = 0.0
        if amount:
            amt = re.search(r"[\d.]+", amount)
            if amt:
                amount_kg = float(amt.group())
                if amount_kg <= 0:
                    errors.append("投喂量必须大于0")
                if amount_kg > 5000:
                    errors.append("单次投喂量不宜超过5000kg")
        feed_zone = str(values.get("投喂区域", ""))
        if feed_zone:
            aquafarms = store.rows("aquafarm")
            if not any(feed_zone == str(r.get("海域编号", "")) or feed_zone == str(r.get("id", ""))
                      for r in aquafarms):
                errors.append(f"投喂区域 {feed_zone} 未在养殖区登记中找到")

        validated = self._validate_receipt(values, amount_kg, errors)
        if errors:
            return None, errors
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        # create_entry 已在 feed_log / feed_requisition 多模块事务内，直接写入。
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        if validated and validated["requisition"] is not None:
            validated["requisition"]["投喂记录id"] = entry["id"]
        return entry, []
