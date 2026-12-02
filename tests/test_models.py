"""API resource values and conversions in models (SP-MLC-070)."""
from datetime import date, datetime
from decimal import Decimal

import pytest

from makeleaps_client import Document, DocumentArchive, Partner, Client, Contact
from conftest import resource


@pytest.mark.req('SP-MLC-009')
@pytest.mark.req('SP-MLC-024')
def test_models_preserve_api_values_and_convert_money_and_dates():
    """書類の全 field を保ち、金額と日付を Python の型で扱える。"""
    raw = resource('document')
    raw['future_field'] = {'untouched': ['value']}
    raw['document_type'] = 'future-kind'
    doc = Document.model_validate(raw)
    assert doc.total == Decimal('123.40')
    assert doc.date == date(2025, 4, 12)
    assert doc.modified == datetime.fromisoformat('2025-04-12T01:02:03+00:00')
    assert doc.lineitems[0].unit_cost == Decimal('123.40')
    assert doc.tax_group_totals[0].tax == Decimal('12.34')
    assert doc.mixed_tax_rate_totals['10'].tax.amount == Decimal('12.34')
    assert doc.model_dump() == raw
    assert Document().model_dump() == {}
    for model, name in [(Partner, 'partner'), (Client, 'client'), (Contact, 'contact'), (DocumentArchive, 'archive')]:
        data = resource(name)
        assert model.model_validate(data).model_dump() == data
        assert model().model_dump() == {}


@pytest.mark.req('SP-MLC-009')
@pytest.mark.req('SP-MLC-024')
@pytest.mark.parametrize('address', [
    {'formatted_html': '<p>Example address</p>'},
    None,
    'Example address',
])
def test_contact_default_address_preserves_objects_null_and_strings(address):
    """担当者の既定の住所を object と null と文字列のまま返す。"""
    raw = {**resource('contact'), 'default_address': address}
    contact = Contact.model_validate(raw)
    assert contact.default_address == address
    assert contact.model_dump() == raw


@pytest.mark.req('SP-MLC-009')
def test_contact_keeps_expanded_owner_resource():
    """担当者の所有者が resource の全体でも、受けた形を保つ。"""
    raw = {'owner': resource('client')}
    assert Contact.model_validate(raw).model_dump() == raw
