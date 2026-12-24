"""Plain text from RTF documents without a third-party parser."""

from __future__ import annotations

import codecs
import re

_TOKEN_RE = re.compile(
    rb"\\'(?P<hex>[0-9a-fA-F]{2})"
    rb"|\\(?P<word>[a-zA-Z]{1,32})(?P<number>-?\d{1,10})? ?"
    rb"|\\(?P<symbol>[^a-zA-Z])"
    rb"|(?P<brace>[{}])"
    rb"|(?P<text>[^\\{}\r\n]+)"
    rb"|[\r\n]+",
    re.DOTALL,
)
_SKIPPED_DESTINATIONS = frozenset(
    {
        b"colortbl",
        b"filetbl",
        b"fldinst",
        b"fonttbl",
        b"info",
        b"nonshppict",
        b"objdata",
        b"pict",
        b"revtbl",
        b"stylesheet",
    }
)
_WORD_TEXT = {
    b"par": "\n",
    b"line": "\n",
    b"sect": "\n",
    b"page": "\n",
    b"row": "\n",
    b"cell": "\t",
    b"tab": "\t",
    b"emdash": "\u2014",
    b"endash": "\u2013",
    b"bullet": "\u2022",
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
}
_SYMBOL_TEXT = {b"\\": "\\", b"{": "{", b"}": "}", b"~": " ", b"_": "-", b"\n": "\n", b"\r": "\n"}
_MAX_GROUP_DEPTH = 1000
_CODEPAGE_NAMES = {10000: "mac_roman", 65001: "utf-8"}


def is_rtf(content: bytes) -> bool:
    """Return whether the bytes start an RTF document."""
    return content[:64].lstrip().startswith(b"{\\rtf")


def rtf_to_text(content: bytes, *, max_chars: int) -> str:
    """Return the readable text of an RTF document, reading no further once it exceeds *max_chars*."""
    return _RtfReader(max_chars).read(content)


class _RtfReader:
    """Hold the group, code page, and output state while one document is read."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.codepage = "cp1252"
        self.parts: list[str] = []
        self.length = 0
        self.encoded = bytearray()  # adjacent bytes are decoded together, for multi-byte code pages
        self.groups: list[tuple[bool, int]] = []
        self.skipping = False
        self.deeper = 0  # open groups beyond the depth limit; they share the state of the last one below it
        self.fallback_length = 1  # characters after \uN that repeat it for old readers
        self.fallback_left = 0

    def read(self, content: bytes) -> str:
        """Read all tokens in order."""
        position = 0
        while position < len(content) and self.length <= self.max_chars:
            token = _TOKEN_RE.match(content, position)
            if token is None:  # a lone backslash at the end
                break
            position = token.end()
            if token["word"] == b"bin":
                position += max(0, int(token["number"] or 0))
            elif token["word"]:
                self._word(token["word"], token["number"])
            elif token["symbol"]:
                self._symbol(token["symbol"])
            elif token["brace"]:
                self._brace(token["brace"])
            else:
                self._bytes(bytes.fromhex(token["hex"].decode()) if token["hex"] else token["text"] or b"")
        self._flush()
        return "".join(self.parts)

    def _word(self, word: bytes, number: bytes | None) -> None:
        """Apply a control word."""
        if word in _SKIPPED_DESTINATIONS:
            self.skipping = True
        elif word == b"ansicpg" and number:
            self._set_codepage(int(number))
        elif word == b"uc":
            self.fallback_length = max(0, int(number or 1))
        elif word == b"u" and number:
            self._text(chr(int(number) % 0x10000))
            self.fallback_left = self.fallback_length
        elif word in _WORD_TEXT:
            self._text(_WORD_TEXT[word])

    def _symbol(self, symbol: bytes) -> None:
        """Apply a control symbol; ``\\*`` starts a group that readers may ignore."""
        if symbol == b"*":
            self.skipping = True
        elif symbol in _SYMBOL_TEXT:
            self._text(_SYMBOL_TEXT[symbol])

    def _brace(self, brace: bytes) -> None:
        """Save or restore the state that is local to a group."""
        self.fallback_left = 0
        if brace == b"{" and len(self.groups) >= _MAX_GROUP_DEPTH:
            self.deeper += 1
        elif brace == b"}" and self.deeper:
            self.deeper -= 1
        elif brace == b"{":
            self.groups.append((self.skipping, self.fallback_length))
        elif self.groups:
            self.skipping, self.fallback_length = self.groups.pop()

    def _set_codepage(self, number: int) -> None:
        """Use the declared code page when Python knows it."""
        name = _CODEPAGE_NAMES.get(number, f"cp{number}")
        try:
            codecs.lookup(name)
        except LookupError:
            return
        self._flush()
        self.codepage = name

    def _bytes(self, data: bytes) -> None:
        """Collect encoded text except the characters that repeat a Unicode escape."""
        repeated = min(self.fallback_left, len(data))
        self.fallback_left -= repeated
        if not self.skipping:
            self.encoded += data[repeated:]
            self.length += len(data) - repeated

    def _text(self, text: str) -> None:
        """Append decoded text."""
        self._flush()
        if not self.skipping:
            self.parts.append(text)
            self.length += len(text)

    def _flush(self) -> None:
        """Decode the collected bytes."""
        if self.encoded:
            self.parts.append(self.encoded.decode(self.codepage, errors="replace"))
            self.encoded.clear()
