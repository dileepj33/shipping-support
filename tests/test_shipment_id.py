from datetime import datetime, timezone

import pytest

from shipping_support.shipment_id import (
    ShipmentIdError,
    is_new_shipment_keyword,
    make_placeholder_id,
    validate_shipment_id,
)


def test_trims_and_preserves_case():
    assert validate_shipment_id("  Fx123abC \n") == "Fx123abC"


@pytest.mark.parametrize("value", ["FX-123", "ab_12.3", "123456789"])
def test_accepts_single_ids(value):
    assert validate_shipment_id(value) == value


@pytest.mark.parametrize(
    "value",
    ["FX 123", "FX123 FX456", "FX123,FX456", "FX123;FX456", "FX1\nFX2"],
)
def test_rejects_spaces_and_multiple_ids(value):
    with pytest.raises(ShipmentIdError):
        validate_shipment_id(value)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_requires_id(value):
    with pytest.raises(ShipmentIdError):
        validate_shipment_id(value)


def test_rejects_odd_characters_and_long_ids():
    with pytest.raises(ShipmentIdError):
        validate_shipment_id("FX#123")
    with pytest.raises(ShipmentIdError):
        validate_shipment_id("A" * 65)


@pytest.mark.parametrize("value", ["NEW", "new", "  New "])
def test_new_keyword_gets_placeholder(value):
    shipment_id = validate_shipment_id(value)
    assert shipment_id.startswith("NEW-")


def test_placeholder_format():
    now = datetime(2026, 9, 29, tzinfo=timezone.utc)
    shipment_id = make_placeholder_id(now)

    assert shipment_id.startswith("NEW-20260929-")
    assert validate_shipment_id(shipment_id) == shipment_id


def test_real_id_starting_with_new_is_not_a_new_shipment():
    assert validate_shipment_id("NEW-48213") == "NEW-48213"
    assert not is_new_shipment_keyword("NEW-48213")
    assert is_new_shipment_keyword("  new ")


def test_placeholder_suffix_has_eight_hex_characters():
    suffix = make_placeholder_id().rsplit("-", 1)[1]

    assert len(suffix) == 8
    int(suffix, 16)
