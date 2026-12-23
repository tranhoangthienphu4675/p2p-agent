from pathlib import Path

from seed_fatura_to_odoo import order_tag, product_codes

from golden.models import Manifest

PATH = Path(__file__).parents[2] / "data/golden/manifest.json"
CASES = Manifest.model_validate_json(PATH.read_text(encoding="utf-8")).cases


def test_product_codes_use_the_printed_sku_or_a_neutral_code() -> None:
    assert product_codes(CASES[0]) == ["572372", "060387", "490537", "477174"]
    assert product_codes(CASES[1]) == ["P00201", "P00202", "P00203"]


def test_product_codes_are_unique_across_cases() -> None:
    codes = [code for case in CASES for code in product_codes(case)]
    assert len(codes) == len(set(codes))


def test_order_tag_has_the_contract_format() -> None:
    assert order_tag(CASES[0]) == "department=FIN; is_urgent=false"
