# SPDX-License-Identifier: GPL-3.0-only
"""Render the repository's Markdown user guide without packaging dependencies."""

from html import escape
from pathlib import Path
import re


SOURCE = "USER-GUIDE.md"
OFFLINE_FILE = "User Guide.html"


def inline(text):
    # The guide uses code spans, emphasis, and a reference to the accompanying README.
    tokens = re.split(r"(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|\[README\.md\]\(README\.md\))", text)
    for index in range(1, len(tokens), 2):
        token = tokens[index]
        if token.startswith("`"):
            tokens[index] = f"<code>{escape(token[1:-1])}</code>"
        elif token.startswith("**"):
            tokens[index] = f"<strong>{escape(token[2:-2])}</strong>"
        elif token.startswith("*"):
            tokens[index] = f"<em>{escape(token[1:-1])}</em>"
        else:
            tokens[index] = "<code>README.md</code>"
    return "".join(escape(token) if index % 2 == 0 else token for index, token in enumerate(tokens))


def render_user_guide(directory: Path) -> bytes:
    """Render the headings, paragraphs, flat lists, and tables used in the guide."""
    sections = []
    body = []
    title = "Mesh Radio Tool User Guide"
    markdown = (directory / SOURCE).read_text(encoding="utf-8-sig")
    for block in re.split(r"\n\s*\n", markdown.strip()):
        heading = re.fullmatch(r"(#{1,3}) (.+)", block)
        if heading:
            level = len(heading[1])
            label = heading[2]
            anchor = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
            body.append(f'<h{level} id="{anchor}">{escape(label)}</h{level}>')
            if level == 1:
                title = label
            elif level == 2:
                sections.append(f'<li><a href="#{anchor}">{escape(label)}</a></li>')
            continue
        lines = block.splitlines()
        if block.startswith("|"):
            def row(line, cell):
                cells = "".join(f"<{cell}>{inline(value.strip())}</{cell}>"
                                for value in line.strip("|").split("|"))
                return f"<tr>{cells}</tr>"

            rows = "".join(row(line, "td") for line in lines[2:])
            body.append(f"<table><thead>{row(lines[0], 'th')}</thead><tbody>{rows}</tbody></table>")
            continue
        if block.startswith("- ") or re.match(r"1\. ", block):
            tag = "ul" if block.startswith("- ") else "ol"
            items = re.split(r"\n(?:- |\d+\. )", "\n" + block)[1:]
            content = "".join(f"<li>{inline(' '.join(item.splitlines()))}</li>" for item in items)
            body.append(f"<{tag}>{content}</{tag}>")
            continue
        body.append(f"<p>{inline(' '.join(lines))}</p>")

    body.insert(1, f'<nav aria-label="Contents"><ul>{"".join(sections)}</ul></nav>')
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; font-family: system-ui, sans-serif; line-height: 1.55; }}
  body {{ max-width: 52rem; margin: auto; padding: 1rem; overflow-wrap: anywhere; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ border: 1px solid GrayText; padding: .45rem; text-align: start; vertical-align: top; }}
  li + li {{ margin-top: .35rem; }}
  @media print {{ nav {{ display: none; }} h2, h3 {{ break-after: avoid; }} }}
</style>
<main>
{chr(10).join(body)}
</main>
</html>
""".encode("utf-8")
