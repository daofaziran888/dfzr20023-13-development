"""饲料仓储接口：批量到货验收、批次入库回执、报告补传与领料请求。

固定路径全部注册在通用 /api/{module} 资源路由之前，避免被动态路径抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.feed_warehouse import feed_warehouse_service as svc

router = APIRouter(prefix="/api/feed-warehouse", tags=["饲料仓储"])


class ArrivalItem(BaseModel):
    batch_no: str
    feed_type: str
    qty: float
    report_no: str = ""
    report_confirmed: bool = True


class AcceptPayload(BaseModel):
    vehicle: str
    items: list[ArrivalItem]


class ReportPayload(BaseModel):
    batch_no: str
    report_no: str


class RequisitionPayload(BaseModel):
    token: str
    batch_no: str
    feed_type: str
    qty: float
    team: str = ""


class TokenPayload(BaseModel):
    token: str


def _pack(result: tuple[dict[str, Any] | None, str]) -> dict[str, Any]:
    data, message = result
    return {"ok": data is not None, "message": message, "data": data}


@router.post("/arrivals/accept")
def accept_arrivals(payload: AcceptPayload) -> dict[str, Any]:
    """仓管多选同车到货一次提交，逐条收到实际入库或待补报告结果。"""
    return _pack(svc.accept_arrivals(payload.model_dump()))


@router.get("/arrivals")
def list_arrivals() -> dict[str, Any]:
    return {"ok": True, "items": svc.list_arrivals()}


@router.get("/receipts")
def list_receipts() -> dict[str, Any]:
    """投喂端领料清单：分开可领（实际入库）与待补报告的货。"""
    return {"ok": True, **svc.list_receipts()}


@router.get("/receipts/{batch_no}")
def get_receipt(batch_no: str) -> dict[str, Any]:
    """按采购批次号取得原回执（首次响应丢失后重试仍拿到同一份）。"""
    receipt = svc.get_receipt(batch_no)
    if receipt is None:
        return {"ok": False, "message": f"采购批次 {batch_no} 暂无入库回执"}
    return {"ok": True, "receipt": receipt}


@router.post("/reports/confirm")
def confirm_report(payload: ReportPayload) -> dict[str, Any]:
    """库管点检质量凭据，确认补传的质检报告。"""
    return _pack(svc.confirm_report(payload.model_dump()))


@router.get("/stock")
def stock_ledger() -> dict[str, Any]:
    """按采购批次与报告号绑定的批次库存台账。"""
    return {"ok": True, "items": svc.stock_ledger()}


@router.post("/requisitions")
def submit_requisition(payload: RequisitionPayload) -> dict[str, Any]:
    """手持终端提交领料申请，按 token 幂等。"""
    return _pack(svc.submit_requisition(payload.model_dump()))


@router.get("/requisitions")
def list_requisitions(status: str | None = None) -> dict[str, Any]:
    """到货验收状态同步到投喂领料清单。"""
    return {"ok": True, "items": svc.list_requisitions(status)}


@router.get("/requisitions/{token}")
def query_requisition(token: str) -> dict[str, Any]:
    """查请求能否续办、需等谁核验及最终入扣数量。"""
    return svc.query_requisition(token)


@router.post("/requisitions/issue")
def issue_material(payload: TokenPayload) -> dict[str, Any]:
    """库管先点检凭据，再由领料员办理实际发料。"""
    return _pack(svc.issue_material(payload.model_dump()))


@router.post("/requisitions/reapply")
def reapply_requisition(payload: TokenPayload) -> dict[str, Any]:
    """库存不足退回后，回到经办重新领料。"""
    return _pack(svc.reapply_requisition(payload.model_dump()))


@router.post("/requisitions/cancel")
def cancel_requisition(payload: TokenPayload) -> dict[str, Any]:
    return _pack(svc.cancel_requisition(payload.token))
