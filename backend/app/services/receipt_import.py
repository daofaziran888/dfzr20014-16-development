"""仓库签收文件回单导入领域服务。

仓库批量交货后，收货员上传本仓、本票货的签收文件。服务逐行按原运单关联，
把每一货件归入「有效签收 / 待核 / 拒收」三者之一并生成签收导入凭证；被现场
更正为拒收的货件，须经收货员完成签收、交给退货经办、退货经办确认接收后，才
能凭该凭证办理退货登记。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

SIGNED = "有效签收"
PENDING = "待核"
REJECTED = "拒收"

OPEN = "导入核对"
COMPLETED = "签收完成"
HANDOFF = "已交退货待接收"
ACCEPTED = "退货已接收"
RETURNED = "已办退货"
CLOSED_BATCH_STATUSES = {COMPLETED, HANDOFF, ACCEPTED, RETURNED}

REJECT_REASONS = {"错货拒收", "货损拒收", "规格不符", "数量不符", "其他"}
RETURN_REASON_BY_REJECT = {
    "错货拒收": "规格错误",
    "货损拒收": "运输损坏",
    "规格不符": "规格错误",
    "数量不符": "数量不符",
    "其他": "其他",
}

RESULT_ALIASES = {
    "签收": SIGNED,
    "已签收": SIGNED,
    "有效签收": SIGNED,
    "正常签收": SIGNED,
    "交付": SIGNED,
    "已交付": SIGNED,
    "待核": PENDING,
    "待核实": PENDING,
    "待核查": PENDING,
    "拒收": REJECTED,
    "已拒收": REJECTED,
}

UNDELIVERED_RESULTS = {"未交货", "未交付", "未送达", "未签收"}

FIELD_ALIASES: dict[str, set[str]] = {
    "行号": {"行号", "序号", "行", "line", "line_no", "lineno", "row"},
    "运单号": {"运单号", "原运单号", "运单", "waybill", "waybill_no", "waybillno"},
    "件号": {"件号", "货件号", "货件编号", "件编号", "piece", "piece_no", "pieceno"},
    "货名": {"货名", "货物品名", "品名", "货物", "name", "cargo", "goods"},
    "件数": {"件数", "数量", "qty", "quantity", "count"},
    "仓库": {"仓库", "交货仓", "收货仓", "仓", "warehouse"},
    "结果": {"结果", "签收结果", "分类", "状态", "result", "status"},
    "原因": {"原因", "拒收原因", "备注", "异常原因", "reason", "remark"},
}


class ReceiptImportError(Exception):
    """带 HTTP 语义的导入业务错误。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _cell(row: dict[str, Any], field: str) -> str:
    for key, value in row.items():
        normalized = str(key).strip().casefold()
        if normalized in {alias.casefold() for alias in FIELD_ALIASES[field]}:
            if value is None:
                return ""
            return str(value).strip()
    return ""


def _fingerprint(warehouse: str, waybill: str, piece: str, result: str, reason: str) -> str:
    payload = json.dumps(
        [warehouse, waybill, piece, result, reason], ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _piece_key(warehouse: str, waybill: str, piece: str) -> tuple[str, str, str]:
    return (warehouse, waybill, piece)


def _join(rows: list[dict[str, Any]], field: str = "件号") -> str:
    return "、".join(str(r.get(field, "")) for r in rows if r.get(field))


def _pieces(value: Any) -> list[str]:
    """把件号列表或逗号/顿号分隔的字符串统一成去重列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.replace("，", ",").replace("、", ",").split(",")
    else:
        raw = [str(part) for part in value]
    result: list[str] = []
    for part in raw:
        part = part.strip()
        if part and part not in result:
            result.append(part)
    return result


class ReceiptImportService(BaseModuleService):
    MODULE = "receipt_import"
    ENTITY = "签收导入凭证"
    LIST_FIELDS = [
        "仓库", "收货员", "原运单号", "文件名称", "文件件数",
        "有效签收件数", "待核件数", "拒收件数", "未关联行数",
        "签收回执编号", "登记编号", "备注说明",
    ]
    REQUIRED_FIELDS = ["仓库", "收货员", "原运单号", "文件件数"]
    STATUS_ORDER = [OPEN, COMPLETED, HANDOFF, ACCEPTED, RETURNED]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    def create_entry(self, values):
        """拒绝通过通用登记入口手工造凭证，凭证只能由签收文件导入生成。"""
        return None, ["签收导入凭证须通过签收文件导入生成，请使用 POST /api/receipt-import/vouchers"]

    # ── 导入 ────────────────────────────────────────────────────────────
    def import_file(
        self,
        *,
        warehouse: str,
        receiver: str,
        waybill_no: str,
        rows: list[dict[str, Any]] | None = None,
        csv_text: str | None = None,
        filename: str = "",
        operator: str | None = None,
    ) -> dict[str, Any]:
        warehouse = str(warehouse or "").strip()
        receiver = str(receiver or "").strip()
        waybill_no = str(waybill_no or "").strip()
        operator = str(operator or receiver).strip()
        if not warehouse or not receiver or not waybill_no:
            raise ReceiptImportError("仓库、收货员和原运单号均不能为空", 422)
        if operator != receiver:
            raise ReceiptImportError(
                f"只有本仓本票货的收货员「{receiver}」可以办理拒收导入", 403
            )
        waybill = next(
            (w for w in store.rows("waybill") if str(w.get("id")) == waybill_no), None
        )
        if waybill is None:
            raise ReceiptImportError(f"原运单号「{waybill_no}」不存在，无法建立签收导入凭证", 422)

        if csv_text:
            rows = self._parse_csv(csv_text)
        rows = rows or []
        if not rows:
            raise ReceiptImportError("签收文件没有任何数据行", 422)

        with store.edit(self.MODULE):
            existing = store.rows(self.MODULE)
            open_batch = next(
                (
                    b for b in existing
                    if b.get("status") == OPEN
                    and b.get("仓库") == warehouse
                    and str(b.get("原运单号")) == waybill_no
                ),
                None,
            )
            if open_batch is not None:
                raise ReceiptImportError(
                    f"「{warehouse}」运单{waybill_no}已有导入核对中的凭证"
                    f"{open_batch.get('登记编号')}，请先完成签收再导入新文件", 409
                )
            closed_fingerprints: dict[str, dict[str, Any]] = {}
            closed_pieces: dict[tuple[str, str, str], dict[str, Any]] = {}
            for batch in existing:
                if batch.get("status") not in CLOSED_BATCH_STATUSES:
                    continue
                for row in batch.get("rows", []):
                    if row.get("归类"):
                        fp = row.get("指纹") or _fingerprint(
                            row.get("仓库", ""), row.get("运单号", ""),
                            row.get("件号", ""), row.get("归类", ""), row.get("拒收原因", ""),
                        )
                        closed_fingerprints[fp] = batch
                        closed_pieces[
                            _piece_key(row.get("仓库", ""), row.get("运单号", ""), row.get("件号", ""))
                        ] = batch

            batch_rows: list[dict[str, Any]] = []
            unlinked: list[dict[str, Any]] = []
            replayed: list[dict[str, Any]] = []
            seen_pieces: dict[tuple[str, str, str], int] = {}
            next_id = max((int(r.get("id", 0)) for r in existing), default=0) + 1
            waybill_ids = {str(w.get("id")) for w in store.rows("waybill")}

            for index, raw in enumerate(rows, start=1):
                line_no = _cell(raw, "行号") or str(index)
                row_waybill = _cell(raw, "运单号")
                piece = _cell(raw, "件号")
                cargo = _cell(raw, "货名")
                row_warehouse = _cell(raw, "仓库") or warehouse
                raw_result = _cell(raw, "结果")
                reason = _cell(raw, "原因")

                base = {
                    "行号": line_no,
                    "运单号": row_waybill,
                    "件号": piece,
                    "货名": cargo,
                    "仓库": row_warehouse,
                    "原始结果": raw_result,
                    "拒收原因": reason,
                }

                def keep(problem: str) -> None:
                    unlinked.append({**base, "业务原因": problem})

                if not row_waybill:
                    keep("本行未填写运单号，无法关联原运单")
                    continue
                if row_waybill not in waybill_ids:
                    keep(f"运单号「{row_waybill}」不存在，无法关联原运单")
                    continue
                if row_warehouse != warehouse:
                    keep(f"非本仓货物：文件标记仓库「{row_warehouse}」，本凭证仅限「{warehouse}」")
                    continue
                if row_waybill != waybill_no:
                    keep(f"非本票货：运单「{row_waybill}」不属于本票原运单「{waybill_no}」")
                    continue
                if not piece:
                    keep("本行件号为空，无法确定货件")
                    continue
                if raw_result in UNDELIVERED_RESULTS:
                    keep(f"本行记为「{raw_result}」，同次交接每件只能归入有效签收、待核或拒收，不能签收后再按未交货登记")
                    continue

                result = RESULT_ALIASES.get(raw_result)
                if result is None:
                    keep(f"签收结果「{raw_result or '空'}」无法识别，应为有效签收、待核或拒收")
                    continue

                fp = _fingerprint(row_warehouse, row_waybill, piece, result, reason)
                if fp in closed_fingerprints:
                    old = closed_fingerprints[fp]
                    replayed.append(
                        {
                            "行号": line_no, "件号": piece, "原运单号": row_waybill,
                            "已结案凭证": old.get("登记编号", ""),
                            "说明": "该行已在结案凭证中确认，重传不会重新确认",
                        }
                    )
                    continue

                key = _piece_key(row_warehouse, row_waybill, piece)
                if key in closed_pieces:
                    old = closed_pieces[key]
                    keep(
                        f"货件「{piece}」已在凭证「{old.get('登记编号', '')}」归为"
                        f"「{self._piece_state(old, piece)}」，同一货件不能再次归类"
                    )
                    continue

                if key in seen_pieces:
                    keep(f"件号「{piece}」已在本文件第{seen_pieces[key]}行归类，同一货件同次交接只能归入一项")
                    continue

                seen_pieces[key] = line_no
                batch_rows.append(
                    {
                        **base,
                        "归类": result,
                        "指纹": fp,
                        "已交退货": False,
                        "已办退货": False,
                    }
                )

            batch = {
                "id": next_id,
                "仓库": warehouse,
                "收货员": receiver,
                "原运单号": waybill_no,
                "文件名称": filename or f"{warehouse}-{waybill_no}-签收文件",
                "文件件数": len(rows),
                "有效签收件数": 0,
                "待核件数": 0,
                "拒收件数": 0,
                "未关联行数": len(unlinked),
                "有效签收件号": "",
                "待核件号": "",
                "拒收件号": "",
                "已交退配件号": "",
                "已办退配件号": "",
                "已结案重传": replayed,
                "未关联行": unlinked,
                "现场更正": [],
                "交接": {},
                "rows": batch_rows,
                "签收回执编号": "",
                "登记编号": f"RIMP-{next_id:04d}",
                "负责人": receiver,
                "生效版本": "v1",
                "备注说明": f"{warehouse}批量交货签收导入，文件「{filename or '未命名'}」",
                "status": OPEN,
                "pending": True,
                "abnormal": False,
            }
            self._refresh(batch)
            existing.append(batch)
            return batch

    def _parse_csv(self, text: str) -> list[dict[str, Any]]:
        stream = io.StringIO(text.lstrip("﻿"))
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            raise ReceiptImportError("签收文件缺少表头，无法识别字段", 422)
        return [dict(row) for row in reader]

    @staticmethod
    def _piece_state(batch: dict[str, Any], piece: str) -> str:
        row = next((r for r in batch.get("rows", []) if r.get("件号") == piece), None)
        return row.get("归类", "未知") if row else "未知"

    # ── 查询 ────────────────────────────────────────────────────────────
    def get_batch(self, batch_id: int) -> dict[str, Any]:
        batch = store.find(self.MODULE, batch_id)
        if batch is None:
            raise ReceiptImportError(f"签收导入凭证 {batch_id} 不存在或已归档", 404)
        return batch

    def find_voucher(self, voucher: str) -> dict[str, Any] | None:
        voucher = str(voucher or "").strip()
        if not voucher:
            return None
        return next(
            (
                b for b in store.rows(self.MODULE)
                if voucher in {str(b.get("登记编号")), str(b.get("id")), str(b.get("签收回执编号"))}
            ),
            None,
        )

    # ── 现场更正 ────────────────────────────────────────────────────────
    def correct_rejections(
        self, batch_id: int, pieces: list[str], reason: str, operator: str
    ) -> dict[str, Any]:
        reason = str(reason or "").strip()
        if reason not in REJECT_REASONS:
            raise ReceiptImportError(
                f"拒收原因必须为{'、'.join(sorted(REJECT_REASONS))}之一", 422
            )
        pieces = _pieces(pieces)
        if not pieces:
            raise ReceiptImportError("请指定需要现场更正为拒收的件号", 422)
        with store.edit(self.MODULE):
            batch = store.find(self.MODULE, batch_id)
            if batch is None:
                raise ReceiptImportError(f"签收导入凭证 {batch_id} 不存在或已归档", 404)
            self._require_operator(batch, operator, "现场更正拒收")
            if batch.get("status") != OPEN:
                raise ReceiptImportError(
                    f"凭证已处于「{batch.get('status')}」，只能在导入核对期间现场更正拒收", 409
                )
            for piece in pieces:
                row = next((r for r in batch["rows"] if r.get("件号") == piece), None)
                if row is None:
                    raise ReceiptImportError(
                        f"件号「{piece}」不在本凭证的有效归类行中，不能更正为拒收", 422
                    )
                if row.get("归类") == REJECTED:
                    if row.get("拒收原因") == reason:
                        continue
                    raise ReceiptImportError(
                        f"件号「{piece}」已是拒收（{row.get('拒收原因')}），不能改判为「{reason}」", 409
                    )
                previous = row.get("归类")
                row["归类"] = REJECTED
                row["拒收原因"] = reason
                row["已交退货"] = False
                row["已办退货"] = False
                row["指纹"] = _fingerprint(
                    row.get("仓库", ""), row.get("运单号", ""),
                    row.get("件号", ""), REJECTED, reason,
                )
                batch.setdefault("现场更正", []).append(
                    {
                        "件号": piece, "原归类": previous, "拒收原因": reason,
                        "更正人": batch["收货员"], "更正时间": _now(),
                    }
                )
            self._refresh(batch)
            return batch

    # ── 签收完成 ────────────────────────────────────────────────────────    # ── 签收完成 ────────────────────────────────────────────────────────
    def complete(self, batch_id: int, operator: str) -> dict[str, Any]:
        with store.edit(self.MODULE):
            batch = store.find(self.MODULE, batch_id)
            if batch is None:
                raise ReceiptImportError(f"签收导入凭证 {batch_id} 不存在或已归档", 404)
            self._require_operator(batch, operator, "完成签收")
            if batch.get("status") != OPEN:
                raise ReceiptImportError(
                    f"凭证已处于「{batch.get('status')}」，不能重复完成签收", 409
                )
            pending = [r for r in batch["rows"] if r.get("归类") == PENDING]
            if pending:
                raise ReceiptImportError(
                    f"还有{len(pending)}件待核（{'、'.join(r['件号'] for r in pending)}），核实后才能完成签收",
                    409,
                )
            batch["status"] = COMPLETED
            self._refresh(batch)
            receipt = self._sync_receipt(batch)
            batch["签收回执编号"] = receipt["登记编号"]
            return batch

    # ── 交给退货经办 / 接收确认 ────────────────────────────────
    def handoff(
        self,
        batch_id: int,
        operator: str,
        receiver: str,
        pieces: list[str] | None = None,
    ) -> dict[str, Any]:
        receiver = str(receiver or "").strip()
        if not receiver:
            raise ReceiptImportError("请指定接收拒收件的退货经办", 422)
        with store.edit(self.MODULE):
            batch = store.find(self.MODULE, batch_id)
            if batch is None:
                raise ReceiptImportError(f"签收导入凭证 {batch_id} 不存在或已归档", 404)
            self._require_operator(batch, operator, "交出拒收件")
            if batch.get("status") != COMPLETED:
                raise ReceiptImportError(
                    f"凭证当前为「{batch.get('status')}」，须先完成签收再交给退货经办", 409
                )
            rejected = [r for r in batch["rows"] if r.get("归类") == REJECTED]
            if not rejected:
                raise ReceiptImportError("本凭证没有拒收件，无需交给退货经办", 409)
            wanted = set(_pieces(pieces))
            if not wanted:
                wanted = {r["件号"] for r in rejected if not r.get("已交退货")}
            if not wanted:
                raise ReceiptImportError("本凭证的拒收件已全部交出，不能重复交接", 409)
            for piece in sorted(wanted):
                row = next((r for r in rejected if r["件号"] == piece), None)
                if row is None:
                    raise ReceiptImportError(
                        f"件号「{piece}」不是本凭证的拒收件，不能交给退货经办", 422
                    )
                if row.get("已办退货"):
                    raise ReceiptImportError(f"件号「{piece}」已办理退货，不能重复交接", 409)
            for piece in sorted(wanted):
                row = next(r for r in rejected if r["件号"] == piece)
                row["已交退货"] = True
            batch["交接"] = {
                "交出人": batch["收货员"],
                "交出时间": _now(),
                "接收人": receiver,
                "接收时间": "",
            }
            batch["status"] = HANDOFF
            self._refresh(batch)
            self._sync_receipt(batch)
            return batch

    def accept(self, batch_id: int, operator: str) -> dict[str, Any]:
        with store.edit(self.MODULE):
            batch = store.find(self.MODULE, batch_id)
            if batch is None:
                raise ReceiptImportError(f"签收导入凭证 {batch_id} 不存在或已归档", 404)
            if batch.get("status") != HANDOFF:
                raise ReceiptImportError(
                    f"凭证当前为「{batch.get('status')}」，没有待接收的拒收件交接", 409
                )
            receiver = str(batch.get("交接", {}).get("接收人", ""))
            if str(operator or "").strip() != receiver:
                raise ReceiptImportError(
                    f"只有被指定的退货经办「{receiver}」可以确认接收", 403
                )
            batch["交接"]["接收时间"] = _now()
            batch["status"] = ACCEPTED
            self._refresh(batch)
            self._sync_receipt(batch)
            return batch

    # ── 可退件与办理时点 ────────────────────────────────────────────
    def eligibility(self, batch_id: int) -> dict[str, Any]:
        batch = self.get_batch(batch_id)
        rejected = [r for r in batch["rows"] if r.get("归类") == REJECTED]
        state = batch.get("status")
        receiver = str(batch.get("交接", {}).get("接收人", ""))
        items = []
        for row in rejected:
            if row.get("已办退货"):
                piece_state, can_return, confirmer = RETURNED, False, None
            elif state in (ACCEPTED, RETURNED):
                piece_state, can_return, confirmer = "可办理退货", True, None
            elif state == HANDOFF:
                piece_state, can_return, confirmer = "已交退货待接收", False, receiver
            elif state == COMPLETED:
                piece_state, can_return, confirmer = "待交出退货经办", False, batch["收货员"]
            else:
                piece_state, can_return, confirmer = "待完成签收", False, batch["收货员"]
            items.append(
                {
                    "件号": row["件号"],
                    "状态": piece_state,
                    "拒收原因": row.get("拒收原因", ""),
                    "可退原因": RETURN_REASON_BY_REJECT.get(row.get("拒收原因", ""), "其他"),
                    "已交退货": bool(row.get("已交退货")),
                    "现在可办理退货": can_return,
                    "待确认人": confirmer,
                }
            )

        pending_items = [i for i in items if not i["现在可办理退货"] and i["状态"] != RETURNED]
        if not items:
            timing, confirmer = "本凭证没有拒收件，无需办理退货", None
        elif not pending_items:
            timing, confirmer = "拒收件已由退货经办确认接收，可立即凭本凭证登记退货", None
        elif state == HANDOFF:
            timing = "已交给退货经办，待其确认接收后即可办理退货"
            confirmer = receiver
        elif state == COMPLETED:
            timing = "完成签收后由收货员交给退货经办，退货经办确认接收后即可办理"
            confirmer = batch["收货员"]
        elif state == OPEN:
            timing = "需收货员完成签收并交给退货经办，退货经办确认接收后即可办理"
            confirmer = batch["收货员"]
        else:
            timing, confirmer = "等待处理", receiver
        return {
            "凭证": batch.get("登记编号"),
            "运单号": batch.get("原运单号"),
            "凭证状态": state,
            "件数": len(items),
            "件号": [i["件号"] for i in items],
            "办理时点": timing,
            "待确认人": confirmer,
            "件": items,
        }

    # ── 供退货登记校验 ────────────────────────────────────────────
    def validate_return(
        self,
        *,
        voucher: str,
        waybill_no: str,
        reason: str,
        quantity: Any,
        pieces: list[str] | None,
        operator: str | None,
    ) -> dict[str, Any]:
        batch = self.find_voucher(voucher)
        if batch is None:
            raise ReceiptImportError(f"签收导入凭证「{voucher}」不存在", 422)
        if str(waybill_no or "").strip() != str(batch.get("原运单号", "")):
            raise ReceiptImportError(
                f"签收导入凭证「{voucher}」属于运单{batch.get('原运单号')}，与退货原运单号不符", 422
            )
        receiver = str(batch.get("交接", {}).get("接收人", ""))
        if not receiver:
            raise ReceiptImportError(
                "该凭证的拒收件尚未交给退货经办；请先完成签收并由收货员交出，退货经办确认接收后再登记退货", 409
            )
        if str(operator or "").strip() != receiver:
            raise ReceiptImportError(
                f"退货办理人必须是已确认接收该批拒收件的退货经办「{receiver}」", 403
            )
        if batch.get("status") == HANDOFF:
            raise ReceiptImportError(
                f"拒收件已交给退货经办「{receiver}」，但尚未确认接收，暂不能办理退货", 409
            )
        if batch.get("status") not in (ACCEPTED, RETURNED):
            raise ReceiptImportError(
                f"凭证当前为「{batch.get('status')}」，拒收件尚未完成交接接收，暂不能办理退货", 409
            )

        pieces = _pieces(pieces)
        if not pieces:
            raise ReceiptImportError(
                "使用签收导入凭证登记退货时必须列明退配件号", 422
            )
        rejected = {r["件号"]: r for r in batch["rows"] if r.get("归类") == REJECTED}
        valid_pieces = []
        for piece in pieces:
            row = rejected.get(piece)
            if row is None:
                signed = next(
                    (r for r in batch["rows"] if r.get("件号") == piece and r.get("归类") == SIGNED),
                    None,
                )
                if signed is not None:
                    raise ReceiptImportError(
                        f"件号「{piece}」在凭证中是有效签收，不能作为退配件", 422
                    )
                raise ReceiptImportError(f"件号「{piece}」不是本凭证的拒收件，不能退货", 422)
            if not row.get("已交退货"):
                raise ReceiptImportError(f"件号「{piece}」尚未交给退货经办，不能退货", 409)
            if row.get("已办退货"):
                raise ReceiptImportError(f"件号「{piece}」已办理退货，不能重复登记", 409)
            valid_pieces.append(row)
        try:
            qty = int(quantity)
        except (ValueError, TypeError):
            raise ReceiptImportError("退货数量必须为有效整数", 422)
        if qty != len(valid_pieces):
            raise ReceiptImportError(
                f"退货数量{qty}与退配件号{len(valid_pieces)}件不一致", 422
            )
        allowed_reasons = {RETURN_REASON_BY_REJECT.get(r.get("拒收原因", ""), "其他") for r in valid_pieces}
        if reason not in allowed_reasons:
            raise ReceiptImportError(
                f"退货原因「{reason}」与拒收原因不符，本批拒收件可退原因为"
                f"{'、'.join(sorted(allowed_reasons))}", 422
            )
        return {"batch": batch, "pieces": valid_pieces}

    def mark_returned(self, voucher: str, pieces: list[str], returned: bool = True) -> None:
        batch = self.find_voucher(voucher)
        if batch is None:
            return
        with store.edit(self.MODULE):
            batch = self.find_voucher(voucher)
            if batch is None:
                return
            for row in batch["rows"]:
                if row.get("件号") in pieces and row.get("归类") == REJECTED:
                    row["已办退货"] = returned
            remaining = [
                r for r in batch["rows"]
                if r.get("归类") == REJECTED and not r.get("已办退货")
            ]
            if remaining:
                if batch.get("status") == RETURNED:
                    batch["status"] = ACCEPTED
            else:
                batch["status"] = RETURNED
            for row in batch["rows"]:
                if row.get("归类") == REJECTED and row["已办退货"]:
                    row["已交退货"] = True
            self._refresh(batch)
            self._sync_receipt(batch)

    # ── 内部 ────────────────────────────────────────────────────────────
    def _require_operator(self, batch: dict[str, Any], operator: str | None, term: str) -> None:
        receiver = str(batch.get("收货员", ""))
        if str(operator or "").strip() != receiver:
            raise ReceiptImportError(
                f"只有本仓本票货的收货员「{receiver}」可以{term}", 403
            )

    def _refresh(self, batch: dict[str, Any]) -> None:
        rows = batch.get("rows", [])
        signed = [r for r in rows if r.get("归类") == SIGNED]
        pending = [r for r in rows if r.get("归类") == PENDING]
        rejected = [r for r in rows if r.get("归类") == REJECTED]
        rejected_open = [r for r in rejected if not r.get("已办退货")]
        batch["有效签收件数"] = len(signed)
        batch["待核件数"] = len(pending)
        batch["拒收件数"] = len(rejected)
        batch["有效签收件号"] = _join(signed)
        batch["待核件号"] = _join(pending)
        batch["拒收件号"] = _join(rejected)
        batch["已交退配件号"] = _join([r for r in rejected if r.get("已交退货")])
        batch["已办退配件号"] = _join([r for r in rejected if r.get("已办退货")])
        batch["未关联行数"] = len(batch.get("未关联行", []))
        batch["abnormal"] = bool(rejected)
        batch["pending"] = batch.get("status") == OPEN or bool(rejected_open)

    def _sync_receipt(self, batch: dict[str, Any]) -> dict[str, Any]:
        """在签收回执中写明有效签收件、已交退货和已办退货的拒收件。"""
        receipts = store.rows("receipt")
        existing = next(
            (r for r in receipts if r.get("登记编号") == batch.get("签收回执编号")), None
        )
        if existing is None:
            receipt_id = max((int(r.get("id", 0)) for r in receipts), default=0) + 1
            status = "已确认"
            receipt = {
                "id": receipt_id,
                "运单号": batch.get("原运单号"),
                "收货人": batch.get("收货员"),
                "签收时间": _now(),
                "异常备注": (
                    f"拒收{len([r for r in batch['rows'] if r.get('归类') == REJECTED])}件"
                    if batch.get("拒收件数") else ""
                ),
                "登记编号": f"RECE-{receipt_id:04d}",
                "负责人": batch.get("收货员"),
                "生效版本": "v1",
                "备注说明": (
                    f"签收导入凭证{batch.get('登记编号')}：有效签收{batch.get('有效签收件数')}件"
                    f"（{batch.get('有效签收件号') or '无'}）；拒收件{batch.get('拒收件号') or '无'}"
                ),
                "签收导入凭证": batch.get("登记编号"),
                "已交退配件号": batch.get("已交退配件号", ""),
                "已办退配件号": batch.get("已办退配件号", ""),
                "status": status,
                "pending": False,
                "abnormal": bool(batch.get("拒收件数")),
            }
            receipts.append(receipt)
        else:
            receipt = existing
            receipt["异常备注"] = (
                f"拒收{len([r for r in batch['rows'] if r.get('归类') == REJECTED])}件"
                if batch.get("拒收件数") else ""
            )
            receipt["备注说明"] = (
                f"签收导入凭证{batch.get('登记编号')}：有效签收{batch.get('有效签收件数')}件"
                f"（{batch.get('有效签收件号') or '无'}）；拒收件{batch.get('拒收件号') or '无'}"
            )
            receipt["已交退配件号"] = batch.get("已交退配件号", "")
            receipt["已办退配件号"] = batch.get("已办退配件号", "")
            receipt["abnormal"] = bool(batch.get("拒收件数"))
        return receipt
