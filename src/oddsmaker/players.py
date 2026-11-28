"""Player-name matching across sources (FPL, ESPN, Sports Mole, lineups).

Kept free of heavy imports so the website can use it (pricing.news_hold re-exports both names).
"""

from __future__ import annotations

import unicodedata


def normalize_name(name: str) -> str:
    """'Martin Ødegaard' -> 'martin odegaard'. Accents and punctuation removed."""
    s = unicodedata.normalize("NFKD", name.replace("ø", "o").replace("Ø", "O"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if c.isalnum() else " " for c in s.lower())
    return " ".join(s.split())


def same_player(a: str, b: str) -> bool:
    """Exact normalised match, or same surname with a compatible first name / mononym.

    'Bukayo Saka' ~ 'B. Saka' ~ 'Saka'; 'Gabriel Jesus' !~ 'Gabriel Martinelli'.
    """
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = na.split(), nb.split()
    if len(ta) >= 2 and sorted(ta) == sorted(tb):
        return True  # same words, other order: 'Mitoma Kaoru' ~ 'Kaoru Mitoma'
    short, long_ = sorted((ta, tb), key=len)
    if (len(short) >= 2 and len(long_) > len(short) and short[0] == long_[0]
            and set(short) <= set(long_)):
        return True  # 'David Raya' ~ 'David Raya Martin' (FPL often lists full names)
    if ta[-1] != tb[-1]:
        return False
    if len(ta) == 1 or len(tb) == 1:
        return True
    return ta[0][0] == tb[0][0]
