"""One look for the whole panel (the owner, 2026-12-29): web/one.css is the last stylesheet and the one place that decides the shape of the shared controls."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "nikatel" / "web"
CSS = (WEB / "one.css").read_text(encoding="utf-8")
CODE = re.sub(r"/\*.*?\*/", "", CSS, flags=re.DOTALL)


def test_it_is_the_last_stylesheet_and_is_stamped():
    links = re.findall(r'rel="stylesheet" href="/static/([a-z0-9_]+\.css)"', (WEB / "index.html").read_text(encoding="utf-8"))
    assert links[-1] == "one.css"
    assert '"one.css"' in (WEB.parent / "main.py").read_text(encoding="utf-8")          # (an update never shows an old copy)


def test_everything_is_in_the_one_layer_and_important():
    assert CODE.strip().startswith("@layer one {") and CODE.count("@layer") == 1 and CODE.count("{") == CODE.count("}")
    body = CODE.split("@media (min-width: 761px) {", 1)[1]
    decl = [d.strip() for block in re.findall(r"\{([^{}]*)\}", body) for d in block.split(";") if d.strip()]
    assert len(decl) > 200 and not [d for d in decl if not d.endswith("!important")]          # (a rule of a layer that is NOT important loses against every old rule)


def test_the_sizes_do_not_reach_a_phone():
    before = CODE.split("@media (min-width: 761px) {", 1)[0]
    assert not re.search(r"(?<!-)\b(height|width|padding|margin)\s*:", before)


def test_the_colours_follow_the_theme():
    assert "--o-line: color-mix(in srgb, var(--text)" in CODE and 'html[data-mode="light"] {' in CODE and "--o-head: color-mix(in srgb, var(--text) 3.5%, var(--bg))" in CODE
