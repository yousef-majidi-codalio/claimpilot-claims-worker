"""Deterministic parsing of a collision repair estimate.

The OCR text arrives on the job payload (one `text` field per document) and this
module turns it into line items, the VIN, the tax and the printed total, then
applies the same confidence and reconciliation rules the main application uses:

* a document with no parseable line items is `unreadable`;
* a composite confidence below 0.85 is `low_confidence`;
* a printed total that differs from the computed total by more than $1.00 is a
  mathematical mismatch (which also downgrades confidence);
* a VIN that is not the insured vehicle's VIN is `vin_mismatch`;
* a document flagged `is_phi` is quarantined and never yields line items.

No value is ever invented: a missing figure stays missing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

HEADER_LINE = re.compile(r"^\s*([A-Z][A-Z ]+):\s*(.*)$")
ITEM_LINE = re.compile(r"^\s*([a-z_]+)\s*\|", re.IGNORECASE)
VIN_PATTERN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
MONEY_PATTERN = re.compile(r"^-?\d+(\.\d+)?$")

CATEGORY_ALIASES = {
    "part": "parts",
    "parts": "parts",
    "labor": "labor",
    "labour": "labor",
    "paint": "paint_materials",
    "paint_materials": "paint_materials",
    "sublet": "sublet",
    "misc": "miscellaneous",
    "miscellaneous": "miscellaneous",
}
PART_TYPES = {"oem", "aftermarket", "reconditioned", "used", "not_applicable"}
PARSEABLE_DOCUMENTS = {"repair_estimate", "parts_invoice"}
QUARANTINED_DOCUMENTS = {"medical_bill"}
RECONCILIATION_TOLERANCE = 1.0


@dataclass
class ParsedItem:
    line_number: int
    category: str
    description: str
    part_type: str
    part_number: str | None = None
    part_cost: float = 0.0
    labor_hours: float = 0.0
    labor_rate: float = 0.0
    paint_materials_cost: float = 0.0

    @property
    def amount(self) -> float:
        return round(
            self.part_cost + (self.labor_hours * self.labor_rate) + self.paint_materials_cost, 2
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "line_number": self.line_number,
            "category": self.category,
            "description": self.description,
            "part_number": self.part_number,
            "part_type": self.part_type,
            "part_cost": round(self.part_cost, 2),
            "labor_hours": round(self.labor_hours, 2),
            "labor_rate": round(self.labor_rate, 2),
            "paint_materials_cost": round(self.paint_materials_cost, 2),
            "amount": self.amount,
        }


@dataclass
class ParsedEstimate:
    facility: str | None = None
    vin: str | None = None
    sales_tax: float | None = None
    declared_total: float | None = None
    items: list[ParsedItem] = field(default_factory=list)
    unreadable: bool = False


def money(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).replace("$", "").replace(",", "").strip()
    if not MONEY_PATTERN.match(text):
        return None
    return float(text)


def normalize_vin(value: Any) -> str | None:
    candidate = str(value or "").strip().upper()
    return candidate if VIN_PATTERN.match(candidate) else None


def _parse_item(line: str, line_number: int) -> ParsedItem | None:
    cells = [cell.strip() for cell in line.split("|")]
    if len(cells) < 8:
        return None
    category = CATEGORY_ALIASES.get(cells[0].lower())
    if category is None:
        return None
    part_type = cells[1].lower()
    return ParsedItem(
        line_number=line_number,
        category=category,
        description=cells[3] or category,
        part_type=part_type if part_type in PART_TYPES else "not_applicable",
        part_number=cells[2] or None,
        part_cost=money(cells[4]) or 0.0,
        labor_hours=money(cells[5]) or 0.0,
        labor_rate=money(cells[6]) or 0.0,
        paint_materials_cost=money(cells[7]) or 0.0,
    )


def parse_estimate(text: str | None) -> ParsedEstimate:
    raw = (text or "").strip()
    if not raw:
        return ParsedEstimate(unreadable=True)

    headers: dict[str, str] = {}
    items: list[ParsedItem] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        header = HEADER_LINE.match(stripped)
        if header:
            headers[header.group(1).strip().upper()] = header.group(2).strip()
            continue
        if ITEM_LINE.match(stripped):
            item = _parse_item(stripped, len(items) + 1)
            if item is not None:
                items.append(item)

    return ParsedEstimate(
        facility=headers.get("FACILITY") or headers.get("SHOP"),
        vin=normalize_vin(headers.get("VIN")),
        sales_tax=money(headers.get("SALES TAX") or headers.get("TAX")),
        declared_total=money(headers.get("TOTAL") or headers.get("GRAND TOTAL")),
        items=items,
        unreadable=not items,
    )


def vin_match_status(parsed_vin: str | None, policy_vin: str | None) -> str:
    if not parsed_vin:
        return "not_found"
    if not policy_vin:
        return "not_applicable"
    return "match" if parsed_vin == policy_vin.strip().upper() else "mismatch"


def totals(items: list[ParsedItem], sales_tax: float | None, declared_total: float | None) -> dict[str, Any]:
    parts_total = round(sum(item.part_cost for item in items), 2)
    labor_total = round(sum(item.labor_hours * item.labor_rate for item in items), 2)
    paint_total = round(sum(item.paint_materials_cost for item in items), 2)
    calculated = round(parts_total + labor_total + paint_total + (sales_tax or 0.0), 2)
    variance = None
    reconciled = False
    if declared_total is not None:
        variance = round(calculated - declared_total, 2)
        reconciled = abs(variance) <= RECONCILIATION_TOLERANCE
    return {
        "parts_total": parts_total,
        "labor_total": labor_total,
        "paint_materials_total": paint_total,
        "sales_tax": round(sales_tax or 0.0, 2),
        "calculated_total": calculated,
        "declared_total": declared_total,
        "reconciliation_variance": variance,
        "mathematically_reconciled": reconciled,
    }


def confidence_for(parsed: ParsedEstimate, vin_status: str, reconciled: bool) -> float:
    if parsed.unreadable:
        return 0.0
    score = 0.98
    if not parsed.vin:
        score -= 0.05
    if parsed.declared_total is None:
        score -= 0.10
    if parsed.sales_tax is None:
        score -= 0.05
    if parsed.declared_total is not None and not reconciled:
        score -= 0.20
    if vin_status == "mismatch":
        score -= 0.10
    return round(min(max(score, 0.0), 1.0), 2)


def status_for(parsed: ParsedEstimate, vin_status: str, confidence: float) -> str:
    if parsed.unreadable:
        return "unreadable"
    if vin_status == "mismatch":
        return "vin_mismatch"
    if confidence < 0.85:
        return "low_confidence"
    return "success"


def build_extraction(document: dict[str, Any], policy_vin: str | None) -> dict[str, Any]:
    """One document's extraction result, including its quarantine decision."""
    document_id = document.get("id")
    document_type = (document.get("document_type") or "unknown").lower()

    if document.get("is_phi") or document_type in QUARANTINED_DOCUMENTS:
        return {
            "document_id": document_id,
            "document_type": document_type,
            "classification": "medical_bill",
            "status": "phi_quarantined",
            "contains_phi": True,
            "line_items": [],
            "financials": {},
            "confidence": None,
            "extracted_vin": None,
            "vin_match_status": "not_applicable",
            "quarantine_reason": "is_phi document - content stays in the PHI vault",
        }

    if document_type not in PARSEABLE_DOCUMENTS:
        return {
            "document_id": document_id,
            "document_type": document_type,
            "classification": document_type or "unknown",
            "status": "not_parsed",
            "contains_phi": False,
            "line_items": [],
            "financials": {},
            "confidence": None,
            "extracted_vin": None,
            "vin_match_status": "not_applicable",
        }

    parsed = parse_estimate(document.get("text"))
    vin_status = vin_match_status(parsed.vin, policy_vin)
    financials = totals(parsed.items, parsed.sales_tax, parsed.declared_total)
    confidence = confidence_for(parsed, vin_status, financials["mathematically_reconciled"])
    status = status_for(parsed, vin_status, confidence)

    return {
        "document_id": document_id,
        "document_type": document_type,
        "classification": "repair_estimate",
        "facility": parsed.facility,
        "status": status,
        "contains_phi": False,
        "extracted_vin": parsed.vin,
        "vin_match_status": vin_status,
        "line_items": [item.as_dict() for item in parsed.items],
        "financials": financials,
        "confidence": confidence,
    }
