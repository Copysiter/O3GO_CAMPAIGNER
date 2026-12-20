import io
import json
from pathlib import Path
import zipfile
from types import SimpleNamespace

from openpyxl import Workbook
import pytest

from schemas.campaign_import import ImportMapping
from services import campaign_import as imports


ZIP_CONTENT_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "zip_content_import"
ZIP_CONTENT_EXPECTED = json.loads((ZIP_CONTENT_FIXTURES / "expected.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def isolated_imports(tmp_path, monkeypatch):
    monkeypatch.setattr(imports, "import_root", lambda: tmp_path / "imports")
    return tmp_path


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, content in entries:
            zipped.writestr(name, content)
    return output.getvalue()


def prepare(upload, mappings=None, user_id=7, **kwargs):
    return imports.prepare_import(upload["import_id"], user_id, mappings, **kwargs)


def test_zip_merges_phone_files_preserves_duplicates_and_common_multiline_message():
    message = "Здравствуйте!\n[short]https://example.test/a[/short]\n"
    upload = imports.create_import("audience.ZIP", archive([
        ("nested/q3m7x.txt", message),
        ("v8k2p.txt", "+7 999 123 45 67\n+77011234567\n"),
        ("nested/r5z1d.txt", "79991234567\n919876543210\n"),
        ("ignored.csv", "79991234567"),
    ]), 7)
    assert upload["format"] == "zip"
    assert upload["message"] == message
    assert upload["total_rows"] == 4
    assert len(upload["sources"]) == 1
    assert upload["sources"][0]["id"] == "zip-phones"
    assert "ignored.csv" in upload["warnings"][0]
    result = prepare(upload)
    assert result["message"] == message
    assert result["valid_count"] == 4
    assert result["invalid_count"] == 0
    assert result["geo_groups"] == [
        {"geo": "IN", "count": 1}, {"geo": "KZ", "count": 1}, {"geo": "RU", "count": 2},
    ]
    assert result["rows"][0]["dst_addr"] == result["rows"][2]["dst_addr"]


def test_zip_normalizes_legacy_brazil_numbers_and_preserves_duplicate_recipients():
    upload = imports.create_import("brazil.zip", archive([
        ("f2q9w.txt", "Test message"),
        ("z8n1m.txt", "\n".join([
            "551181234567",  # Legacy mobile number.
            "5511981234567",  # Same recipient in the current format.
            "551171234567",  # Valid mobile radio number: keep unchanged.
            "79991234567",  # Valid recipient from another region.
            "551081234567",  # Invalid DDD must still be rejected.
        ])),
    ]), 7)

    result = prepare(upload)

    assert result["message"] == "Test message"
    assert result["total_rows"] == 5
    assert result["valid_count"] == 4
    assert result["invalid_count"] == 1
    assert [row["dst_addr"] for row in result["rows"]] == [
        "5511981234567", "5511981234567", "551171234567", "79991234567",
    ]
    assert result["geo_groups"] == [
        {"geo": "BR", "count": 3}, {"geo": "RU", "count": 1},
    ]
    assert result["errors"][0]["source"] == "z8n1m.txt"
    assert result["errors"][0]["row"] == 5
    assert "правилам телефонной нумерации" in result["errors"][0]["message"]


def test_zip_fields_follow_phone_and_are_mapped_to_custom_fields():
    upload = imports.create_import("batch.zip", archive([
        ("m7x2q.txt", "Здравствуйте, {field_1}! Ваш город: {field_2}."),
        ("x4k9p.txt", "\n79991234567; Иван; Москва\n+7(999)1234567;Анна; Санкт-Петербург\n79991234567;Иван;Москва\n"),
    ]), 7)
    source = upload["sources"][0]
    assert source["sample_rows"][0] == ["79991234567", "Иван", "Москва"]
    assert source["suggested_fields"] == {
        "dst_addr": 0, "field_1": 1, "field_2": 2,
        "field_3": None, "field_4": None, "field_5": None,
    }
    result = prepare(upload)
    assert result["message"] == "Здравствуйте, {field_1}! Ваш город: {field_2}."
    assert result["total_rows"] == 3
    assert result["valid_count"] == 3
    assert result["invalid_count"] == 0
    assert [(row["dst_addr"], row["field_1"], row["field_2"]) for row in result["rows"]] == [
        ("79991234567", "Иван", "Москва"),
        ("79991234567", "Анна", "Санкт-Петербург"),
        ("79991234567", "Иван", "Москва"),
    ]


def test_zip_explicit_international_prefix_is_preserved_during_region_parsing():
    upload = imports.create_import("phones.zip", archive([
        ("phones.txt", "+91 98765 43210\n++79991234567\n"),
    ]), 7)
    result = prepare(upload, default_region="RU")
    assert result["valid_count"] == result["invalid_count"] == 1
    assert result["rows"][0]["geo"] == "IN"
    assert result["rows"][0]["dst_addr"] == "919876543210"


@pytest.mark.parametrize("filename", ["mixed.txt", "mixed.zip"])
def test_automatic_geo_keeps_unknown_country_separate_from_invalid_numbers(filename):
    raw = "+79991234567\n+80012345678\n89991234567\n"
    content = archive([("phones.txt", raw)]) if filename.endswith(".zip") else raw.encode()
    upload = imports.create_import(filename, content, 7)
    original = imports.load_import(upload["import_id"], 7)

    result = prepare(upload)

    assert result["total_rows"] == 3
    assert result["valid_count"] == 2
    assert result["invalid_count"] == 1
    assert [(row["dst_addr"], row["geo"]) for row in result["rows"]] == [
        ("79991234567", "RU"), ("80012345678", None),
    ]
    assert result["geo_groups"] == [
        {"geo": "RU", "count": 1}, {"geo": None, "count": 1},
    ]
    assert result["errors"][0]["row"] == 3
    assert prepare(upload) == result
    assert imports.load_import(upload["import_id"], 7) == original
    assert original["sources"][0]["rows"][2]["values"] == ["89991234567"]


@pytest.mark.parametrize("name", [
    "q7m2x.txt",
    "nested/84kd1z.txt",
    "text.txt",
    "nested\\x2k5m.TXT",
])
def test_zip_recognizes_message_by_content_and_preserves_full_text(name):
    message = "First line\n\nSecond line\n"
    upload = imports.create_import("batch.zip", archive([
        (name, message),
        ("b/z9p4k.txt", "77011234567"),
    ]), 7)
    assert upload["message"] == message
    assert upload["total_rows"] == 1
    assert upload["warnings"] == []
    result = prepare(upload)
    assert result["message"] == message
    assert result["valid_count"] == 1
    assert result["invalid_count"] == 0
    assert result["rows"][0]["dst_addr"] == "77011234567"


@pytest.mark.parametrize("name", [
    "text.txt", "BR text.txt", "BR_text.txt", "phone-numbers.txt",
    "folder text.txt/phones.txt", "folder_text.txt\\phones.txt",
])
def test_zip_does_not_treat_phone_list_with_text_name_as_message(name):
    upload = imports.create_import("batch.zip", archive([
        (name, "79991234567\n77011234567\n"),
    ]), 7)
    assert upload["message"] is None
    result = prepare(upload)
    assert result["total_rows"] == result["valid_count"] == 2
    assert result["invalid_count"] == 0


def test_zip_classification_depends_on_content_not_filename():
    upload = imports.create_import("batch.zip", archive([
        ("text.txt", "79991234567\n77011234567\n"),
        ("phone-list.txt", "Здравствуйте!\nЭто общий текст."),
    ]), 7)
    assert upload["message"] == "Здравствуйте!\nЭто общий текст."
    assert upload["total_rows"] == 2
    result = prepare(upload)
    assert [row["dst_addr"] for row in result["rows"]] == ["79991234567", "77011234567"]
    assert result["invalid_count"] == 0


@pytest.mark.parametrize("line, phone", [
    ("79991234567", "79991234567"),
    ("+7 (999) 123-45-67", "+7 (999) 123-45-67"),
    ("8-999-123-45-67", "8-999-123-45-67"),
    ("  7 999 123 45 67;Иван", "7 999 123 45 67"),
    ("+7\u00a0999\u00a0123-45-67", "+7\u00a0999\u00a0123-45-67"),
    ("1234567;Иван", "1234567"),
])
def test_zip_phone_prefix_accepts_different_formats(line, phone):
    assert imports._zip_phone_prefix(line)[0] == phone


@pytest.mark.parametrize("line", [
    "123456", "++79991234567", "abc 79991234567", "", "() - +",
])
def test_zip_phone_prefix_requires_at_least_seven_digits(line):
    assert imports._zip_phone_prefix(line) is None


@pytest.mark.parametrize("delimiter", [";", "\t", "|", ","])
def test_zip_detects_field_delimiter_and_maps_columns_after_phone(delimiter):
    rows = delimiter.join(["79991234567", " Иван", " Москва"]) + "\n"
    rows += delimiter.join(["77011234567", " Айжан", " Алматы"])
    upload = imports.create_import("batch.zip", archive([
        ("m7x2q.txt", "Общий текст сообщения"),
        ("x4k9p.txt", rows),
    ]), 7)
    result = prepare(upload)
    assert result["message"] == "Общий текст сообщения"
    assert [(row["field_1"], row["field_2"]) for row in result["rows"]] == [
        ("Иван", "Москва"), ("Айжан", "Алматы"),
    ]


def test_zip_fields_support_quotes_and_text_without_delimiter():
    upload = imports.create_import("batch.zip", archive([
        ("p7q2x.txt", "79991234567;\"Иван; Петров\";Москва\n77011234567\n"),
        ("k9m4z.txt", "79991234568 Иван Петров\n"),
    ]), 7)
    result = prepare(upload)
    assert [(row["dst_addr"], row["field_1"], row["field_2"]) for row in result["rows"]] == [
        ("79991234567", "Иван; Петров", "Москва"),
        ("77011234567", None, None),
        ("79991234568", "Иван Петров", None),
    ]


def test_zip_uses_separator_after_each_phone_not_punctuation_inside_fields():
    upload = imports.create_import("batch.zip", archive([
        ("phones.txt", "\n".join([
            "79991234567;Иван;Москва, ул. Ленина, д. 10, кв. 5",
            "77011234567|Айжан|Алматы; улица; дом; квартира",
            "79991234568\tБорис\tТула, улица, дом, квартира",
            '79991234569,Анна,"Адрес; с; точками; и запятой, внутри"',
            "79991234570 Иван, Петров; Москва",
        ])),
    ]), 7)
    result = prepare(upload)
    assert result["valid_count"] == 5
    assert result["invalid_count"] == 0
    assert [(row["field_1"], row["field_2"]) for row in result["rows"]] == [
        ("Иван", "Москва, ул. Ленина, д. 10, кв. 5"),
        ("Айжан", "Алматы; улица; дом; квартира"),
        ("Борис", "Тула, улица, дом, квартира"),
        ("Анна", "Адрес; с; точками; и запятой, внутри"),
        ("Иван, Петров; Москва", None),
    ]


@pytest.mark.parametrize("delimiter", [";", "\t", "|", ","])
def test_zip_preserves_empty_field_positions(delimiter):
    fields = ["", "Москва", "", "Имя", ""]
    upload = imports.create_import("batch.zip", archive([
        ("phones.txt", "+7 (999) 123-45-67 " + delimiter + delimiter.join(fields)),
    ]), 7)
    source = upload["sources"][0]
    assert source["sample_rows"] == [["+7 (999) 123-45-67", *fields]]
    result = prepare(upload)
    assert result["valid_count"] == 1
    assert [result["rows"][0][f"field_{index}"] for index in range(1, 6)] == fields


@pytest.mark.parametrize("header_word", ["phone", "номер", "телефон", "dst_addr"])
@pytest.mark.parametrize("mapping_mode", ["default", "suggested", "stale"])
def test_zip_never_uses_custom_fields_as_phone_or_skips_first_recipient(header_word, mapping_mode):
    upload = imports.create_import("batch.zip", archive([
        ("phones.txt", f"79991234567;{header_word};Москва\n77011234567;79991234568;Алматы"),
    ]), 7)
    source = upload["sources"][0]
    assert source["suggested_fields"]["dst_addr"] == 0
    assert source["suggested_skip_rows"] == 0
    mappings = None
    if mapping_mode == "suggested":
        mappings = [{"source_id": source["id"], "data_fields": source["suggested_fields"], "skip_rows": 0}]
    elif mapping_mode == "stale":
        mappings = [{"source_id": source["id"], "data_fields": {"dst_addr": 1, "field_1": 0}, "skip_rows": 1}]
    result = prepare(upload, mappings)
    assert result["total_rows"] == result["valid_count"] == 2
    assert result["invalid_count"] == 0
    assert [(row["dst_addr"], row["field_1"], row["field_2"]) for row in result["rows"]] == [
        ("79991234567", header_word, "Москва"),
        ("77011234567", "79991234568", "Алматы"),
    ]


def test_zip_rejects_more_than_five_extra_fields():
    with pytest.raises(imports.CampaignImportError, match="больше пяти"):
        imports.create_import("batch.zip", archive([
            ("p7q2x.txt", "79991234567;a;b;c;d;e;f\n"),
        ]), 7)


def test_zip_non_phone_lines_in_phone_file_remain_errors():
    upload = imports.create_import("batch.zip", archive([
        ("x4k9p.txt", "79991234567\n77011234567\nне телефон\n79\n"),
    ]), 7)
    assert upload["message"] is None
    result = prepare(upload)
    assert result["total_rows"] == 4
    assert result["valid_count"] == 2
    assert result["invalid_count"] == 2
    assert [(error["source"], error["row"]) for error in result["errors"]] == [
        ("x4k9p.txt", 3), ("x4k9p.txt", 4),
    ]
    assert "не менее 7 цифр" in result["errors"][0]["message"]


def test_zip_requires_at_least_one_phone_list():
    with pytest.raises(imports.CampaignImportError, match="файлы с номерами"):
        imports.create_import("batch.zip", archive([
            ("q7m2x.txt", "Только текст сообщения"),
        ]), 7)


@pytest.mark.parametrize("filename", sorted(ZIP_CONTENT_EXPECTED))
def test_manual_zip_content_fixtures_match_expected(filename):
    spec = ZIP_CONTENT_EXPECTED[filename]
    content = (ZIP_CONTENT_FIXTURES / filename).read_bytes()
    if spec.get("error_contains"):
        with pytest.raises(imports.CampaignImportError) as error:
            imports.create_import(filename, content, 7)
        for text in spec["error_contains"]:
            assert text in error.value.detail
        return

    upload = imports.create_import(filename, content, 7)
    assert upload["message"] == spec["message"]
    result = imports.prepare_import(upload["import_id"], 7)
    assert result["valid_count"] == spec["valid_count"]
    assert result["invalid_count"] == spec["invalid_count"]
    assert len(result["rows"]) == len(spec["rows"])
    for actual, expected_row in zip(result["rows"], spec["rows"]):
        assert {key: actual.get(key) for key in expected_row} == expected_row


@pytest.mark.parametrize("message_names", [
    ["a/q7m2x.txt", "b/k2p9w.txt"],
    ["a/text.txt", "b/Text.txt"],
    ["a/x2k5.txt", "b/m8q1.txt", "c/r3z7.txt"],
])
def test_zip_rejects_ambiguous_message_candidates_with_their_paths(message_names):
    entries = [(name, "Message") for name in message_names]
    entries.append(("z8n1m.txt", "77011234567"))
    with pytest.raises(imports.CampaignImportError) as error:
        imports.create_import("batch.zip", archive(entries), 7)
    assert error.value.status_code == 422
    for name in message_names[:2]:
        assert name in error.value.detail


@pytest.mark.parametrize("filename", ["audience.csv", "audience.txt"])
def test_standalone_tables_keep_quoted_values_spaces_colons_and_links(filename):
    raw = 'телефон;имя;ссылка\n79991234567;"Иван; Петров";https://example.test/path?a=1\n'
    upload = imports.create_import(filename, raw.encode(), 7)
    source = upload["sources"][0]
    assert source["column_count"] == 3
    assert source["suggested_skip_rows"] == 1
    result = prepare(upload, [ImportMapping(source_id="file", data_fields={"dst_addr": 0, "field_1": 1, "field_2": 2}, skip_rows=1)])
    assert result["valid_count"] == 1
    assert result["rows"][0]["field_1"] == "Иван; Петров"
    assert result["rows"][0]["field_2"] == "https://example.test/path?a=1"


def test_csv_embedded_newline_is_one_record():
    raw = 'phone,message\n79991234567,"Hello\nworld"\n'
    upload = imports.create_import("audience.csv", raw.encode(), 7)
    result = prepare(upload)
    assert result["valid_count"] == 1
    assert result["rows"][0]["field_1"] == "Hello\nworld"


def test_excel_all_sheets_support_independent_column_mapping():
    book = Workbook()
    book.active.title = "First"
    book.active.append(["номер", "имя"])
    book.active.append([79991234567, "Иван"])
    other = book.create_sheet("Second")
    other.append(["имя", "номер"])
    other.append(["Айжан", "77011234567"])
    data = io.BytesIO()
    book.save(data)
    upload = imports.create_import("audience.xlsx", data.getvalue(), 7)
    assert len(upload["sources"]) == 2
    assert upload["sources"][1]["suggested_fields"]["dst_addr"] == 1
    result = prepare(upload, [
        {"source_id": "sheet-0", "data_fields": {"dst_addr": 0, "field_1": 1}, "skip_rows": 1},
        {"source_id": "sheet-1", "data_fields": {"dst_addr": 1, "field_1": 0}, "skip_rows": 1},
    ])
    assert [row["dst_addr"] for row in result["rows"]] == ["79991234567", "77011234567"]
    assert [row["field_1"] for row in result["rows"]] == ["Иван", "Айжан"]


def test_mapping_changes_do_not_mutate_original_import():
    upload = imports.create_import("audience.csv", b'79991234567;77011234567\n', 7)
    first = prepare(upload, [{"source_id": "file", "data_fields": {"dst_addr": 1}}])
    second = prepare(upload, [{"source_id": "file", "data_fields": {"dst_addr": 0}}])
    assert first["rows"][0]["geo"] == "KZ"
    assert second["rows"][0]["geo"] == "RU"


def test_phone_only_txt_with_spaces_stays_single_column():
    upload = imports.create_import("phones.txt", b'+7 999 123 45 67\n+7 701 123 45 67\n', 7)
    assert upload["sources"][0]["column_count"] == 1
    assert prepare(upload)["valid_count"] == 2


def test_user_ownership_and_uuid_paths():
    upload = imports.create_import("phones.txt", b'79991234567', 7)
    with pytest.raises(imports.CampaignImportError) as error:
        prepare(upload, user_id=8)
    assert error.value.status_code == 404
    with pytest.raises(imports.CampaignImportError) as error:
        imports.load_import("../../outside", 7)
    assert error.value.status_code == 404


def test_expired_import_cleanup_only_removes_owned_manifest(isolated_imports):
    upload = imports.create_import("phones.txt", b'79991234567', 7)
    path = imports.import_root() / upload["import_id"] / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["created_at"] = 0
    path.write_text(json.dumps(manifest))
    untouched = imports.import_root() / "unrelated"
    untouched.mkdir()
    (untouched / "notes.txt").write_text("keep")
    with pytest.raises(imports.CampaignImportError) as error:
        prepare(upload)
    assert error.value.status_code == 410
    assert imports.cleanup_expired_imports() == 1
    assert not path.exists()
    assert not (isolated_imports / upload["filename"]).exists()
    assert (untouched / "notes.txt").read_text() == "keep"


def test_upload_cleans_expired_imports_without_removing_active_ones():
    expired = imports.create_import("phones.txt", b'79991234567', 7)
    path = imports.import_root() / expired["import_id"] / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["created_at"] = 0
    path.write_text(json.dumps(manifest))
    fresh = imports.create_import("phones.txt", b'79991234567', 7)
    assert not path.exists()
    assert prepare(fresh)["valid_count"] == 1


def test_excel_declared_dimensions_are_bounded_before_iteration(monkeypatch):
    workbook = Workbook()
    workbook.active["A1"] = "79991234567"
    workbook.active["A10"] = "79991234567"
    output = io.BytesIO()
    workbook.save(output)
    monkeypatch.setattr(imports, "_row_limit", lambda: 5)
    with pytest.raises(imports.CampaignImportError, match="число строк"):
        imports.create_import("phones.xlsx", output.getvalue(), 7)


@pytest.mark.parametrize("name", ["../phones.txt", "/phones.txt", "C:\\phones.txt"])
def test_rejects_unsafe_archive_paths(name):
    with pytest.raises(imports.CampaignImportError, match="путь"):
        imports.create_import("phones.zip", archive([(name, "79991234567")]), 7)


def test_expanded_archive_size_limit(monkeypatch):
    monkeypatch.setattr(imports, "_expanded_limit", lambda: 100)
    with pytest.raises(imports.CampaignImportError, match="размер"):
        imports.create_import("phones.zip", archive([("phones.txt", "79991234567\n" * 100)]), 7)


def test_rejects_empty_or_broken_inputs():
    for filename, content in [("phones.txt", b''), ("phones.zip", b'not a zip'), ("phones.xlsx", b'not xlsx')]:
        with pytest.raises(imports.CampaignImportError):
            imports.create_import(filename, content, 7)


def test_no_valid_phones_exposes_errors_without_losing_counts():
    upload = imports.create_import("phones.txt", b'79\ninvalid\n', 7)
    result = prepare(upload)
    assert result["total_rows"] == result["invalid_count"] == 2
    assert result["valid_count"] == 0
    assert result["rows"] == []


@pytest.mark.asyncio
async def test_upload_endpoint_one_file_and_preview_owner_check():
    import httpx
    from fastapi import FastAPI
    from api import deps
    from api.v1.endpoints.upload import router

    app = FastAPI()
    app.include_router(router, prefix="/upload")
    actor = SimpleNamespace(id=7)
    app.dependency_overrides[deps.get_current_active_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload/", files={"file": ("phones.txt", b"79991234567\n77011234567")})
        assert response.status_code == 200
        uploaded = response.json()
        result = await client.post(f"/upload/{uploaded['import_id']}/preview", json={"mappings": []})
        assert result.status_code == 200
        assert result.json()["valid_count"] == 2
        assert "rows" not in result.json()

        actor.id = 8
        result = await client.post(f"/upload/{uploaded['import_id']}/preview", json={})
        assert result.status_code == 404
        actor.id = 7

        response = await client.post("/upload/", files=[
            ("file", ("one.txt", b"79991234567")),
            ("file", ("two.txt", b"77011234567")),
        ])
        assert response.status_code == 422
        assert "один файл" in response.json()["detail"]

        response = await client.post("/upload/", files={
            "file": ("ambiguous.zip", archive([
                ("a/BR text.txt", "First message"),
                ("b/BR-text.txt", "Second message"),
                ("phones.txt", "79991234567"),
            ])),
        })
        assert response.status_code == 422
        assert "a/BR text.txt" in response.json()["detail"]
        assert "b/BR-text.txt" in response.json()["detail"]


@pytest.mark.asyncio
async def test_upload_zip_preview_uses_content_suggestions_for_fields():
    import httpx
    from fastapi import FastAPI
    from api import deps
    from api.v1.endpoints.upload import router

    app = FastAPI()
    app.include_router(router, prefix="/upload")
    actor = SimpleNamespace(id=7)
    app.dependency_overrides[deps.get_current_active_user] = lambda: actor
    content = archive([
        ("m2x7q.txt", "Здравствуйте, {field_1}!"),
        ("k4p9z.txt", "79991234567; Иван\n77011234567; Айжан\n"),
    ])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/upload/", files={"file": ("audience.zip", content)})
        assert response.status_code == 200
        uploaded = response.json()
        source = uploaded["sources"][0]
        assert uploaded["message"] == "Здравствуйте, {field_1}!"
        assert source["sample_rows"][0] == ["79991234567", "Иван"]
        assert source["suggested_fields"]["field_1"] == 1

        preview = await client.post(f"/upload/{uploaded['import_id']}/preview", json={
            "mappings": [{
                "source_id": source["id"],
                "data_fields": source["suggested_fields"],
                "skip_rows": source["suggested_skip_rows"],
            }],
        })
        assert preview.status_code == 200
        assert preview.json()["valid_count"] == 2
        assert preview.json()["invalid_count"] == 0
