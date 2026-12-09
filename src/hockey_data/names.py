"""Name and team normalization helpers used to join datasets."""

from __future__ import annotations

import re
import unicodedata


def normalize_text(value: str) -> str:
    """Lowercase, strip accents/punctuation, and collapse whitespace."""
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.replace("&", " and ")
    # J.T. -> jt, O'Reilly -> oreilly, Jean-Luc -> jean luc
    value = re.sub(r"[.'’`]", "", value)
    value = re.sub(r"[^a-zA-Z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip().lower()


def normalize_name(value: str) -> str:
    """Normalize a person's name for matching."""
    return normalize_text(value)


def normalize_team(value: str) -> str:
    """Normalize a team name or abbreviation for matching."""
    return normalize_text(value)


# Yahoo-style abbreviations plus historical/current team-name aliases. Quanthockey
# uses full names and some relocated franchises changed names between seasons.
NHL_TEAMS: dict[str, tuple[str, ...]] = {
    "ANA": ("Anaheim Ducks",),
    "ARI": ("Arizona Coyotes", "Phoenix Coyotes"),
    "BOS": ("Boston Bruins",),
    "BUF": ("Buffalo Sabres",),
    "CGY": ("Calgary Flames",),
    "CAR": ("Carolina Hurricanes",),
    "CHI": ("Chicago Blackhawks",),
    "COL": ("Colorado Avalanche",),
    "CBJ": ("Columbus Blue Jackets",),
    "DAL": ("Dallas Stars",),
    "DET": ("Detroit Red Wings",),
    "EDM": ("Edmonton Oilers",),
    "FLA": ("Florida Panthers",),
    "LA": ("Los Angeles Kings", "LAK"),
    "MIN": ("Minnesota Wild",),
    "MTL": ("Montreal Canadiens", "Montréal Canadiens"),
    "NSH": ("Nashville Predators",),
    "NJ": ("New Jersey Devils", "NJD"),
    "NYI": ("New York Islanders",),
    "NYR": ("New York Rangers",),
    "OTT": ("Ottawa Senators",),
    "PHI": ("Philadelphia Flyers",),
    "PIT": ("Pittsburgh Penguins",),
    "SJ": ("San Jose Sharks", "SJS"),
    "SEA": ("Seattle Kraken",),
    "STL": ("St. Louis Blues", "Saint Louis Blues"),
    "TB": ("Tampa Bay Lightning", "TBL"),
    "TOR": ("Toronto Maple Leafs",),
    "UTA": ("Utah Mammoth", "Utah Hockey Club"),
    "VAN": ("Vancouver Canucks",),
    "VGK": ("Vegas Golden Knights",),
    "WSH": ("Washington Capitals",),
    "WPG": ("Winnipeg Jets",),
}

# Build a lookup by full name and by abbreviation/alias.
_TEAM_LOOKUP: dict[str, str] = {}
_FULL_NAMES: dict[str, str] = {}
for _abbr, _names in NHL_TEAMS.items():
    _TEAM_LOOKUP[_abbr.lower()] = _abbr
    for _name in _names:
        _TEAM_LOOKUP[normalize_team(_name)] = _abbr
        _FULL_NAMES[normalize_team(_name)] = _abbr


def canonical_team(value: str | None) -> str | None:
    """Return Yahoo's abbreviation for a team name/abbreviation.

    Accepts values like ``EDM``, ``Edmonton Oilers`` or the Quanthockey
    search-result format ``2026-2027 - Edmonton Oilers @ NHL``.
    """
    if not value:
        return None
    normalized = normalize_team(value)
    if not normalized:
        return None
    if normalized in _TEAM_LOOKUP:
        return _TEAM_LOOKUP[normalized]
    for name, abbr in _FULL_NAMES.items():
        if name and name in normalized:
            return abbr
    return None


def _name_tokens(name: str) -> list[str]:
    tokens = normalize_name(name).split()
    while tokens and tokens[-1] in {"jr", "sr", "ii", "iii", "iv", "v"}:
        tokens.pop()
    return tokens


# Common first-name equivalents that are not simple prefixes. Keeping this
# narrow is deliberate: a wrong player link is worse than an unmatched player,
# which can still be projected through a synthetic fallback row.
_FIRST_NAME_ALIASES = {
    frozenset(group)
    for group in (
        ("alex", "alexander", "alexandre", "sasha"),
        ("alexei", "alexey", "aleksei", "aleksey"),
        ("andrei", "andrey"),
        ("andy", "andrew", "drew"),
        ("arseni", "arseny"),
        ("artem", "artyom"),
        ("ben", "benny", "benjamin"),
        ("bill", "billy", "will", "willie", "william"),
        ("bo", "benoit", "benoit-olivier"),
        ("bob", "bobby", "rob", "robby", "robert"),
        ("cam", "cameron"),
        ("chris", "christopher"),
        ("dan", "danny", "daniel"),
        ("danil", "daniil", "danny"),
        ("dave", "david"),
        ("dmitri", "dmitry"),
        ("ed", "eddie", "edward"),
        ("egor", "yegor"),
        ("evgeni", "evgenii", "evgeny", "yevgeni", "yevgeny"),
        ("fedor", "fyodor"),
        ("gabe", "gabriel"),
        ("georgi", "georgii", "georgy"),
        ("greg", "gregory"),
        ("jack", "john", "jj"),
        ("jake", "jacob"),
        ("jeff", "jeffrey"),
        ("jim", "jimmy", "james"),
        ("joe", "joey", "joseph"),
        ("john", "johnny", "jon", "jonathan"),
        ("josh", "joshua"),
        ("ken", "kenny", "kenneth"),
        ("mackie", "matt", "matty", "matthew"),
        ("max", "maxwell", "maximilian"),
        ("mike", "michael", "mikey"),
        ("nate", "nathan"),
        ("nick", "nicky", "nicolas", "nicholas"),
        ("nikke", "niklas"),
        ("oskar", "oscar"),
        ("pat", "patrick"),
        ("pete", "peter"),
        ("rich", "richie", "rick", "ricky", "richard"),
        ("ron", "ronald"),
        ("sam", "samuel"),
        ("sergei", "sergey"),
        ("steve", "steven", "stephen"),
        ("teddy", "teodors"),
        ("tom", "tommy", "thomas"),
        ("tony", "anthony"),
        ("vasili", "vasily"),
        ("vinny", "vince", "vincent"),
        ("zach", "zachary"),
    )
}


def _first_name_compatible(left: list[str], right: list[str]) -> bool:
    """Match first names while allowing initials and common nicknames."""
    if not left or not right:
        return False
    left_text = " ".join(left)
    right_text = " ".join(right)
    if left_text == right_text:
        return True
    if len(left) == 1 and len(right) == 1:
        first, second = left[0], right[0]
        if len(first) == 1 and second.startswith(first):
            return True
        if len(second) == 1 and first.startswith(second):
            return True
        if min(len(first), len(second)) >= 3 and (
            first.startswith(second) or second.startswith(first)
        ):
            return True
        for group in _FIRST_NAME_ALIASES:
            if first in group and second in group:
                return True
    # Handle names written as initials, e.g. P.O. Joseph vs Pierre-Olivier.
    if len(left) == len(right) and all(len(part) == 1 for part in left):
        return all(part == other[0] for part, other in zip(left, right))
    if len(left) == len(right) and all(len(part) == 1 for part in right):
        return all(part == other[0] for part, other in zip(left, right))
    return False
