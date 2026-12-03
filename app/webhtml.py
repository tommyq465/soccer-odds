"""HTML snippets for the site (no Streamlit, tested in tests/test_site.py).

Every function takes plain text and escapes it here, so a value read from the database (team,
player and book names, scraped reasons, agent sentences) can never inject markup. Classes are
styled by app/static/site.css.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass


def esc(text) -> str:
    return html.escape("" if text is None else str(text))


def link(name, url: str | None) -> str:
    """An escaped source link (plain name when there is no URL); only http(s) URLs link."""
    if not url or not str(url).lower().startswith(("http://", "https://")):
        return esc(name)
    return f'<a href="{esc(url)}" target="_blank" rel="noopener">{esc(name)}</a>'


def num(text) -> str:
    """Escaped number text with a true minus sign (a hyphen looks like a gap in Inter's
    tabular figures): '-215' -> '−215', '-2.6%' -> '−2.6%'."""
    t = "" if text is None else str(text)
    return esc("−" + t[1:] if t.startswith("-") else t)


def _tip(help_text: str | None) -> str:
    return f' title="{esc(help_text)}"' if help_text else ""


# --- stat tiles ------------------------------------------------------------------------------

@dataclass
class Tile:
    label: str
    value: str
    help: str | None = None
    sub: str | None = None  # small line under the value
    negative: bool = False  # a negative edge / CLV: value in the loss color


_COUNTABLE = re.compile(r"([+\-]?\$?)(\d{1,6})(?:\.(\d{1,2}))?(%?)")


def count_up(text) -> str:
    """A decorative copy of a tile value that counts up from 0 on a page's first load (CSS
    counters animated by site.css; shown only during the entrance, aria-hidden, so the real
    value stays the text people read and copy). Only plain numbers like '12', '$4.20', '+3.1%'
    or '-$5.00' count; anything else ('4–3', '1,204', '35 min ago') returns '' and just fades."""
    m = _COUNTABLE.fullmatch("" if text is None else str(text))
    if not m:
        return ""
    pre, whole, frac, suf = m.groups()
    frac_html = f'.<span class="of-cu-f{len(frac)}"></span>' if frac else ""
    style = f"--of-i: {int(whole)}; --of-f: {int(frac or 0)}"
    return (f'<span class="of-cu" aria-hidden="true" style="{style}">{num(pre)}'
            f'<span class="of-cu-i"></span>{frac_html}{esc(suf)}</span>')


def tiles(items: list[Tile], compact: bool = False) -> str:
    """A row of stat tiles; ``compact``: smaller tiles, all in one row on a desktop."""
    cells = []
    for t in items:
        sub = f'<div class="of-tile-sub">{esc(t.sub)}</div>' if t.sub else ""
        neg = " of-neg" if t.negative else ""
        cells.append(f'<div class="of-tile"><div class="of-label"{_tip(t.help)}>'
                     f'{esc(t.label)}</div><div class="of-tile-v{neg}">{count_up(t.value)}'
                     f'<span class="of-tv">{num(t.value)}</span></div>{sub}</div>')
    cls = "of-tiles of-tiles-compact" if compact else "of-tiles"
    return f'<div class="{cls}">{"".join(cells)}</div>'


# --- match cards -----------------------------------------------------------------------------

@dataclass
class Chip:
    label: str  # team name or "Draw"
    fair: str  # our fair odds, formatted
    best: str | None  # best Indiana price, formatted (None: no price yet)
    book: str | None
    state: str = ""  # "value" (solid lime), "held" (outlined) or ""
    marker: str | None = None  # small pill at the bottom, e.g. "edge +3.4%" or "value bet"
    fair_help: str | None = None  # tooltip on the fair odds
    prob: str | None = None  # our fair probability, e.g. "43%"
    cost: str | None = None  # what $100 costs at the best price, e.g. "costs $2.10 per $100"
    cost_help: str | None = None


def chip(c: Chip) -> str:
    state = f" is-{c.state}" if c.state in ("value", "held") else ""
    tag = f'<div><span class="of-chip-tag">{esc(c.marker)}</span></div>' if c.marker else ""
    prob = (f'<span class="of-chip-prob of-num" title="Our fair probability">{esc(c.prob)}'
            "</span>" if c.prob else "")
    cost = (f'<div class="of-chip-cost"{_tip(c.cost_help)}>{esc(c.cost)}</div>'
            if c.cost else "")
    best = (f'<div class="of-chip-best">best <span class="of-num">{num(c.best)}</span></div>'
            f'<div class="of-chip-book">{esc(c.book)}</div>' if c.best
            else '<div class="of-chip-best">no Indiana</div>'
                 '<div class="of-chip-book">price yet</div>')
    return (f'<div class="of-chip{state}">'
            f'<div class="of-chip-label" title="{esc(c.label)}">{esc(c.label)}</div>'
            f'<div class="of-chip-fair-row"><span class="of-chip-fair of-num"'
            f'{_tip(c.fair_help or "Our fair odds")}>{num(c.fair)}</span>{prob}</div>'
            f"{cost}{best}{tag}</div>")


def prob_bar(parts: list[tuple[str, float]]) -> str:
    """A thin bar split into our fair probabilities, in the chips' order (home, draw, away);
    its tooltip names each part."""
    parts = [(name, max(float(p), 0.0)) for name, p in parts]
    total = sum(p for _, p in parts) or 1.0
    names = ", ".join(f"{name} {p / total:.0%}" for name, p in parts)
    segs = "".join(f'<span class="of-pbar-seg of-pbar-{i}" style="flex-grow: {p / total:.4f}">'
                   "</span>" for i, (_, p) in enumerate(parts))
    return (f'<div class="of-pbar" role="img" aria-label="Fair probability: {esc(names)}" '
            f'title="Fair probability: {esc(names)}">{segs}</div>')


def day_heading(text: str) -> str:
    return f'<div class="of-day">{esc(text)}</div>'


def match_head(league: str, kickoff: str, home: str, away: str,
               note: str | None = None) -> str:
    """Two small labels on top (left, right), then the two teams; `note` is a small line under
    them."""
    note_html = f'<div class="of-note">{esc(note)}</div>' if note else ""
    return (f'<div class="of-mhead"><div class="of-eyebrow"><span>{esc(league)}</span>'
            f'<span>{esc(kickoff)}</span></div>'
            f'<div class="of-teams"><span>{esc(home)}</span><span class="of-vs">vs</span>'
            f'<span>{esc(away)}</span></div>{note_html}</div>')


def match_card(league: str, kickoff: str, home: str, away: str, chips: list[Chip],
               note: str | None = None, probs: list[tuple[str, float]] | None = None,
               foot: str | None = None, foot_help: str | None = None) -> str:
    """``foot``: a small line under the chips (the cheapest book for the match)."""
    bar = prob_bar(probs) if probs else ""
    foot_html = (f'<div class="of-card-foot"{_tip(foot_help)}>{esc(foot)}</div>'
                 if foot and chips else "")
    body = ('<div class="of-chips">' + "".join(chip(c) for c in chips) + "</div>"
            if chips else "")
    return match_head(league, kickoff, home, away, note) + bar + body + foot_html


# --- value bet cards -------------------------------------------------------------------------

@dataclass
class BetCard:
    league: str
    kickoff: str
    match: str
    pick: str
    fair: str
    price: str
    book: str
    edge: str
    stake: str
    as_of: str
    explanation: str | None = None


def bet_card(b: BetCard) -> str:
    def stat(label: str, value: str, strong: bool = False) -> str:
        cls = "of-bet-v of-num" + (" is-strong" if strong else "")
        return (f'<div><div class="of-label">{esc(label)}</div>'
                f'<div class="{cls}">{num(value)}</div></div>')

    why = (f'<p class="of-bet-why"><span class="of-label">Why</span> {esc(b.explanation)}</p>'
           if b.explanation else "")
    return (f'<div class="of-bet"><div class="of-eyebrow"><span>{esc(b.league)}</span>'
            f'<span>{esc(b.kickoff)}</span></div>'
            f'<div class="of-bet-match">{esc(b.match)}</div>'
            f'<div class="of-bet-pick">{esc(b.pick)}</div>'
            '<div class="of-bet-stats">'
            + stat("Best price", b.price, strong=True) + stat("Book", b.book)
            + stat("Fair odds", b.fair) + stat("Edge", b.edge, strong=True)
            + stat("Stake", b.stake) + "</div>"
            f'<div class="of-note">Judged by {esc(b.as_of)}</div>{why}</div>')


# --- labeled lines ("Why this price") and misc -----------------------------------------------

def lines(rows: list[tuple[str, str, list[tuple[str, str | None]], str | None]]) -> str:
    """(label, text, credits, label tooltip) rows as a two-column grid."""
    cells = []
    for label, text, credits, tip in rows:
        val = esc(text)
        if credits:
            val += (' <span class="of-src">· source: '
                    + ", ".join(link(n, u) for n, u in credits) + "</span>")
        cells.append(f'<div class="of-label"{_tip(tip)}>{esc(label)}</div>'
                     f'<div class="of-line-v">{val}</div>')
    return f'<div class="of-lines">{"".join(cells)}</div>'


def signed(text: str) -> str:
    """A signed number (edge, CLV) with a true minus; negative ones in the loss color."""
    neg = str(text).startswith("-")
    return f'<span class="of-num{" of-neg" if neg else ""}">{num(text)}</span>'


def edge_row(label: str, parts: list[tuple[str, str]], help_text: str | None = None) -> str:
    """One labeled line of (name, signed value) parts, e.g. the three outcome edges."""
    val = " · ".join(f"{esc(n)} {signed(v)}" for n, v in parts)
    return (f'<div class="of-lines"><div class="of-label"{_tip(help_text)}>{esc(label)}</div>'
            f'<div class="of-line-v">{val}</div></div>')


def items(rows: list[tuple[str, list[tuple[str, str | None]]]]) -> str:
    """A plain list: each row is (text, credits); credits become escaped source links."""
    lis = []
    for text, credits in rows:
        src = (' <span class="of-src">· source: '
               + ", ".join(link(n, u) for n, u in credits) + "</span>") if credits else ""
        lis.append(f"<li>{esc(text)}{src}</li>")
    return f'<ul class="of-list">{"".join(lis)}</ul>'


def quote(text: str) -> str:
    return f'<blockquote class="of-quote">{esc(text)}</blockquote>'


def label(text: str, help_text: str | None = None) -> str:
    return f'<div class="of-label of-part"{_tip(help_text)}>{esc(text)}</div>'


def empty(title: str, text: str) -> str:
    return (f'<div class="of-empty"><div class="of-empty-t">{esc(title)}</div>'
            f'<div class="of-empty-x">{esc(text)}</div></div>')


def notice(text: str) -> str:
    return f'<div class="of-notice">{esc(text)}</div>'


def masthead(title: str, intro: str | None = None) -> str:
    sub = f'<p class="of-intro">{esc(intro)}</p>' if intro else ""
    return (f'<div class="of-masthead"><div class="of-eyebrow">Soccer Fair Odds</div>'
            f"<h1>{esc(title)}</h1>{sub}</div>")


# --- Home page -------------------------------------------------------------------------------

# A football pitch in thin lines, drawn by site.css (.of-pitch) behind the hero text.
PITCH = '<div class="of-pitch" aria-hidden="true"></div>'


def hero(title: str, tagline: str, eyebrow: str) -> str:
    return (f'<div class="of-hero">{PITCH}<div class="of-hero-text">'
            f'<div class="of-eyebrow">{esc(eyebrow)}</div><h1>{esc(title)}</h1>'
            f'<p class="of-tagline">{esc(tagline)}</p></div></div>')


ICON_NAMES = ("market", "margin", "flag")  # simple line icons drawn by site.css


def icon(name: str) -> str:
    if name not in ICON_NAMES:
        raise ValueError(name)
    return f'<span class="of-icon of-icon-{name}" aria-hidden="true"></span>'


def steps(rows: list[tuple[str, str, str]]) -> str:
    """(icon name, title, text) per step, numbered in order."""
    lis = "".join(
        f'<li class="of-step"><span class="of-step-icon">{icon(i)}</span>'
        f'<div class="of-label">Step {n}</div><div class="of-step-t">{esc(t)}</div>'
        f'<p class="of-step-x">{esc(x)}</p></li>'
        for n, (i, t, x) in enumerate(rows, start=1))
    return f'<ol class="of-steps">{lis}</ol>'


def kickoff_card(league: str, kickoff: str, home: str, away: str,
                 odds: tuple[str, str, str] | None, href: str = "matches") -> str:
    """A compact match card linking to the Matches page; `odds` = fair home/draw/away."""
    if odds:
        cells = "".join(f'<div><div class="of-label">{esc(k)}</div>'
                        f'<div class="of-kick-v of-num">{num(v)}</div></div>'
                        for k, v in zip(("Home", "Draw", "Away"), odds, strict=True))
        body = f'<div class="of-kick-odds">{cells}</div>'
    else:
        body = '<div class="of-note">Not priced yet</div>'
    return (f'<a class="of-kick" href="{esc(href)}" target="_self" title="Open in Matches">'
            f'<div class="of-eyebrow"><span>{esc(league)}</span><span>{esc(kickoff)}</span>'
            f'</div><div class="of-kick-teams"><div>{esc(home)}</div><div>{esc(away)}</div>'
            f"</div>{body}</a>")


def kickoff_grid(cards: list[str]) -> str:
    return f'<div class="of-kicks">{"".join(cards)}</div>'


FOOTER = (
    '<footer class="of-foot">'
    "21+ · Gambling problem? Call 1-800-GAMBLER · For information only, not betting advice "
    "· Football data provided by the "
    '<a href="https://www.football-data.org/" target="_blank" rel="noopener">'
    "Football-Data.org API</a>.</footer>")
