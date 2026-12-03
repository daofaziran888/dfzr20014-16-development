"""回单导入专用接口：签收文件导入、现场更正、签收完成、拒收件交接与可退件查询。

通用资源路由在 /api/{module}，这里使用 /api/receipt-import，避免与本模块的
动态路径相冲突。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for
from app.services.receipt_import import ReceiptImportError, ReceiptImportService

router = APIRouter(prefix="/api/receipt-import", tags=["回单导入"])


class ImportRow(BaseModel):
    """签收文件中的一行；未给出的字段会按文件表头别名兼容。"""

    model_config = {"extra": "allow"}


class ImportPayload(BaseModel):
    """仓库签收文件导入请求。

    `行` 为结构化数据行；也可用 `文件内容` 直接传 CSV 文本（表头支持中英文别名）。
    """

    仓库: str = Field(min_length=1)
    收货员: str = Field(min_length=1)
    原运单号: str = Field(min_length=1)
    文件名称: str = ""
    文件内容: str | None = None
    行: list[dict[str, Any]] = Field(default_factory=list)
    经办人: str | None = None


class CorrectPayload(BaseModel):
    件号: list[str] = Field(min_length=1)
    拒收原因: str = Field(min_length=1)
    经办人: str = Field(min_length=1)


class OperatorPayload(BaseModel):
    经办人: str = Field(min_length=1)


class HandoffPayload(BaseModel):
    经办人: str = Field(min_length=1)
    接收人: str = Field(min_length=1)
    件号: list[str] = Field(default_factory=list)


def _service() -> ReceiptImportService:
    return service_for("receipt_import")  # type: ignore[return-value]


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ReceiptImportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error


@router.post("/vouchers", response_model=ActionResult, status_code=201)
def import_voucher(payload: ImportPayload) -> ActionResult:
    batch = _call(
        _service().import_file,
        warehouse=payload.仓库,
        receiver=payload.收货员,
        waybill_no=payload.原运单号,
        rows=payload.行,
        csv_text=payload.文件内容,
        filename=payload.文件名称,
        operator=payload.经办人 or payload.收货员,
    )
    return ActionResult(
        ok=True,
        message=(
            f"签收导入凭证已生成：有效签收{batch['有效签收件数']}件、"
            f"待核{batch['待核件数']}件、拒收{batch['拒收件数']}件、"
            f"未关联{batch['未关联行数']}行"
        ),
        entry=batch,
    )


@router.get("/vouchers/{batch_id}")
def get_voucher(batch_id: int) -> dict[str, Any]:
    return _call(_service().get_batch, batch_id)


@router.post("/vouchers/{batch_id}/correct-rejections", response_model=ActionResult)
def correct_rejections(batch_id: int, payload: CorrectPayload) -> ActionResult:
    batch = _call(
        _service().correct_rejections,
        batch_id,
        payload.件号,
        payload.拒收原因,
        payload.经办人,
    )
    return ActionResult(
        ok=True,
        message=f"已现场更正拒收：{batch['拒收件号']}",
        entry=batch,
    )


@router.post("/vouchers/{batch_id}/complete", response_model=ActionResult)
def complete(batch_id: int, payload: OperatorPayload) -> ActionResult:
    batch = _call(_service().complete, batch_id, payload.经办人)
    return ActionResult(
        ok=True,
        message=f"签收已完成，签收回执{batch['签收回执编号']}",
        entry=batch,
    )


@router.post("/vouchers/{batch_id}/handoff", response_model=ActionResult)
def handoff(batch_id: int, payload: HandoffPayload) -> ActionResult:
    batch = _call(
        _service().handoff,
        batch_id,
        payload.经办人,
        payload.接收人,
        payload.件号,
    )
    return ActionResult(
        ok=True,
        message=f"拒收件已交给退货经办「{payload.接收人}」，待其确认接收",
        entry=batch,
    )


@router.post("/vouchers/{batch_id}/accept", response_model=ActionResult)
def accept(batch_id: int, payload: OperatorPayload) -> ActionResult:
    batch = _call(_service().accept, batch_id, payload.经办人)
    return ActionResult(
        ok=True,
        message="退货经办已确认接收拒收件，可凭凭证登记退货",
        entry=batch,
    )


@router.get("/vouchers/{batch_id}/eligibility")
def eligibility(batch_id: int) -> dict[str, Any]:
    return _call(_service().eligibility, batch_id)


@router.get("/vouchers/{batch_id}/receipt")
def receipt(batch_id: int) -> dict[str, Any]:
    batch = _call(_service().get_batch, batch_id)
    return {
        "凭证": batch.get("登记编号"),
        "签收回执编号": batch.get("签收回执编号"),
        "有效签收件号": batch.get("有效签收件号"),
        "待核件号": batch.get("待核件号"),
        "拒收件号": batch.get("拒收件号"),
        "已交退配件号": batch.get("已交退配件号"),
        "已办退配件号": batch.get("已办退配件号"),
        "状态": batch.get("status"),
        "交接": batch.get("交接", {}),
    }
