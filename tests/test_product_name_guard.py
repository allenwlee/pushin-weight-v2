"""A finding's observed name may create a Product only when it reads as a product name.

Owner decision 2026-12-07 after the candidate-21 replay: the publisher-article identity path
had created Products from literal descriptions. These names come from that replay.
"""

import pytest

from core.product_identity import looks_like_product_name

BRANDED = {"brand_id": "mistral", "category": "model-other"}
UNBRANDED_OTHER = {"brand_id": None, "category": "other"}


@pytest.mark.parametrize("name", [
    "new AI model for car crash simulation",  # Crashtral post that never named the model
    "recipe",                                  # GLM-5.3 Flash single-Spark recipe
    "new release",
    "open-source model for vehicle crash simulation",
])
def test_descriptions_and_bare_words_do_not_create_products(name):
    assert looks_like_product_name(name, BRANDED) is False


@pytest.mark.parametrize("name", [
    "Crashtral", "Colony", "Ergo", "Kimi K3.1 Pro", "GLM-5.3 Flash", "MiniMax M4",
    "Battle Resource Optimization (BRO) platform", "Hopper原生内核", "第二代 VLA", "flint-v1.1",
])
def test_product_names_still_qualify(name):
    assert looks_like_product_name(name, BRANDED) is True


def test_no_brand_and_category_other_never_creates():
    # Muse Charm: no brand attribution and category "other"; the rubric names no exact Product.
    assert looks_like_product_name("Muse Charm", UNBRANDED_OTHER) is False
    assert looks_like_product_name("Muse Charm", {"brand_id": "llama", "category": "other"}) is True
    assert looks_like_product_name("Muse Charm", {"brand_id": None, "category": "model-other"}) is True


def test_empty_or_overlong_names_do_not_qualify():
    assert looks_like_product_name("", BRANDED) is False
    assert looks_like_product_name("A B C D E F G", BRANDED) is False
