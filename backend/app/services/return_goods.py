"""回单退回领域服务：收货人退回货物登记，处理退货后标记原运单异常。

如果登记时提供了「签收导入凭证」，则必须通过凭证校验：只允许该凭证中已交给
退货经办并确认接收的拒收件，退货原因须与拒收原因对应，数量须与件号数一致。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.receipt_import import ReceiptImportError, ReceiptImportService
from app.store import store


class ReturnGoodsService(BaseModuleService):
    MODULE = "return_goods"
    ENTITY = "退货记录"
    OPERATION_TERM = "处理退货"
    ACTION_HOLD = None
    LIST_FIELDS = ["原运单号", "退货原因", "退货数量", "处理意见", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原运单号", "退货原因", "退货数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"处理退货": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    RETURN_REASONS = {"质量问题", "数量不符", "规格错误", "运输损坏", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        reason = str(values.get("退货原因", "")).strip()
        if reason and reason not in self.RETURN_REASONS:
            valid_str = "、".join(sorted(self.RETURN_REASONS))
            return f"退货原因必须为{valid_str}之一"
        try:
            qty = int(values.get("退货数量", 0))
            if qty <= 0:
                return "退货数量必须大于0"
        except (ValueError, TypeError):
            return "退货数量必须为有效整数"
        voucher = str(values.get("签收导入凭证", "") or "").strip()
        if voucher:
            try:
                ReceiptImportService().validate_return(
                    voucher=voucher,
                    waybill_no=str(values.get("原运单号", "")),
                    reason=reason,
                    quantity=values.get("退货数量"),
                    pieces=values.get("退配件号", []) or [],
                    operator=values.get("经办人"),
                )
            except ReceiptImportError as error:
                return error.message
        return None

    def _create_entry(self, values):
        entry, missing = super()._create_entry(values)
        if entry is None:
            return entry, missing
        for field in ("签收导入凭证", "退配件号", "经办人"):
            if values.get(field):
                entry[field] = values[field]
        return entry, missing

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        """处理退货后标记原运单异常，并回写签收导入凭证的已办退配件号。

        撤回退货时同步回滚凭证上的已办标记。
        """
        if action == "处理退货" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("原运单号", ""))
            with store.edit("waybill"):
                waybill_rows = store.rows("waybill")
                for wb in waybill_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["abnormal"] = True
                        break
        voucher = str(entry.get("签收导入凭证", "") or "")
        if not voucher:
            return
        pieces = entry.get("退配件号", []) or []
        if action == "处理退货" and entry.get("status") == "已确认":
            ReceiptImportService().mark_returned(voucher, pieces)
        elif action == "撤回记录" and entry.get("status") == "已撤回":
            ReceiptImportService().mark_returned(voucher, pieces, returned=False)