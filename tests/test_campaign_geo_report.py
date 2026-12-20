from io import BytesIO

import pytest
from openpyxl import load_workbook

from services.campaign_geo_report import build_geo_workbook, extract_report_link


@pytest.mark.parametrize("message, expected", [
    ("Сначала https://example.org/first, затем [short]https://example.org/target[/short]", "https://example.org/target"),
    ("[short]https://example.org/a[/short] [short]https://example.org/b[/short]", "https://example.org/a"),
    ('Ссылка <https://example.org/a?x=1&y=2> и http://example.org/b', "https://example.org/a?x=1&y=2"),
    ("Сообщение без ссылки", None),
    (None, None),
])
def test_original_link_selection_matches_script(message, expected):
    assert extract_report_link(message) == expected


def test_report_counts_unique_phones_per_group_and_across_import():
    content = build_geo_workbook([
        ("RU", "https://example.org/a", "79161234567"),
        ("RU", "https://example.org/a", "79161234567"),
        ("RU", "https://example.org/b", "79161234567"),
        ("KZ", "https://example.org/a", "77011234567"),
        (None, None, "80012345678"),
    ])
    book = load_workbook(BytesIO(content), read_only=True)
    rows = list(book.active.values)
    assert rows[0] == ("Гео", "Ссылка", "Количество")
    assert set(rows[1:-1]) == {
        ("RU", "https://example.org/a", 1),
        ("RU", "https://example.org/b", 1),
        ("KZ", "https://example.org/a", 1),
        ("UNKNOWN", "Без ссылки", 1),
    }
    assert rows[-1] == ("ИТОГО", "Уникальных телефонов во всей загрузке", 3)
    book.close()


def test_report_removes_characters_excel_cannot_store():
    content = build_geo_workbook([("RU", "https://example.org/\x00offer", "79161234567")])
    book = load_workbook(BytesIO(content))
    assert book.active["B2"].value == "https://example.org/offer"
    assert book.active.freeze_panes == "A2"
    assert book.active.auto_filter.ref == "A1:C2"
    book.close()
