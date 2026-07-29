r"""Shared HTML -> plain text helper (standard library only, no dependencies).

Dealer descriptions arrive as HTML (Carter top-level `description`, Music City
`body_html`, Rumble Seat `description`) or semi-plain text (Gruhn
`field_instr_product_description.value`). This module turns any of them into
clean, tag-free plain text so the normalized `description` field is uniform and
easy to keyword-search later (see NOTES.md "SPEC FILTERS / FUZZY SEARCH").

Why stdlib and not a regex tag-stripper: a naive re.sub("<[^>]+>", "") breaks on
real-world HTML (attributes containing ">", comments, <script>/<style> blocks).
html.parser.HTMLParser is the correct, purpose-built tool and ships with Python,
so this adds NO new dependency. html.unescape() decodes entities (&amp; -> &,
&nbsp; -> space).

Single source of truth: every normalizer (and the two LLM passes that rebuild
records) imports html_to_text from here, so cleanup logic lives in ONE place.
"""
import html
from html.parser import HTMLParser

# Tags whose *content* is not human-readable prose and must be dropped entirely.
_SKIP_TAGS = {"script", "style"}
# Tags that imply a line/paragraph break so text on either side does not run together.
_BREAK_TAGS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}


class _TextExtractor(HTMLParser):
    """Collect visible text from HTML, inserting spaces at block boundaries."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip_depth = 0  # >0 while inside a script/style block

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BREAK_TAGS:
            self._parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        # Self-closing form, e.g. <br/>.
        if tag in _BREAK_TAGS:
            self._parts.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in _BREAK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self):
        return "".join(self._parts)


def html_to_text(value):
    """Convert an HTML/text description to clean plain text.

    None or empty/whitespace-only input -> None (keeps the schema's null contract).
    Entities are decoded and tags removed; whitespace is collapsed to single spaces.
    """
    if not value:
        return None
    parser = _TextExtractor()
    parser.feed(str(value))
    parser.close()
    text = html.unescape(parser.get_text())
    text = " ".join(text.split())  # collapse all runs of whitespace/newlines
    return text or None
