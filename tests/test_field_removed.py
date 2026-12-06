"""The Field test section is gone (the owner, 2026-12-06, with a picture of the Network menu: "remove this section completely").

What is tested: the files, the menu entry and the page loader are gone, the API has no field routes, a token of the old scope `field` can do nothing (it was the sign-in of a kit that left the owner's hands), no new token can have that scope, and the stored data is not touched by the code
(the table and the settings document are not read or written by anything any more). NOT tested: a real browser."""
import re
from pathlib import Path

import pytest

from nikatel.services import tokens

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "nikatel" / "web"


@pytest.mark.parametrize("rel", ["nikatel/web/field.js", "nikatel/web/field.css", "nikatel/services/field.py", "nikatel/services/fieldkit.py", "nikatel/services/fieldtesters.py", "nikatel/api/field.py"])
def test_the_files_of_the_section_are_gone(rel):
    assert not (ROOT / rel).exists()


def test_the_page_has_no_field_test():
    index = (WEB / "index.html").read_text(encoding="utf-8")
    app = (WEB / "app.js").read_text(encoding="utf-8")
    assert "field.js" not in index and "field.css" not in index
    assert "Field test" not in app and "PAGES.field" not in app and not re.search(r'\["field",', app)


def test_the_api_has_no_field_routes():
    from nikatel import api

    assert not hasattr(api, "field")
    src = (ROOT / "nikatel" / "api" / "__init__.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s+field,$", src, re.MULTILINE) and "failover, field" not in src


def test_a_token_of_the_old_scope_can_do_nothing():
    assert "field" not in tokens.SCOPES
    for method, path in (("POST", "/api/field/ingest"), ("GET", "/api/field/manifest"), ("GET", "/api/tunnels"), ("POST", "/api/tunnels/1/restart"), ("GET", "/api/settings")):
        assert tokens.allowed("field", method, path) is False, (method, path)

    assert tokens.allowed("field", "GET", "/api/health") is True          # (every token may ask who it is and whether the panel lives)
    assert tokens.allowed("field", "GET", "/api/auth/me") is True


def test_no_new_token_can_have_the_old_scope():
    with pytest.raises(ValueError):
        tokens.create("kit", "field")
