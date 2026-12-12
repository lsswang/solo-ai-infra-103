"""方案 A 第二程：标准树形文档解析器整单建树核账。

Framer 框定的完整切片在这里才被解析；批号先全部落在该单专属的隔离暂存
作用域里，尾部批次数与规范化摘要双双吻合后才整体返回，由上层原子提交。
任何异常都向上抛出，暂存随栈帧销毁——天然零早泄。
"""

from __future__ import annotations

from typing import Any, Dict

import xml.etree.ElementTree as ET

from .markup import canonical_digest


class AuditError(ValueError):
    """核账失败（结构非法 / 计数不符 / 摘要不符）。"""


def audit_frame(frame: bytes) -> Dict[str, Any]:
    """解析并核账一张完整运单切片，返回可提交的不可变记录。"""
    try:
        root = ET.fromstring(frame)
    except ET.ParseError as exc:
        raise AuditError(f"malformed waybill: {exc}") from exc
    if root.tag != "waybill":
        raise AuditError("root element is not <waybill>")

    header = root.attrib
    for key in ("id", "shipment", "tempLimit", "maxTemp"):
        if key not in header:
            raise AuditError(f"waybill missing {key}")
    try:
        temp_limit = float(header["tempLimit"])
        max_temp = float(header["maxTemp"])
    except ValueError as exc:
        raise AuditError("bad header numeric") from exc

    staged = []           # 隔离暂存作用域（list[dict]，供 canonical_digest）
    batch_tuples = []     # 提交形态（lot, temp, drug）
    audit_el = None
    audit_position = -1
    n_children = 0
    for n_children, child in enumerate(root, start=1):
        tag = child.tag
        if tag == "batch":
            if audit_el is not None:  # audit 必须在全部批号之后、且为末位
                raise AuditError("batch node appears after <audit>")
            attrs = child.attrib
            drug_el = child.find("drug")
            if "lot" not in attrs or "maxTemp" not in attrs or drug_el is None:
                raise AuditError("batch missing lot/maxTemp/drug")
            drug = drug_el.text
            if drug is None:
                raise AuditError("batch missing drug text")
            try:
                batch_temp = float(attrs["maxTemp"])
            except ValueError as exc:
                raise AuditError("bad batch maxTemp") from exc
            lot = attrs["lot"]
            staged.append({"lot": lot, "temp": batch_temp, "drug": drug})
            batch_tuples.append((lot, batch_temp, drug))
        elif tag == "audit":
            if audit_el is not None:
                raise AuditError("duplicate <audit>")
            audit_el = child
            audit_position = n_children
        else:
            raise AuditError(f"unexpected element <{tag}>")

    if audit_el is None:
        raise AuditError("missing <audit> tail tag")
    if audit_position != n_children:
        raise AuditError("audit tag is not the tail element")
    audit_attrs = audit_el.attrib
    if "count" not in audit_attrs or "digest" not in audit_attrs:
        raise AuditError("audit missing count/digest")
    try:
        claimed_count = int(audit_attrs["count"])
    except ValueError as exc:
        raise AuditError("bad audit count") from exc

    # 第一道核账：批次数
    actual_count = len(staged)
    if claimed_count != actual_count:
        raise AuditError(
            f"count mismatch: tail={claimed_count} actual={actual_count}"
        )
    # 第二道核账：规范化摘要（实体已由标准解析器还原）
    actual_digest = canonical_digest(staged)
    if actual_digest != audit_attrs["digest"].strip().lower():
        raise AuditError("digest mismatch: tail audit digest is forged or stale")

    return {
        "waybill_id": header["id"],
        "shipment_id": header["shipment"],
        "temp_limit": temp_limit,
        "max_temp": max_temp,
        "batches": tuple(batch_tuples),
        "digest": actual_digest,
    }
