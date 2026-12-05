"""饲料仓储领域服务：同车批量验收、批次入库回执与领料请求的全链路状态流转。

设计要点：
- 每条到货批次与采购批次号、质检报告号强绑定，按采购批次号做验收幂等，
  重复提交整车验收只返回原回执，绝不重复增加可领库存。
- 报告未确认的批次只生成「待补报告」回执，可领数量为 0；同车另一批的
  报告不能让本批获得可领数量。
- 领料请求按手持终端令牌（token）幂等，断线重发不会重复扣量；报告补传
  确认后按请求先后（FIFO）为待核验请求预留库存，已分给另一班的重量受
  预留保护，不被后来者消耗。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.store import store

WAREHOUSE_MODULES = ("feed_arrival", "feed_receipt", "feed_requisition")

# 到货验收状态
ARRIVAL_PENDING = "待验收"
ARRIVAL_STORED = "已入库"
ARRIVAL_WAIT_REPORT = "待补报告"

# 入库回执状态
RECEIPT_STORED = "实际入库"
RECEIPT_WAIT_REPORT = "待补报告"

# 领料请求状态
REQ_WAITING = "待核验"      # 报告未确认或暂无库存，等待凭证核验/补报
REQ_RESERVED = "已预留"     # 库存已按请求预留，等待实际发料
REQ_ISSUED = "已发料"       # 仓库已实际放料并扣减库存
REQ_REAPPLY = "待重新领料"  # 库存不足，原请求需回到经办重新办理
REQ_CANCELLED = "已取消"

ACTIVE_REQ_STATUSES = (REQ_WAITING, REQ_RESERVED, REQ_REAPPLY)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _kg(value: Any) -> float:
    """从「100kg」之类的文本中解析重量，纯数字按 kg 处理。"""
    match = re.search(r"[\d.]+", str(value if value is not None else ""))
    return float(match.group()) if match else 0.0


class FeedWarehouseService:
    """饲料到货、回执与领料的领域逻辑，所有写操作在多模块事务内完成。"""

    # ----------------------------- 只读查询 -----------------------------

    def list_arrivals(self) -> list[dict[str, Any]]:
        return list(store.rows("feed_arrival"))

    def list_receipts(self) -> dict[str, Any]:
        """投喂端据此分开「可领」与「待补报告」的货。"""
        receipts = store.rows("feed_receipt")
        available, waiting = [], []
        for receipt in receipts:
            (available if receipt["回执状态"] == RECEIPT_STORED else waiting).append(receipt)
        return {
            "available": available,
            "waiting_report": waiting,
            "available_kg": sum(float(r["实际入库kg"]) for r in available),
            "waiting_kg": sum(float(r["到货kg"]) for r in waiting),
        }

    def get_receipt(self, batch_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows("feed_receipt") if r["采购批次号"] == batch_no),
            None,
        )

    def stock_ledger(self) -> list[dict[str, Any]]:
        """按采购批次号汇总可领库存、预留与已扣数量。"""
        ledger = []
        for receipt in store.rows("feed_receipt"):
            batch_no = receipt["采购批次号"]
            reserved, issued = self._committed_kg(batch_no)
            ledger.append({
                "采购批次号": batch_no,
                "饲料类型": receipt["饲料类型"],
                "报告号": receipt["报告号"],
                "回执状态": receipt["回执状态"],
                "实际入库kg": receipt["实际入库kg"],
                "已预留kg": reserved,
                "已发料kg": issued,
                "可领kg": self._available_kg(batch_no),
            })
        return ledger

    def list_requisitions(self, status: str | None = None) -> list[dict[str, Any]]:
        rows = store.rows("feed_requisition")
        if status:
            rows = [r for r in rows if r["状态"] == status]
        return list(rows)

    def get_requisition(self, token: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows("feed_requisition") if r["请求令牌"] == token),
            None,
        )

    def _receipt(self, batch_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows("feed_receipt") if r["采购批次号"] == batch_no),
            None,
        )

    def _committed_kg(self, batch_no: str) -> tuple[float, float]:
        """返回 (已预留重量, 已实际发料重量)。"""
        reserved = issued = 0.0
        for req in store.rows("feed_requisition"):
            if req["采购批次号"] != batch_no:
                continue
            if req["状态"] == REQ_RESERVED:
                reserved += float(req["预留kg"])
            elif req["状态"] == REQ_ISSUED:
                issued += float(req["实发kg"] or req["申请kg"])
        return reserved, issued

    def _available_kg(self, batch_no: str) -> float:
        """可领库存 = 实际入库 - 已预留 - 已发料；待补报告批次恒为 0。"""
        receipt = self._receipt(batch_no)
        if receipt is None or receipt["回执状态"] != RECEIPT_STORED:
            return 0.0
        reserved, issued = self._committed_kg(batch_no)
        return max(0.0, float(receipt["实际入库kg"]) - reserved - issued)

    # ----------------------------- 批量验收 -----------------------------

    def accept_arrivals(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """仓管多选同车到货一次提交，逐条产出实际入库或待补报告结果。

        按采购批次号幂等：已验收过的批次再次提交（含响应丢失后的重试）
        直接返回原回执，不会重复入库。
        """
        vehicle = str(payload.get("vehicle") or payload.get("车次") or "").strip()
        items = payload.get("items") or payload.get("arrivals") or []
        if not vehicle:
            return None, "缺少车次，无法登记同车到货"
        if not isinstance(items, list) or not items:
            return None, "至少选择一条到货批次"

        normalized: list[dict[str, Any]] = []
        for item in items:
            batch_no = str(item.get("batch_no") or item.get("采购批次号") or "").strip()
            report_no = str(item.get("report_no") or item.get("报告号") or "").strip()
            feed_type = str(item.get("feed_type") or item.get("饲料类型") or "").strip()
            qty = _kg(item.get("qty") if item.get("qty") is not None else item.get("数量"))
            if not batch_no:
                return None, "存在缺少采购批次号的到货记录"
            if not feed_type:
                return None, f"到货批次 {batch_no} 缺少饲料类型"
            if qty <= 0:
                return None, f"到货批次 {batch_no} 的到货重量必须大于0"
            normalized.append({
                "采购批次号": batch_no, "报告号": report_no, "饲料类型": feed_type,
                "到货kg": qty, "随车报告齐全": bool(item.get("report_confirmed",
                                                         bool(report_no))),
            })

        with store.edit_many(WAREHOUSE_MODULES):
            arrivals = store.rows("feed_arrival")
            receipts = store.rows("feed_receipt")
            results = []
            reevaluate_batches: set[str] = set()

            for data in normalized:
                batch_no = data["采购批次号"]
                existing = next(
                    (r for r in receipts if r["采购批次号"] == batch_no), None)
                if existing is not None:
                    # 幂等：重试整车验收时返回原回执，不重复入库
                    results.append({
                        "采购批次号": batch_no, "幂等": True,
                        "回执编号": existing["回执编号"],
                        "回执状态": existing["回执状态"],
                        "实际入库kg": existing["实际入库kg"],
                        "message": "该批次已验收，返回原批次入库回执",
                    })
                    continue

                report_confirmed = bool(data["报告号"]) and data["随车报告齐全"]
                receipt_status = RECEIPT_STORED if report_confirmed else RECEIPT_WAIT_REPORT
                arrival_status = ARRIVAL_STORED if report_confirmed else ARRIVAL_WAIT_REPORT
                stored_kg = data["到货kg"] if report_confirmed else 0.0

                arrival_id = _next_id(arrivals)
                arrival = {
                    "id": arrival_id, "status": arrival_status,
                    "pending": arrival_status != ARRIVAL_STORED,
                    "abnormal": arrival_status == ARRIVAL_WAIT_REPORT,
                    "车次": vehicle, "采购批次号": batch_no, "饲料类型": data["饲料类型"],
                    "报告号": data["报告号"], "到货kg": data["到货kg"],
                    "验收状态": arrival_status, "验收时间": _now(),
                }
                arrivals.append(arrival)

                receipt = {
                    "id": _next_id(receipts),
                    "回执编号": f"RCV-{batch_no}",
                    "采购批次号": batch_no, "饲料类型": data["饲料类型"],
                    "报告号": data["报告号"], "车次": vehicle,
                    "到货kg": data["到货kg"], "实际入库kg": stored_kg,
                    "回执状态": receipt_status,
                    "报告确认": report_confirmed,
                    "关联到货id": arrival_id,
                    "验收时间": _now(), "补报确认时间": None,
                }
                receipts.append(receipt)
                results.append({
                    "采购批次号": batch_no, "幂等": False,
                    "回执编号": receipt["回执编号"], "回执状态": receipt_status,
                    "实际入库kg": stored_kg,
                    "message": "实际入库" if report_confirmed else "待补报告，暂不可领",
                })
                if report_confirmed:
                    reevaluate_batches.add(batch_no)

            for batch_no in reevaluate_batches:
                self._reevaluate_waiting(batch_no)

            return {
                "ok": True, "车次": vehicle, "结果": results,
                "入库批次数": sum(1 for r in results if r["回执状态"] == RECEIPT_STORED),
                "待补批次数": sum(1 for r in results if r["回执状态"] == RECEIPT_WAIT_REPORT),
            }, "同车到货批量验收完成"

    def confirm_report(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """库管先点检质量凭据：补报的质检报告确认后，回执才转为实际入库。

        报告号必须与采购批次号一一绑定，同车另一批的报告不能让本批可领。
        确认后按 FIFO 重排该批次的待核验领料请求。
        """
        batch_no = str(payload.get("batch_no") or payload.get("采购批次号") or "").strip()
        report_no = str(payload.get("report_no") or payload.get("报告号") or "").strip()
        if not batch_no or not report_no:
            return None, "补报确认需要采购批次号与报告号"

        with store.edit_many(WAREHOUSE_MODULES):
            receipt = self._receipt(batch_no)
            if receipt is None:
                return None, f"采购批次 {batch_no} 尚未到货验收，无法确认报告"
            if receipt["回执状态"] == RECEIPT_STORED:
                return {
                    "ok": True, "幂等": True, "回执": receipt,
                    "message": "报告此前已确认，返回原回执",
                }, "报告已确认"

            receipt["报告号"] = report_no
            receipt["报告确认"] = True
            receipt["回执状态"] = RECEIPT_STORED
            receipt["实际入库kg"] = receipt["到货kg"]
            receipt["补报确认时间"] = _now()

            for arrival in store.rows("feed_arrival"):
                if arrival["采购批次号"] == batch_no:
                    arrival["验收状态"] = ARRIVAL_STORED
                    arrival["status"] = ARRIVAL_STORED
                    arrival["pending"] = False
                    arrival["abnormal"] = False
                    arrival["报告号"] = report_no

            decided = self._reevaluate_waiting(batch_no)
            return {
                "ok": True, "幂等": False, "回执": receipt,
                "重排领料请求": decided,
            }, f"批次 {batch_no} 质检报告已确认，实际入库 {receipt['实际入库kg']}kg"

    # ----------------------------- 领料请求 -----------------------------

    def submit_requisition(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """投喂端手持终端提交领料申请；按请求令牌幂等，断线重发不重复扣量。"""
        token = str(payload.get("token") or payload.get("请求令牌") or "").strip()
        batch_no = str(payload.get("batch_no") or payload.get("采购批次号") or "").strip()
        feed_type = str(payload.get("feed_type") or payload.get("饲料类型") or "").strip()
        qty = _kg(payload.get("qty") if payload.get("qty") is not None else payload.get("数量"))
        team = str(payload.get("team") or payload.get("班组") or "").strip()
        if not token:
            return None, "缺少手持终端请求令牌"
        if not batch_no or not feed_type:
            return None, "领料申请需要采购批次号与饲料类型"
        if qty <= 0:
            return None, "领料重量必须大于0"

        with store.edit_many(WAREHOUSE_MODULES):
            existing = self.get_requisition(token)
            if existing is not None and existing["状态"] != REQ_CANCELLED:
                # 断线重发：返回原请求与当前办理结论，绝不再次分配重量
                return {
                    "ok": True, "幂等": True, "请求": existing,
                    "办理结论": self._decision(existing),
                    "message": "该领料请求已提交，返回原办理结论",
                }, "领料请求已存在"

            receipt = self._receipt(batch_no)
            reqs = store.rows("feed_requisition")
            req = {
                "id": _next_id(reqs),
                "领料单号": f"REQ-{_next_id(reqs):04d}",
                "请求令牌": token, "采购批次号": batch_no, "饲料类型": feed_type,
                "班组": team or "未填写", "申请kg": qty, "预留kg": 0.0, "实发kg": 0.0,
                "状态": REQ_WAITING, "待核验原因": "", "需谁核验": "库管点检质量凭据",
                "申请时间": _now(), "更新时间": _now(),
                "重提次数": 0, "来源请求令牌": "",
                "入库回执号": receipt["回执编号"] if receipt else "",
            }
            reqs.append(req)
            self._evaluate(req)
            return {"ok": True, "幂等": False, "请求": req,
                    "办理结论": self._decision(req)}, "领料申请已受理"

    def issue_material(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """库管点检质量凭据后，由领料员办理实际发料并扣减库存。"""
        token = str(payload.get("token") or payload.get("请求令牌") or "").strip()
        if not token:
            return None, "缺少领料请求令牌"
        with store.edit_many(WAREHOUSE_MODULES):
            req = self.get_requisition(token)
            if req is None:
                return None, "领料请求不存在"
            if req["状态"] == REQ_ISSUED:
                return {"ok": True, "幂等": True, "请求": req,
                        "message": "该请求已实际发料，重复提交不再扣量"}, "已发料"
            if req["状态"] != REQ_RESERVED:
                return None, (f"请求当前为「{req['状态']}」，"
                              f"原因：{req.get('待核验原因') or '未预留库存'}，不能发料")
            req["状态"] = REQ_ISSUED
            req["实发kg"] = req["预留kg"]
            req["更新时间"] = _now()
            return {"ok": True, "请求": req,
                    "最终入扣kg": req["实发kg"]}, f"实际发料 {req['实发kg']}kg"

    def reapply_requisition(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """库存不足被退回的请求回到经办重新领料，作为新请求重新排队。"""
        token = str(payload.get("token") or payload.get("请求令牌") or "").strip()
        if not token:
            return None, "缺少领料请求令牌"
        with store.edit_many(WAREHOUSE_MODULES):
            previous = self.get_requisition(token)
            if previous is None:
                return None, "原领料请求不存在"
            if previous["状态"] != REQ_REAPPLY:
                return None, f"仅「{REQ_REAPPLY}」状态的请求可以重新办理，当前为「{previous['状态']}」"

            reqs = store.rows("feed_requisition")
            new_token = f"{token}-R{int(previous['重提次数']) + 1}"
            req = {
                "id": _next_id(reqs),
                "领料单号": f"REQ-{_next_id(reqs):04d}",
                "请求令牌": new_token,
                "采购批次号": previous["采购批次号"],
                "饲料类型": previous["饲料类型"], "班组": previous["班组"],
                "申请kg": previous["申请kg"], "预留kg": 0.0, "实发kg": 0.0,
                "状态": REQ_WAITING, "待核验原因": "", "需谁核验": "库管点检质量凭据",
                "申请时间": _now(), "更新时间": _now(),
                "重提次数": int(previous["重提次数"]) + 1,
                "来源请求令牌": token,
                "入库回执号": previous["入库回执号"],
            }
            previous["状态"] = REQ_CANCELLED
            previous["更新时间"] = _now()
            reqs.append(req)
            self._evaluate(req)
            return {"ok": True, "请求": req, "办理结论": self._decision(req),
                    "message": "原请求已关闭，重新领料请求已排队"}, "重新领料已受理"

    def cancel_requisition(self, token: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit_many(WAREHOUSE_MODULES):
            req = self.get_requisition(token)
            if req is None:
                return None, "领料请求不存在"
            if req["状态"] in (REQ_ISSUED, REQ_CANCELLED):
                return None, f"请求已{req['状态']}，不能取消"
            req["状态"] = REQ_CANCELLED
            req["更新时间"] = _now()
            return {"ok": True, "请求": req}, "领料请求已取消"

    def query_requisition(self, token: str) -> dict[str, Any]:
        """报告补传与领料同窗时，领料员据此查能否续办、等谁核验、最终入扣量。"""
        req = self.get_requisition(token)
        if req is None:
            return {"ok": False, "message": f"未找到请求令牌 {token} 的领料申请"}
        receipt = self._receipt(req["采购批次号"])
        return {
            "ok": True, "请求": req,
            "能否续办": req["状态"] in (REQ_WAITING, REQ_RESERVED),
            "需等谁核验": req["需谁核验"] if req["状态"] == REQ_WAITING else "",
            "回执状态": receipt["回执状态"] if receipt else "尚未到货",
            "当前可领kg": self._available_kg(req["采购批次号"]),
            "最终入扣kg": req["实发kg"] if req["状态"] == REQ_ISSUED else 0.0,
            "办理结论": self._decision(req),
        }

    # ----------------------------- 内部状态机 -----------------------------

    def _evaluate(self, req: dict[str, Any]) -> None:
        """对单条领料请求做一次办理判定（必须在写事务内调用）。"""
        batch_no = req["采购批次号"]
        receipt = self._receipt(batch_no)
        req["更新时间"] = _now()
        if receipt is None:
            req["状态"] = REQ_WAITING
            req["待核验原因"] = "采购批次尚未到货验收"
            req["需谁核验"] = "仓管办理整车到货验收"
            return
        if receipt["回执状态"] != RECEIPT_STORED:
            req["状态"] = REQ_WAITING
            req["待核验原因"] = f"质检报告 {receipt['报告号'] or '缺失'} 未确认，饲料不可领"
            req["需谁核验"] = "库管点检并确认质检补报"
            return
        available = self._available_kg(batch_no)
        if available + 1e-9 >= float(req["申请kg"]):
            req["状态"] = REQ_RESERVED
            req["预留kg"] = float(req["申请kg"])
            req["待核验原因"] = ""
            req["需谁核验"] = ""
            req["入库回执号"] = receipt["回执编号"]
        else:
            req["状态"] = REQ_REAPPLY
            req["预留kg"] = 0.0
            req["待核验原因"] = (
                f"批次可领 {available:g}kg 不足申请 {float(req['申请kg']):g}kg，"
                "原请求需回到经办重新领料")
            req["需谁核验"] = "领料员重新办理领料"

    def _reevaluate_waiting(self, batch_no: str) -> list[dict[str, Any]]:
        """报告补传或新批次入库后，按请求先后（FIFO）重排待核验请求。

        已「已预留」的重量受到保护，后来的合法请求不能消耗它。
        """
        decided = []
        reqs = store.rows("feed_requisition")
        waiting = sorted(
            (r for r in reqs
             if r["采购批次号"] == batch_no and r["状态"] == REQ_WAITING),
            key=lambda r: int(r["id"]),
        )
        for req in waiting:
            self._evaluate(req)
            decided.append({
                "领料单号": req["领料单号"], "请求令牌": req["请求令牌"],
                "状态": req["状态"], "预留kg": req["预留kg"],
                "待核验原因": req["待核验原因"],
            })
        return decided

    @staticmethod
    def _decision(req: dict[str, Any]) -> str:
        status = req["状态"]
        if status == REQ_RESERVED:
            return f"库存已预留 {req['预留kg']:g}kg，可由领料员办理实际发料"
        if status == REQ_ISSUED:
            return f"已实际发料并扣减 {req['实发kg']:g}kg"
        if status == REQ_WAITING:
            return f"暂不能领料：{req['待核验原因']}，等待{req['需谁核验']}"
        if status == REQ_REAPPLY:
            return f"需重新领料：{req['待核验原因']}"
        return f"请求已{status}"


feed_warehouse_service = FeedWarehouseService()
