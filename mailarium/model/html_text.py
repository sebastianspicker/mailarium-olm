"""HTML to plain-text conversion with semantic structure preservation."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from html import unescape
from html.entities import html5
from html.parser import HTMLParser

from .email_quote_parsing import FORWARD_INTROS, is_forward_separator, is_wrote_line

# Pre-compiled regexes for html_to_text() hot path
_RE_HEADINGS = {
    level: (
        re.compile(rf"<h{level}[^>]*>(.*?)</h{level}>", re.DOTALL | re.IGNORECASE),
        "#" * level + " ",
    )
    for level in range(1, 7)
}
_RE_BLOCKQUOTE_TAG = re.compile(r"<(/?)blockquote[^>]*>", re.IGNORECASE)
_RE_QUOTE_BAR_STYLE = re.compile(r"border-left\s*:(?!\s*(?:none|0))", re.IGNORECASE)
_RE_INDENT_STYLE = re.compile(r"border(?:-left)?\s*:\s*(?:none|0(?:px)?)\s*(?:;|$|[\"'])", re.IGNORECASE)
_MAX_QUOTE_MARKS = 20
_RE_LI_OPEN = re.compile(r"<li[^>]*>", re.IGNORECASE)
_RE_LI_CLOSE = re.compile(r"</li>", re.IGNORECASE)
_RE_LIST_TAG = re.compile(r"</?[ou]l[^>]*>", re.IGNORECASE)
_RE_TR_OPEN = re.compile(r"<tr[^>]*>", re.IGNORECASE)
_RE_TR_CLOSE = re.compile(r"</tr>", re.IGNORECASE)
_RE_TD_OPEN = re.compile(r"<t[dh][^>]*>", re.IGNORECASE)
_RE_TD_CLOSE = re.compile(r"</t[dh]>", re.IGNORECASE)
_RE_TABLE_TAG = re.compile(r"</?table[^>]*>", re.IGNORECASE)
_RE_LINK = re.compile(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.DOTALL | re.IGNORECASE)
_RE_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)
_RE_P_CLOSE = re.compile(r"</p>", re.IGNORECASE)
_RE_DIV_CLOSE = re.compile(r"</div>", re.IGNORECASE)
_RE_COMMENT = re.compile(r"<!--[\s\S]*?-->")
_RE_ALL_TAGS = re.compile(r"<[^>]+>")
_RE_WHITESPACE_COLLAPSE = re.compile(r"\s+")
_RE_HTML_TAG_START = re.compile(r"<(?:!doctype|html|head|body|div|table|style|p|br|span)(?=[\s/>])")
_RE_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_RE_HTML_BLANK_LINE_RUN = re.compile(r"\n{3,}")

_NON_RENDERED_TAGS = frozenset({"head", "title", "style", "script"})
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_QUOTED_HEAD_CHARS = 200
_QUOTED_CLASSES = frozenset(
    {"gmail_quote", "gmail_attr", "applemailquote", "yahoo_quoted", "moz-cite-prefix", "outlookmessageheader"}
)
_RE_NAMED_ENTITY = re.compile(r"&([a-zA-Z][a-zA-Z0-9]*)")
_SEMANTIC_PAIRED_TAGS = frozenset({"a", "blockquote", *(f"h{level}" for level in range(1, 7))})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "center",
        "div",
        "dl",
        "fieldset",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_ROW_TAGS = frozenset({"tr", "tbody", "thead", "tfoot"})
_CELL_END = (_ROW_TAGS | {"td", "th"}, _ROW_TAGS | {"table", "body", "html"}, frozenset({"table"}))
# Elements whose end tag may be omitted: (start tags that end them, enclosing end tags that end them, nesting containers)
_IMPLIED_END = {
    "p": (_BLOCK_TAGS, (_BLOCK_TAGS - {"p"}) | {"body", "html"}, frozenset()),
    "li": (frozenset({"li"}), frozenset({"ul", "ol", "body", "html"}), frozenset({"ul", "ol"})),
    "td": _CELL_END,
    "th": _CELL_END,
}
_NO_IMPLIED_END: tuple[frozenset[str], frozenset[str], frozenset[str]] = (frozenset(), frozenset(), frozenset())
# A zero font size hides only the text that does not set an absolute size of its own.
_ZERO_FONT = re.compile(r"font-size\s*:\s*0(?:\.0+)?(?![\d.])(?:px|pt|em|rem|%)?", re.IGNORECASE)
_OWN_FONT = re.compile(
    r"font-size\s*:\s*(?:(?=[\d.]*[1-9])(?:\d*\.)?\d+(?:px|pt|pc|rem|mm|cm|in)?(?![\d.a-z%])"
    r"|(?:x{1,3}-)?(?:small|large)\b|medium\b)",
    re.IGNORECASE,
)
_HIDDEN_STYLE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden"
    r"|max-height\s*:\s*0(?:\.0+)?(?![\d.])(?:px|pt|em|rem|%)?|max-width\s*:\s*0(?:\.0+)?(?![\d.])(?:px|pt|em|rem|%)?"
    r"|opacity\s*:\s*0(?:\.0+)?(?![\d.])|mso-hide\s*:\s*all)",
    re.IGNORECASE,
)


class _EmailHTMLFilter(HTMLParser):
    """Remove non-rendered and quoted email blocks in one bounded pass."""

    def __init__(self, *, strip_quoted: bool) -> None:
        super().__init__(convert_charrefs=False)
        self.strip_quoted = strip_quoted
        self.in_quoted_block = False  # whether the current suppression removes quoted content
        self.quoted_heads: list[str] = []  # opening text of each removed quoted block
        self.in_gmail_attribution = False
        self.gmail_depth = 0  # open <div> elements since the start of a Gmail container
        self.gmail_start = 0  # its first part
        self.gmail_quote_seen = False
        self.parts: list[str] = []
        self.suppressed_tag = ""
        self.suppressed_same_tag_depth = 0
        self.suppressed_containers = 0
        self.drop_rest = False
        self.open_tags: Counter[str] = Counter()
        self.font_stack: list[tuple[str, bool]] = []  # (tag, text hidden), filled only inside a zero font size
        self.semantic_openings: dict[str, list[int]] = {tag: [] for tag in _SEMANTIC_PAIRED_TAGS}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.drop_rest:
            return
        normalized = tag.casefold()
        if self.suppressed_tag and self._stays_suppressed(normalized):
            return
        if self._should_suppress(normalized, attrs):
            if self.drop_rest:
                return
            if normalized not in _VOID_TAGS:
                self.suppressed_tag = normalized
                self.suppressed_same_tag_depth = 1
                self.suppressed_containers = 0
            return
        self._enter_gmail_container(normalized, attrs)
        if self._enter_font(normalized, attrs):
            return
        part_index = len(self.parts)
        self.parts.append(self.get_starttag_text() or f"<{tag}>")
        if normalized in _SEMANTIC_PAIRED_TAGS:
            self.semantic_openings[normalized].append(part_index)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A self-closed link, heading, or quote has no content; kept, it would look like an opening without an end.
        if (
            not self._skipping_text()
            and tag.casefold() not in _SEMANTIC_PAIRED_TAGS
            and not self._should_suppress(tag.casefold(), attrs)
        ):
            self.parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        if self.drop_rest:
            return
        normalized = tag.casefold()
        if self.suppressed_tag and self._consumes_end_tag(normalized):
            return
        self._leave_gmail_container(normalized)
        if self._leave_font(normalized):
            if normalized in _BLOCK_TAGS:
                self.parts.append("<br>")
            return
        if normalized in _SEMANTIC_PAIRED_TAGS and self.semantic_openings[normalized]:
            self.semantic_openings[normalized].pop()
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.in_quoted_block and (self.drop_rest or self.suppressed_tag):
            if len(self.quoted_heads[-1]) < _QUOTED_HEAD_CHARS and data.strip():
                self.quoted_heads[-1] += f"{data.strip()}\n"
        if not self._skipping_text():
            # A raw "<" is text; escaped, the later tag substitutions cannot start at it.
            self.parts.append(data.replace("<", "&lt;"))

    def handle_entityref(self, name: str) -> None:
        if not self._skipping_text():
            self.parts.append(f"&{name};" if f"{name};" in html5 else f"&{name}")

    def handle_charref(self, name: str) -> None:
        if not self._skipping_text():
            self.parts.append(f"&#{name};")

    def _skipping_text(self) -> bool:
        return self.drop_rest or bool(self.suppressed_tag) or bool(self.font_stack and self.font_stack[-1][1])

    def _stays_suppressed(self, tag: str) -> bool:
        """Track a start tag inside a suppressed element; False means this tag ends that element."""
        starts, _, containers = _IMPLIED_END.get(self.suppressed_tag, _NO_IMPLIED_END)
        implied = tag in starts and not self.suppressed_containers
        if implied or (self.suppressed_tag == "head" and tag == "body"):
            self.suppressed_tag = ""
            return False
        if tag in containers:
            self.suppressed_containers += 1
        elif tag == self.suppressed_tag:
            self.suppressed_same_tag_depth += 1
        return True

    def _consumes_end_tag(self, tag: str) -> bool:
        """Track an end tag inside a suppressed element; False means an enclosing element ended."""
        if self.suppressed_tag not in _IMPLIED_END:
            if tag == self.suppressed_tag:
                self.suppressed_same_tag_depth -= 1
                if self.suppressed_same_tag_depth == 0:
                    self.suppressed_tag = ""
                    self._after_gmail_attribution()
            return True
        _, enders, containers = _IMPLIED_END[self.suppressed_tag]
        if self.suppressed_containers:
            self.suppressed_containers -= tag in containers
            return True
        if tag == self.suppressed_tag:
            self.suppressed_tag = ""
            return True
        if tag in enders and self.open_tags[tag]:
            self.suppressed_tag = ""
            return False
        return True

    def _enter_gmail_container(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Note where a Gmail container starts, and whether it marks its quote."""
        if tag == "blockquote":
            self._see_gmail_quote()
        if tag != "div" or not self.strip_quoted:
            return
        if self.gmail_depth:
            self.gmail_depth += 1
        elif any(name.casefold() == "class" and "gmail_quote" in (value or "").casefold().split() for name, value in attrs):
            self.gmail_depth, self.gmail_start, self.gmail_quote_seen = 1, len(self.parts), False

    def _leave_gmail_container(self, tag: str) -> None:
        """Remove a finished Gmail container that marks no quote: then all of it is quoted."""
        if tag != "div" or not self.gmail_depth:
            return
        self.gmail_depth -= 1
        if not self.gmail_depth and not self.gmail_quote_seen:
            self._blank_gmail_text()

    def _see_gmail_quote(self) -> None:
        """Remove the attribution that stands before the first quote of a container without a mark of its own."""
        if self.gmail_depth and not self.gmail_quote_seen:
            self._blank_gmail_text()
        self.gmail_quote_seen = True

    def _blank_gmail_text(self) -> None:
        content = _RE_ALL_TAGS.sub("\n", "".join(self.parts[self.gmail_start :]))
        self.quoted_heads.append("\n".join(content.split("\n", 40)[:40]).strip()[:_QUOTED_HEAD_CHARS])
        for index in range(self.gmail_start, len(self.parts)):
            self.parts[index] = ""

    def _after_gmail_attribution(self) -> None:
        """Remove the rest of a Gmail container whose attribution announces a forwarded message."""
        if self.in_gmail_attribution and _opens_forwarded_message(self.quoted_heads[-1]):
            self.suppressed_tag, self.suppressed_same_tag_depth = "div", 1
            self.gmail_depth = 0
        self.in_gmail_attribution = False

    def _enter_font(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        """Record a start tag and return whether its own text has a zero font size."""
        while self.font_stack and tag in _IMPLIED_END.get(self.font_stack[-1][0], _NO_IMPLIED_END)[0]:
            self.open_tags[self.font_stack.pop()[0]] -= 1
        style = next((value or "" for name, value in attrs if name.casefold() == "style"), "")
        inherited = bool(self.font_stack and self.font_stack[-1][1])
        hidden = bool(_ZERO_FONT.search(style)) or (inherited and not _OWN_FONT.search(style))
        if tag not in _VOID_TAGS:
            self.open_tags[tag] += 1
            if hidden or self.font_stack:
                self.font_stack.append((tag, hidden))
        return hidden

    def _leave_font(self, tag: str) -> bool:
        """Close a tag and return whether it belonged to an element with a zero font size."""
        inherited = bool(self.font_stack and self.font_stack[-1][1])
        if not self.open_tags[tag]:
            return inherited
        self.open_tags[tag] -= 1
        while self.font_stack:
            opened, hidden = self.font_stack.pop()
            if opened == tag:
                return hidden
        return False

    def _should_suppress(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        attributes = {name.casefold(): (value or "") for name, value in attrs}
        hidden = "hidden" in attributes or attributes.get("aria-hidden", "").casefold() == "true"
        if tag in _NON_RENDERED_TAGS or hidden or _HIDDEN_STYLE.search(attributes.get("style", "")):
            self.in_quoted_block = False
            return True
        return self.strip_quoted and self._is_quoted_block(tag, attributes)

    def _is_quoted_block(self, tag: str, attributes: dict[str, str]) -> bool:
        classes = {value.casefold() for value in attributes.get("class", "").split()}
        if tag == "div":  # Gmail's container also holds answers written between the quotes
            classes.discard("gmail_quote")
        outlook = tag == "div" and attributes.get("id", "").casefold() == "divrplyfwdmsg"
        cited = tag == "blockquote" and attributes.get("type", "").casefold() == "cite"
        if not (classes & _QUOTED_CLASSES or cited or outlook):
            return False
        self.drop_rest = outlook
        if "gmail_attr" in classes:
            self.gmail_quote_seen = True
        else:
            self._see_gmail_quote()
        self.in_gmail_attribution = tag == "div" and "gmail_attr" in classes
        self.in_quoted_block = True
        self.quoted_heads.append("")
        return True

    def visible_html(self) -> str:
        """Drop unmatched semantic openings so later substitutions stay linear."""
        for indexes in self.semantic_openings.values():
            for index in indexes:
                self.parts[index] = ""
        return "".join(self.parts)


def _filter_email_html(value: str, *, strip_quoted: bool) -> _EmailHTMLFilter:
    parser = _EmailHTMLFilter(strip_quoted=strip_quoted)
    parser.feed(_RE_NAMED_ENTITY.sub(_escape_unknown_entity, value))
    parser.close()
    return parser


def _escape_unknown_entity(match: re.Match[str]) -> str:
    """Escape an ampersand that starts no entity, such as the one in "R&D", so that it stays literal text."""
    name = match[1]
    known = f"{name};" in html5 or any(name[:length] in html5 for length in range(2, min(len(name), 6) + 1))
    return match[0] if known else f"&amp;{name}"


def _opens_forwarded_message(head: str) -> bool:
    """Return whether a removed block starts like a forwarded message."""
    first = head.partition("\n")[0]
    return is_forward_separator(first, min_dash_count=2) or first.casefold().startswith(FORWARD_INTROS)


def _mark_quoted_lines(html: str, *, only_evident: bool) -> str:
    """Replace blockquote tags with a ">" in front of every line inside them.

    Marked lines count as history and leave the body of a reply. With *only_evident* a blockquote therefore needs a
    sign that it quotes mail; without one it may be text that the sender set apart.
    """
    parts: list[str] = []
    levels: list[int] = []  # 1 for a quote, 0 for text that is only indented
    position = 0
    for tag in _RE_BLOCKQUOTE_TAG.finditer(html):
        parts.append(_quoted_lines(html[position : tag.start()], sum(levels[:_MAX_QUOTE_MARKS])))
        if not tag[1]:
            quoted = not is_indent(tag[0]) and (not only_evident or 1 in levels or _quotes_mail(html, tag))
            levels.append(int(quoted))
        elif levels:
            levels.pop()
        position = tag.end()
    parts.append(_quoted_lines(html[position:], sum(levels[:_MAX_QUOTE_MARKS])))
    return "".join(parts)


def _quotes_mail(html: str, tag: re.Match[str]) -> bool:
    """Return whether a blockquote has a bar at its side, an attribution above it, or a mail header inside."""
    above = unescape(_RE_ALL_TAGS.sub("", html[max(0, tag.start() - 400) : tag.start()])).rstrip().rpartition("\n")[2]
    inside = _RE_ALL_TAGS.sub("", html[tag.end() : tag.end() + 400]).lstrip().casefold()
    return (
        _RE_QUOTE_BAR_STYLE.search(tag[0]) is not None
        or is_wrote_line(above.strip(), next_line=">")
        or inside.startswith(("from:", "von:"))
    )


def is_indent(style: str) -> bool:
    """Return whether a blockquote only indents text: Gmail's indent button sets it apart by the missing border."""
    return _RE_INDENT_STYLE.search(style) is not None and not _RE_QUOTE_BAR_STYLE.search(style)


def _quoted_lines(html: str, depth: int) -> str:
    if not depth:
        return html
    marks = "> " * depth
    lines = _RE_ALL_TAGS.sub(lambda tag: tag[0].replace("\n", " "), html).strip().splitlines()
    return "\n" + "".join(f"{marks}{line.strip()}\n" for line in lines)


def _strip_unrendered_email_html(value: str, *, strip_quoted: bool) -> str:
    """Return visible HTML while avoiding repeated suffix-scanning regexes."""
    return _filter_email_html(value, strip_quoted=strip_quoted).visible_html()


def quotes_forwarded_message(html: str) -> bool:
    """Return whether a block removed as quoted content opens like a forwarded message."""
    return any(map(_opens_forwarded_message, _filter_email_html(html, strip_quoted=True).quoted_heads))


def looks_like_html(text: str) -> bool:
    """Detect whether a string contains HTML markup.

    OLM sometimes puts HTML content in the 'plain text' body field.
    This catches those cases so we can route them through html_to_text().
    """
    if not text:
        return False
    # Quick check for common HTML indicators
    # only check the beginning for speed; "<divya@example.com>" is not a tag
    return bool(_RE_HTML_TAG_START.search(text[:2000].lower()))


def html_to_text(html: str, *, strip_quoted: bool = True) -> str:
    """Convert HTML to readable plain text, preserving semantic structure.

    With ``strip_quoted=False`` all visible text is kept: quoted blocks and boilerplate tails too.
    """
    if not html:
        return ""
    # Remove document metadata, hidden preheaders, and quoted-client blocks in
    # one pass before the semantic formatting substitutions below.
    text = _strip_unrendered_email_html(html, strip_quoted=strip_quoted)

    # Headings → markdown-style
    for _level, (pattern, prefix) in _RE_HEADINGS.items():
        _p = prefix  # bind for lambda closure
        text = pattern.sub(
            lambda m, p=_p: f"\n{p}{m.group(1).strip()}\n",  # type: ignore[misc]
            text,
        )

    # Lists: <li> → bullet
    text = _RE_LI_OPEN.sub("\n- ", text)
    text = _RE_LI_CLOSE.sub("", text)
    text = _RE_LIST_TAG.sub("\n", text)

    # Tables: <tr> → newline, <td>/<th> → tab-separated
    text = _RE_TR_OPEN.sub("\n", text)
    text = _RE_TR_CLOSE.sub("", text)
    text = _RE_TD_OPEN.sub("\t", text)
    text = _RE_TD_CLOSE.sub("", text)
    text = _RE_TABLE_TAG.sub("\n", text)

    # Links: <a href="url">text</a> → text (url)
    text = _RE_LINK.sub(
        lambda m: f"{m.group(2).strip()} ({m.group(1)})" if m.group(1).strip() else m.group(2).strip(),
        text,
    )

    # <br> and block-level elements → newlines
    text = _RE_BR.sub("\n", text)
    text = _RE_P_CLOSE.sub("\n", text)
    text = _RE_DIV_CLOSE.sub("\n", text)
    text = _mark_quoted_lines(text, only_evident=strip_quoted)

    # Strip HTML comments (before tag removal - comments contain '>')
    text = _RE_COMMENT.sub("", text)
    # Strip remaining tags
    text = _RE_ALL_TAGS.sub("", text)
    text = unescape(text)
    text = text.replace("\xa0", " ")
    text = _RE_ZERO_WIDTH.sub("", text)
    text = clean_text(text, preserve_leading=False)
    text = _RE_HTML_BLANK_LINE_RUN.sub("\n\n", text)
    if not strip_quoted:
        return text
    text = _strip_newsletter_boilerplate_tail(text)
    return strip_legal_disclaimer_tail(text)


def _strip_newsletter_boilerplate_tail(text: str) -> str:
    """Drop low-value newsletter tail blocks when every remaining line is boilerplate.

    This is intentionally conservative: it only strips a trailing block after a
    blank-line separator, and only when each non-empty line looks like a known
    newsletter footer control such as unsubscribe or browser-preference links.
    """
    if not text:
        return ""

    lines = text.splitlines()
    if len(lines) < 3:
        return text

    boilerplate_patterns = (
        re.compile(r"(?i)\bview in browser\b"),
        re.compile(r"(?i)\bmanage preferences\b"),
        re.compile(r"(?i)\bupdate preferences\b"),
        re.compile(r"(?i)\bunsubscribe\b"),
    )

    def is_boilerplate_line(line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return True
        return any(pattern.search(stripped) for pattern in boilerplate_patterns)

    for idx, tail_lines, _non_empty_tail in _tail_blocks(lines, minimum=2, maximum=6):
        if all(is_boilerplate_line(line) for line in tail_lines):
            head = "\n".join(lines[: idx - 1]).rstrip()
            if head:
                return head
    return text


def strip_legal_disclaimer_tail(text: str) -> str:
    """Drop legal disclaimers at the end of a text, also one per language.

    Only the disclaimer goes: the block grows upwards from the end and takes in nothing but paragraphs and lines
    that carry a disclaimer cue themselves, until several distinct cues agree.
    """
    if not text:
        return ""
    for _language in range(_MAX_DISCLAIMERS):
        head = _without_last_disclaimer(text)
        if head == text:
            break
        text = head
    return text


def _without_last_disclaimer(text: str) -> str:
    """Remove the last disclaimer, or return the text unchanged."""
    lines = text.splitlines()
    block: list[str] = []
    end = len(lines)
    while end:
        if not lines[end - 1].strip():
            end -= 1
            continue
        start = end
        while start and lines[start - 1].strip():
            start -= 1
        first = _first_disclaimer_line(lines, start, end)
        block = lines[first:end] + block
        if first == end or len(block) > _MAX_DISCLAIMER_LINES:
            break
        if len(_legal_disclaimer_categories(block)) >= 3:
            head = "\n".join(lines[:first]).rstrip()
            return text if _is_only_greeting(head) else head
        if first > start:
            break
        end = start
    return text


def _is_only_greeting(head: str) -> bool:
    """Return whether nothing but a salutation would be left, so that the "footer" is the message itself."""
    return "\n" not in head and len(head) <= 60 and not head.endswith((".", "?"))


def _first_disclaimer_line(lines: list[str], start: int, end: int) -> int:
    """Return where the disclaimer begins inside one paragraph, or *end* when no line has a cue."""
    first = next((index for index in range(start, end) if _legal_disclaimer_categories(lines[index : index + 1])), end)
    if first == end:
        return end
    # The first cue may sit in a later line of a wrapped sentence.
    while first > start and len(lines[first - 1].rstrip()) >= 50 and lines[first - 1].rstrip()[-1] not in ".!?:":
        first -= 1
    return first


def _tail_blocks(
    lines: list[str],
    *,
    minimum: int,
    maximum: int,
) -> Iterator[tuple[int, list[str], list[str]]]:
    """Yield bounded trailing blocks that start after a blank separator."""
    non_empty_count = 0
    candidate_indexes: list[int] = []
    for index in range(len(lines) - 1, 0, -1):
        if lines[index].strip():
            non_empty_count += 1
            if non_empty_count > maximum:
                break
        if not lines[index - 1].strip() and minimum <= non_empty_count <= maximum:
            candidate_indexes.append(index)

    for index in reversed(candidate_indexes):
        tail_lines = lines[index:]
        non_empty_tail = [line for line in tail_lines if line.strip()]
        yield index, tail_lines, non_empty_tail


_MAX_DISCLAIMERS = 5
_MAX_DISCLAIMER_LINES = 12
_LEGAL_DISCLAIMER_CATEGORIES = {
    "confidential": re.compile(r"(?i)\b(confidential|confidentiality|privileged|vertraulich(e[nmrs]?)?)\b"),
    "recipient": re.compile(r"(?i)\bintended recipient|named recipient\b|\b(richtige|beabsichtigte)[rn]? (adressat|empfänger)"),
    "notify_delete": re.compile(
        r"(?i)\bnotify the sender\b|\bdelete (this )?(email|message)\b"
        r"|\b(informieren|benachrichtigen) sie (bitte )?(\w+ )?den absender\b"
        r"|\b(löschen|vernichten) sie (bitte )?(diese[rs]? )?(e-?mail|mail|nachricht)\b"
    ),
    "unauthorized": re.compile(
        r"(?i)\bunauthorized\b.*\b(review|use|disclosure|distribution)\b|\bprohibited\b|\bnicht gestattet\b|\buntersagt\b"
    ),
}


def _legal_disclaimer_categories(block_lines: list[str]) -> set[str]:
    """Return the distinct disclaimer cues present in a trailing block."""
    return {
        name
        for line in block_lines
        if line.strip()
        for name, pattern in _LEGAL_DISCLAIMER_CATEGORIES.items()
        if pattern.search(line)
    }


def clean_text(text: str, preserve_leading: bool = True) -> str:
    """Normalize whitespace and collapse repeated blank lines.

    By default this preserves leading indentation, which matters for plain-text
    bodies that may contain code blocks or deliberate indentation. HTML-derived
    text can disable that behavior to avoid keeping source formatting padding.
    """
    if not text:
        return ""
    lines = text.splitlines()
    cleaned: list[str] = []
    blank_count = 0

    for line in lines:
        rstripped = line.rstrip()
        if not rstripped:
            blank_count += 1
            if blank_count <= 2:
                cleaned.append("")
        else:
            blank_count = 0
            cleaned.append(rstripped if preserve_leading else rstripped.lstrip())

    return "\n".join(cleaned).strip()
