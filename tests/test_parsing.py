"""Document parsing: line items, totals, confidence and PHI quarantine."""

from __future__ import annotations

from conftest import estimate_text

from claims_worker import parsing


def test_parses_headers_and_line_items():
    parsed = parsing.parse_estimate(estimate_text())

    assert parsed.facility == "Test Collision Center"
    assert parsed.vin == "1HGCR2F83HA120491"
    assert parsed.sales_tax == 78.40
    assert parsed.declared_total == 1281.40
    assert parsed.unreadable is False
    assert [item.category for item in parsed.items] == ["parts", "labor", "paint_materials"]
    assert parsed.items[0].part_type == "oem"
    assert parsed.items[1].labor_hours == 6.5
    assert parsed.items[1].amount == 403.0


def test_empty_text_is_unreadable():
    parsed = parsing.parse_estimate("")

    assert parsed.unreadable is True
    assert parsed.items == []


def test_text_without_line_items_is_unreadable():
    parsed = parsing.parse_estimate("FACILITY: Shop\nVIN: 1HGCR2F83HA120491\n")

    assert parsed.unreadable is True


def test_totals_reconcile_within_a_dollar():
    parsed = parsing.parse_estimate(estimate_text(total="1281.40"))
    financials = parsing.totals(parsed.items, parsed.sales_tax, parsed.declared_total)

    assert financials["parts_total"] == 620.0
    assert financials["labor_total"] == 403.0
    assert financials["paint_materials_total"] == 180.0
    assert financials["calculated_total"] == 1281.40
    assert financials["reconciliation_variance"] == 0.0
    assert financials["mathematically_reconciled"] is True


def test_a_printed_total_that_does_not_reconcile_is_flagged():
    parsed = parsing.parse_estimate(estimate_text(total="1500.00"))
    financials = parsing.totals(parsed.items, parsed.sales_tax, parsed.declared_total)

    assert financials["mathematically_reconciled"] is False
    assert financials["reconciliation_variance"] == -218.6


def test_confidence_drops_for_an_unreconciled_estimate():
    parsed = parsing.parse_estimate(estimate_text(total="1500.00"))
    status = parsing.status_for(parsed, "match", parsing.confidence_for(parsed, "match", False))

    assert status == "low_confidence"


def test_a_clean_extraction_is_successful():
    parsed = parsing.parse_estimate(estimate_text())
    confidence = parsing.confidence_for(parsed, "match", True)
    document = parsing.build_extraction(
        {"id": 1, "document_type": "repair_estimate", "text": estimate_text()},
        "1HGCR2F83HA120491",
    )

    assert confidence == 0.98
    assert document["status"] == "success"
    assert document["vin_match_status"] == "match"
    assert document["confidence"] == 0.98
    assert len(document["line_items"]) == 3


def test_a_mismatched_vin_is_reported():
    document = parsing.build_extraction(
        {
            "id": 2,
            "document_type": "repair_estimate",
            "text": estimate_text(vin="1FTFW1ED4MFA83921"),
        },
        "1HGCR2F83HA120491",
    )

    assert document["vin_match_status"] == "mismatch"
    assert document["status"] == "vin_mismatch"
    assert document["confidence"] < 0.9


def test_a_phi_document_is_quarantined_without_line_items():
    document = parsing.build_extraction(
        {"id": 3, "document_type": "medical_bill", "is_phi": True, "text": estimate_text()},
        "1HGCR2F83HA120491",
    )

    assert document["status"] == "phi_quarantined"
    assert document["contains_phi"] is True
    assert document["line_items"] == []
    assert "quarantine_reason" in document


def test_a_police_report_is_stored_without_extraction():
    document = parsing.build_extraction(
        {"id": 4, "document_type": "police_report", "text": "Narrative..."},
        "1HGCR2F83HA120491",
    )

    assert document["status"] == "not_parsed"
    assert document["line_items"] == []


def test_money_parsing_never_invents_a_value():
    assert parsing.money("$1,281.40") == 1281.40
    assert parsing.money("n/a") is None
    assert parsing.money(None) is None


def test_vin_normalisation_requires_seventeen_characters():
    assert parsing.normalize_vin(" 1hgcr2f83ha120491 ") == "1HGCR2F83HA120491"
    assert parsing.normalize_vin("12345") is None
    assert parsing.normalize_vin(None) is None
