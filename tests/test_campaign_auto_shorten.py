from types import SimpleNamespace

from api.v1.endpoints.campaigns import (
    can_auto_shorten_links,
    mark_links_for_shortening,
)
from core.permissions import AUTO_SHORTEN_LINKS_PERMISSION
from schemas.campaign import CampaignRequest


def test_auto_shorten_is_disabled_by_default():
    assert CampaignRequest().auto_shorten_links is False


def test_auto_shorten_permission_key():
    assert AUTO_SHORTEN_LINKS_PERMISSION == "campaign.auto_shorten_links"


def test_superuser_can_auto_shorten_links():
    user = SimpleNamespace(is_superuser=True, permissions=[])

    assert can_auto_shorten_links(user) is True


def test_user_with_permission_can_auto_shorten_links():
    user = SimpleNamespace(
        is_superuser=False,
        permissions=[AUTO_SHORTEN_LINKS_PERMISSION],
    )

    assert can_auto_shorten_links(user) is True


def test_user_without_permission_cannot_auto_shorten_links():
    user = SimpleNamespace(is_superuser=False, permissions=[])

    assert can_auto_shorten_links(user) is False


def test_marks_all_http_links_and_preserves_trailing_punctuation():
    text = (
        "First https://example.com/path?a=1&b=2, "
        "then http://example.org/end."
    )

    assert mark_links_for_shortening(text) == (
        "First [short]https://example.com/path?a=1&b=2[/short], "
        "then [short]http://example.org/end[/short]."
    )


def test_does_not_mark_existing_short_link_twice():
    text = "Keep [short]https://example.com/a[/short] and https://example.com/b"

    assert mark_links_for_shortening(text) == (
        "Keep [short]https://example.com/a[/short] "
        "and [short]https://example.com/b[/short]"
    )


def test_marks_link_after_custom_field_substitution():
    text = "Personal link: {field_1}".replace(
        "{field_1}",
        "https://example.com/personal",
    )

    assert mark_links_for_shortening(text) == (
        "Personal link: [short]https://example.com/personal[/short]"
    )


def test_preserves_balanced_parentheses_inside_url():
    text = "See https://example.com/wiki/Test_(value)."

    assert mark_links_for_shortening(text) == (
        "See [short]https://example.com/wiki/Test_(value)[/short]."
    )


def test_excludes_unmatched_closing_parenthesis_from_url():
    text = "See (https://example.com/path)."

    assert mark_links_for_shortening(text) == (
        "See ([short]https://example.com/path[/short])."
    )
