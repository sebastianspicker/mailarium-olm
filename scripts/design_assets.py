#!/usr/bin/env python3
"""Write the design copies that cannot import ``mailarium.platform.design``, or check that they match.

The static demo, the Streamlit configuration and the logo files carry their own copy of the
colors and the logo. Run this script after a change to the design module.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mailarium.platform.design import DARK, FONT, FONT_MONO, LIGHT, css_tokens, icon_svg, mark_svg, wordmark_svg  # noqa: E402


def _replace_block(path: Path, begin: str, end: str, content: str) -> str:
    """Return the file text with the lines between two marker lines replaced."""
    text = path.read_text(encoding="utf-8")
    if text.count(begin) != 1 or text.count(end) != 1:
        raise ValueError(f"{path}: expected exactly one '{begin}' and one '{end}'")
    head, rest = text.split(begin)
    tail = rest.split(end)[1]
    return f"{head}{begin}\n{content}\n{end}{tail}"


def _demo_tokens() -> str:
    light, dark = css_tokens("light"), css_tokens("dark")
    return (
        f":root {{ {light} --font:{FONT}; --mono:{FONT_MONO}; }}\n"
        f'@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ {dark} }} }}\n'
        f':root[data-theme="dark"] {{ {dark} }}'
    )


def _streamlit_colors() -> str:
    sections = []
    for name, colors in (("light", LIGHT), ("dark", DARK)):
        values = {
            "primaryColor": colors["action"],
            "backgroundColor": colors["desk"],
            "secondaryBackgroundColor": colors["field"],
            "textColor": colors["ink"],
            "borderColor": colors["control"],
            "linkColor": colors["action"],
            "dataframeBorderColor": colors["line"],
            "dataframeHeaderBackgroundColor": colors["desk"],
        }
        sections.append(f"[theme.{name}]\n" + "\n".join(f'{key} = "{value}"' for key, value in values.items()))
    return "\n\n".join(sections)


def expected_files(root: Path = ROOT) -> dict[Path, str]:
    """Return every generated file with the content it should have."""
    demo, brand = root / "demo", root / "docs" / "brand"
    config, page, styles = root / ".streamlit" / "config.toml", demo / "index.html", demo / "styles.css"
    return {
        styles: _replace_block(styles, "/* design:begin */", "/* design:end */", _demo_tokens()),
        page: _replace_block(page, "<!-- design:begin -->", "<!-- design:end -->", wordmark_svg()),
        config: _replace_block(config, "# design:begin", "# design:end", _streamlit_colors()),
        demo / "favicon.svg": icon_svg() + "\n",
        brand / "wordmark-light.svg": wordmark_svg(ink=LIGHT["ink"], standalone=True) + "\n",
        brand / "wordmark-dark.svg": wordmark_svg(ink=DARK["ink"], standalone=True) + "\n",
        brand / "wordmark-one-color.svg": wordmark_svg(ink=LIGHT["ink"], passage=LIGHT["ink"], standalone=True) + "\n",
        brand / "mark-light.svg": mark_svg(ink=LIGHT["ink"]) + "\n",
        brand / "mark-dark.svg": mark_svg(ink=DARK["ink"]) + "\n",
        brand / "icon.svg": icon_svg() + "\n",
    }


def main(argv: list[str] | None = None) -> int:
    """Write the generated files, or report the ones that differ with ``--check``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 if a file differs")
    args = parser.parse_args(argv)
    try:
        files = expected_files()
    except (OSError, ValueError) as exc:
        print(f"Design assets failed: {exc}")
        return 1
    stale = [path for path, text in files.items() if not path.is_file() or path.read_text(encoding="utf-8") != text]
    if args.check:
        for path in stale:
            print(f"{path.relative_to(ROOT)} does not match mailarium/platform/design.py; run scripts/design_assets.py")
        if not stale:
            print("Design assets match.")
        return 1 if stale else 0
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[path], encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
