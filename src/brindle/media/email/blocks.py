"""A newsletter's body as a short list of blocks, and how they become the email's HTML and plain text.

The blocks are what Media writes and the person edits. HTML is only ever made from them here, with every value
escaped, so nothing a source or a writer produced can add markup to a mail that goes to a customer's list. The one
unescaped piece is the footer a provider's tool requires (its own unsubscribe merge tag), which comes from the
provider's code, never from a draft.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit

MAX_BLOCKS = 60
MAX_TEXT = 5_000
SUBJECT_MAX = 150
PREVIEW_MAX = 150
KINDS = ("heading", "paragraph", "quote", "image", "button", "divider")
_URL = re.compile(r"https?://[^\s<>\"']+")
_TRAILING = ".,!?;:)"


@dataclass(frozen=True)
class Block:
    type: str
    text: str = ""          # heading, paragraph, quote
    url: str = ""           # image address, or where a button goes
    label: str = ""         # a button's words
    alt: str = ""           # an image's description

    def to_json(self) -> dict:
        data = {"type": self.type, "text": self.text, "url": self.url, "label": self.label, "alt": self.alt}
        return {key: value for key, value in data.items() if value or key == "type"}

    def words(self) -> str:
        """The text of this block a reader reads as a claim (a button's label is a call to action, not a claim)."""
        return self.text


def _public_url(value: object, what: str) -> str:
    if not isinstance(value, str) or urlsplit(value).scheme != "https" or not urlsplit(value).hostname:
        raise ValueError(f"{what} needs a web address that starts with https://")
    return value.strip()


def parse_blocks(raw: object) -> tuple[Block, ...]:
    if not isinstance(raw, list) or not raw or len(raw) > MAX_BLOCKS:
        raise ValueError(f"an email has between 1 and {MAX_BLOCKS} blocks")
    out = []
    for item in raw:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind not in KINDS:
            raise ValueError("each block is a heading, paragraph, quote, image, button or divider")
        fields = {key: item.get(key, "") for key in ("text", "url", "label", "alt")}
        if any(not isinstance(value, str) or len(value) > MAX_TEXT for value in fields.values()):
            raise ValueError("a block's text is too long")
        block = Block(kind, fields["text"].strip(), fields["url"].strip(), fields["label"].strip(), fields["alt"].strip())
        if kind in ("heading", "paragraph", "quote") and not block.text:
            raise ValueError(f"a {kind} needs some words")
        if kind == "image":
            block = Block(kind, url=_public_url(block.url, "a picture"), alt=block.alt)
        elif kind == "button":
            if not block.label:
                raise ValueError("a button needs its words")
            block = Block(kind, url=_public_url(block.url, "a button"), label=block.label)
        out.append(block)
    return tuple(out)


def body_text(subject: str, preview_text: str, blocks: tuple[Block, ...]) -> str:
    """Everything a reader would read, for checking claims, banned phrases and links."""
    return "\n".join(part for part in (subject, preview_text, *(b.words() for b in blocks)) if part.strip())


def links_in(blocks: tuple[Block, ...]) -> set[str]:
    return {b.url for b in blocks if b.type == "button" and b.url}


def _paragraph(text: str) -> str:
    """Escaped text with web addresses made links and line breaks kept."""
    out, last = [], 0
    for found in _URL.finditer(text):
        url = found.group(0).rstrip(_TRAILING)
        out.append(escape(text[last:found.start()]))
        out.append(f'<a href="{escape(url, quote=True)}" style="color:#1a5b46;">{escape(url)}</a>')
        last = found.start() + len(url)
    out.append(escape(text[last:]))
    return "".join(out).replace("\n", "<br>")


_TEXT = "font-family:Georgia,'Times New Roman',serif;font-size:17px;line-height:1.6;color:#1f2933;"
_HEAD = "font-family:Helvetica,Arial,sans-serif;font-weight:700;line-height:1.25;color:#111827;"


def _block_html(block: Block) -> str:
    if block.type == "heading":
        return f'<h2 style="{_HEAD}font-size:24px;margin:28px 0 12px;">{_paragraph(block.text)}</h2>'
    if block.type == "paragraph":
        return f'<p style="{_TEXT}margin:0 0 16px;">{_paragraph(block.text)}</p>'
    if block.type == "quote":
        return (f'<blockquote style="{_TEXT}margin:20px 0;padding:4px 0 4px 18px;border-left:3px solid #9db7c4;'
                f'color:#4b5563;">{_paragraph(block.text)}</blockquote>')
    if block.type == "image":
        return (f'<p style="margin:20px 0;"><img src="{escape(block.url, quote=True)}" alt="{escape(block.alt, quote=True)}" '
                'width="560" style="display:block;width:100%;max-width:560px;height:auto;border:0;border-radius:8px;"></p>')
    if block.type == "button":
        return (f'<p style="margin:24px 0;"><a href="{escape(block.url, quote=True)}" style="{_HEAD}display:inline-block;'
                'background:#1a5b46;color:#ffffff;font-size:16px;text-decoration:none;padding:12px 22px;'
                f'border-radius:8px;">{escape(block.label)}</a></p>')
    return '<hr style="border:0;border-top:1px solid #e5e7eb;margin:28px 0;">'


def render_html(subject: str, preview_text: str, blocks: tuple[Block, ...], *, footer_html: str = "") -> str:
    """The whole email. ``footer_html`` is the provider's own required footer (its unsubscribe merge tag)."""
    hidden = ("display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;font-size:1px;line-height:1px;"
              "color:#ffffff;")
    footer = (f'<p style="font-family:Helvetica,Arial,sans-serif;font-size:12px;line-height:1.5;color:#6b7280;'
              f'margin:32px 0 0;border-top:1px solid #e5e7eb;padding-top:16px;">{footer_html}</p>') if footer_html else ""
    body = "\n".join(_block_html(b) for b in blocks)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(subject)}</title></head>"
        '<body style="margin:0;padding:0;background:#f3f4f6;">'
        f'<div style="{hidden}">{escape(preview_text)}</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;">'
        '<tr><td align="center" style="padding:24px 12px;">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:600px;background:#ffffff;border-radius:12px;">'
        f'<tr><td style="padding:32px 40px;">{body}{footer}</td></tr></table></td></tr></table></body></html>'
    )


def render_text(blocks: tuple[Block, ...], *, footer_text: str = "") -> str:
    parts = []
    for block in blocks:
        if block.type in ("heading", "paragraph", "quote"):
            parts.append(block.text)
        elif block.type == "button":
            parts.append(f"{block.label}: {block.url}")
        elif block.type == "image" and block.alt:
            parts.append(f"[{block.alt}]")
        elif block.type == "divider":
            parts.append("-----")
    if footer_text:
        parts.append(footer_text)
    return "\n\n".join(parts)
