from ado_triage_agent.triage_engine import extract_keywords


def test_extract_keywords_filters_noise() -> None:
    text = "Checkout service fails with HTTP 502 error when session token expires"
    keywords = extract_keywords(text)
    assert "checkout" in keywords
    assert "session" in keywords
    assert "with" not in keywords
    assert "when" not in keywords
    assert "error" not in keywords


def test_short_numeric_codes_are_kept() -> None:
    assert "502" in extract_keywords("Gateway returns 502 on promo")


def test_keywords_are_unique_and_lowercase() -> None:
    keywords = extract_keywords("Checkout CHECKOUT checkout Promo")
    assert keywords == ["checkout", "promo"]


def test_limit_keeps_longest_terms_in_original_order() -> None:
    text = "aaa bbbbbbbb cc1 dddddd eeeeeee fff gggggggg hhhhhh iiiiiiiii jjjj"
    assert extract_keywords(text, limit=4) == [
        "bbbbbbbb",
        "eeeeeee",
        "gggggggg",
        "iiiiiiiii",
    ]


def test_empty_text() -> None:
    assert extract_keywords("") == []
