"""Which countries a posting's place names, from schema/data/places.json.

A place jobbot can't read names no country, so the Places rule shows it: an unknown place is never a reason to
hide a job. The app reads the same file (app/src/shared/rules.ts) for the countries and regions it offers.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from functools import cache
from typing import Any

from jobbot_engine.schema import data_dir
from jobbot_engine.text import first_hit


@cache
def catalogue() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((data_dir() / "places.json").read_text(encoding="utf-8"))
    return loaded


@cache
def _words() -> dict[str, list[str]]:
    """Each country's words: its places, and the cities that say which of its states or provinces a place is
    in ("Schenectady"), which the app's Location filter reads too."""
    entry = catalogue()
    words = {country: list(names) for country, names in entry["places"].items()}
    for country, codes in entry["divisions"].items():
        for name in codes.values():
            words[country] += entry["cities"].get(name, [])
    return words


@cache
def _divisions() -> dict[str, str]:
    """Each state or province by its name in lowercase, to its country."""
    return {
        name.lower(): str(country)
        for country, codes in catalogue()["divisions"].items()
        for name in codes.values()
    }


def _by_code(code: str) -> str | None:
    """The country whose two- or three-letter code this is, written in capitals."""
    entry = catalogue()
    table = entry["iso"] if len(code) == 2 else entry["iso3"]
    return next((str(c) for c, own in table.items() if own == code), None)


def _state_code(code: str) -> bool:
    return any(code.lower() in codes for codes in catalogue()["codes"].values())


# Workday's country-state-city codes: "CA-QC-LONGUEUIL", "US-CT-EAST HARTFORD", "PL-30-KALISZ", "IND-BLR-".
_WORKDAY = re.compile(r"([A-Z]{2})-[A-Z0-9]{1,3}-\S|([A-Z]{3})-[A-Z0-9]")
# The pieces a place's codes stand alone in: between commas, spaced dashes or brackets.
_PIECES = re.compile(r"\s*(?:[,()]|\s[-\u2013]\s)\s*")


def _workday_coded(segment: str) -> str | None:
    """The country Workday's code before the city says: "CA-QC-LONGUEUIL" is Canada, not California."""
    workday = _WORKDAY.match(segment)
    return _by_code(workday.group(1) or workday.group(2)) if workday else None


def _coded(segment: str) -> str | None:
    """The country a place's own code says when its words name none: a three-letter code anywhere ("NICOSIA,
    CYP"), or a two-letter one first or last that is no state or province's ("Traiskirchen, AT", "VN - Da
    Nang"). Only then: "Gurgaon, HR" is in India's Haryana, not Croatia."""
    pieces = [piece for piece in _PIECES.split(segment.strip()) if piece]
    for piece in pieces:
        if re.fullmatch(r"[A-Z]{3}", piece) and (country := _by_code(piece)):
            return country
    for piece in pieces[:1] + pieces[-1:] if len(pieces) > 1 else []:
        if re.fullmatch(r"[A-Z]{2}", piece) and not _state_code(piece) and (country := _by_code(piece)):
            return country
    return None


def _code(piece: str) -> tuple[str, str, str] | None:
    """(country, code, the city it follows) when a piece of the place is a state or province code, written in
    capitals: "TX" after a comma, "Olathe KS" or "MN-Mankato". A lowercase "or" is a word, not Oregon."""
    for country, codes in catalogue()["codes"].items():
        for code in (c.upper() for c in codes):
            if re.fullmatch(rf"{code}(\s+-.*|\s*\(.*)?", piece):
                return country, code, ""
            city = re.fullmatch(rf"(.+?)\s+{code}|{code}-(.+)", piece)
            if city:
                return country, code, city.group(1) or city.group(2)
    return None


def _country_of(piece: str) -> str | None:
    """The country a piece of the place names, by one of its places or codes."""
    code = _code(piece)
    if code is not None and not code[2]:
        return code[0]
    return next((c for c, words in _words().items() if first_hit(words, piece)), None)


def _state_of(code: str, rest: Sequence[str]) -> str | None:
    """The country whose state or province `code` is, when a piece after it names that country: "CA,
    United States" is California, though CA is also Canada's own code. None when nothing after it does."""
    for country, codes in catalogue()["codes"].items():
        if code in (c.upper() for c in codes) and any(_country_of(piece) == country for piece in rest):
            return str(country)
    return None


def _countries(segment: str) -> list[str]:
    """The countries one place in a list names. A country written last, or its two-letter code written
    first, says where all of it is ("San Jose, Costa Rica", "IT, Turin"), and a state code says which country
    the city before it is in ("Vienna, VA"); a code after another country's province is that country's own
    ("Milton, Ontario, CA")."""
    entry = catalogue()
    # Workday's address after the place: "US-CT-HARTFORD ~ 400 Main St"
    segment = segment.split("~")[0].strip()
    coded = _workday_coded(segment)
    if coded is not None:
        return [coded]
    pieces = [p.strip() for p in segment.split(",") if p.strip()]
    if not pieces:
        return []
    # A town and its state or province says which: "Malta, New York", "London, Ontario".
    if len(pieces) == 2 and (state := _divisions().get(pieces[-1].strip(" .").lower())):
        return [state]
    first = pieces[0]
    for country, iso in entry["iso"].items():
        short = first.isupper() and first.lower() in entry["names"].get(country, [])
        if len(pieces) > 1 and (first == iso or short):
            return [_state_of(first, pieces[1:]) or country]
    last = pieces[-1].strip(" .()").lower()
    for country in entry["places"]:
        if len(pieces) > 1 and last in entry["names"].get(country, [country.lower()]):
            return [country]
    found: list[tuple[int, str]] = []
    claimed: set[int] = set()
    for i, piece in enumerate(pieces):
        code = _code(piece)
        if code is None or (not code[2] and i == 0):
            continue
        country, written, city = code
        if not city:
            before = _country_of(pieces[i - 1])
            # "Toronto, CA" is Canada and "Berlin, DE" Germany: a country's own code after one of its cities.
            if before is not None and entry["iso"].get(before) == written:
                country = before
            # "Milton, Ontario, CA": a code after another country's province is that country's own; after a
            # city ("223 Oxmoor Road, Birmingham, AL") it is the city's state.
            province = _divisions().get(pieces[i - 1].strip(" .").lower())
            if i >= 2 and before is not None and before != country and province == before:
                continue
            claimed.add(i - 1)
        claimed.add(i)
        found.append((i, country))
    for i, piece in enumerate(pieces):
        if i not in claimed:
            found += [(i, c) for c, words in _words().items() if first_hit(words, piece)]
    return [country for _, country in sorted(found)]


def countries_in(place: str) -> list[str]:
    """Every country the place names, in the catalogue's order. Places are split on ";", "|" or "or"."""
    seen: set[str] = set()
    segments = re.split(r"[;|]| or ", place)
    for segment in segments:
        seen.update(_countries(segment))
    if not seen:  # a code counts only when the place's words name nowhere ("Sanand - AT/SSD, India" is India)
        seen.update(country for segment in segments if (country := _coded(segment.split("~")[0])))
    return [c for c in catalogue()["places"] if c in seen]


def _named_alone(piece: str) -> str | None:
    """The country a place in a list is when it's nothing but that country's name ("Canada", "USA"). A code
    alone ("CA") isn't one: it's California as often as Canada."""
    entry = catalogue()
    plain = piece.strip(" .").casefold()
    for country in entry["places"]:
        if plain in (country.casefold(), *entry["names"].get(country, [])):
            return str(country)
    return None


def country_named(piece: str) -> str | None:
    """The country a piece is when it's nothing but its name ("Canada", "United States of America")."""
    return _named_alone(piece)


def names_a_country(location: str) -> bool:
    """Whether one of the places a list gives ("Canada; Santa Clara, CA") is a country named alone."""
    return any(_named_alone(piece) for piece in location.split(";"))


def keep_countries(location: str, countries: Sequence[str]) -> str:
    """The place without the countries named alone that aren't among `countries`, the ones the job's own
    site says it's in: the Simplify list gave NVIDIA's Santa Clara jobs "Canada", which NVIDIA never said.
    A city or province stays whatever its country, and a place left with nothing is the first of
    `countries`."""
    pieces = [piece.strip() for piece in location.split(";") if piece.strip()]
    kept = [piece for piece in pieces if _named_alone(piece) in (None, *countries)]
    if kept == pieces:
        return location
    return "; ".join(kept) if kept else countries[0]


# Words beside a town that say how the job is done, not where.
_HOW = re.compile(r"\b(remote|hybrid|on-?site|in-office|office|headquarters|hq|in)\b", re.IGNORECASE)


_TOWN = {"nyc": "newyork", "newyorkcity": "newyork", "sf": "sanfrancisco"}


def _town(name: str) -> str:
    """A town's name in small letters alone, without accents."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    letters = re.sub(r"[^a-z0-9]+", "", plain.lower())
    return _TOWN.get(letters, letters)


def _state_named(piece: str) -> tuple[str, str] | None:
    """(country, code) when the piece is nothing but a state or province: "ON", "Ontario"."""
    code = _code(piece)
    if code is not None:
        return None if code[2] else code[:2]
    plain = piece.strip(" .").lower()
    for country, codes in catalogue()["divisions"].items():
        for short, name in codes.items():
            if name.lower() == plain:
                return country, short
    return None


@cache
def _towns(place: str) -> tuple[tuple[str, str | None, frozenset[str], frozenset[str]], ...]:
    """The towns a place names, each with its state or province's code where one is said, the countries its
    words name, and every piece that could be the town. A country or a state alone names no town, and a remote
    job with no town is "remote". Only the United States' and Canada's states are known by name, so of the
    pieces without one ("Bengaluru, Karnataka, India") the town is the one furthest from the country, and
    beside a town with its state ("Austin, TX, Main Campus") the others aren't towns."""
    found: list[tuple[str, str | None, frozenset[str], frozenset[str]]] = []
    for segment in re.split(r"[;|]| or ", place.split("~")[0]):
        countries = frozenset(countries_in(segment))
        towns: list[tuple[str, str | None]] = []
        coded = re.fullmatch(r"\s*[A-Z]{2}-([A-Z]{2})-(.+)", segment)  # Workday's "US-CT-HARTFORD"
        pieces = [coded[2], coded[1]] if coded else _PIECES.split(segment)
        for piece in (_HOW.sub(" ", p).strip(" .") for p in pieces):
            letters = _town(piece)
            if not letters or _named_alone(piece):
                continue
            state = _state_named(piece)
            # "New York, NY": a state's name before its code is the town.
            if state is not None and not (letters == "newyork" and not towns):
                if towns and towns[-1][1] is None:
                    towns[-1] = (towns[-1][0], state[1])
                continue
            code = _code(piece)  # "Olathe KS"
            if code is not None:
                towns.append((_town(code[2]), code[1]))
            elif not (re.fullmatch(r"[A-Z]{2,3}", piece) and _by_code(piece)):
                towns.append((letters, None))
        stated = [town for town in towns if town[1] is not None]
        first = next((p.strip() for p in pieces if p.strip()), "")
        country_first = _named_alone(first) or (re.fullmatch(r"[A-Z]{2,3}", first) and _by_code(first))
        maybe = frozenset(town for town, _ in towns)
        towns = stated or (towns[-1:] if country_first else towns[:1])
        if not towns and is_remote(segment):
            towns.append(("remote", None))
        found += [(town, state, countries, frozenset({town}) if stated else maybe) for town, state in towns]
    return tuple(found)


def share_a_town(one: str, other: str) -> bool:
    """Whether two places name a town in common, however each writes it ("Boulder, CO", "Boulder, Colorado,
    United States"). A town of the same name in another state or country is another town, and so is one where
    each place has a piece the other doesn't ("Main Campus, Munich", "Main Campus, Berlin")."""
    return any(
        town == named
        and (state is None or its_state is None or state == its_state)
        and (not countries or not its_countries or not countries.isdisjoint(its_countries))
        and (pieces <= its_pieces or its_pieces <= pieces)
        for town, state, countries, pieces in _towns(one)
        for named, its_state, its_countries, its_pieces in _towns(other)
    )


def is_remote(place: str) -> bool:
    return first_hit(["remote"], place) is not None


def expand(chosen: Iterable[str]) -> set[str]:
    """The countries these choices name: a region is its countries, a country itself."""
    regions: dict[str, list[str]] = catalogue()["regions"]
    found: set[str] = set()
    for name in chosen:
        found.update(regions.get(name, [name]))
    return found


def home_country(written: str) -> str | None:
    """The catalogue's country a home country names, however it's written: "USA", "us", "Ireland"."""
    entry = catalogue()
    plain = written.strip().casefold()
    for country in entry["places"]:
        names = [country.casefold(), *entry["names"].get(country, [])]
        if plain in names or plain == str(entry["iso"].get(country, "")).casefold():
            return str(country)
    return None
