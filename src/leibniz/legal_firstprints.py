"""Phase F71: which catalogue records' first print is a recent Academy volume.

§71 UrhG (the *editio princeps*) runs, like §70, 25 years from first
publication; :mod:`leibniz.legal` holds the rule and the volume registry
(``free_from = 1 January of first_publication_year + 26``). This module counts,
for every record of ``katalog_records``, where its Academy volume stands by that
registry's own rule and whether the ``drucke`` field names an older print. It
counts; it decides nothing and takes no position on the law.

The classes:

* ``a`` — the record's Academy volume is free on the day of the count;
* ``b`` — the volume is younger and ``drucke`` names a print older than it;
* ``c`` — the volume is younger and no older print is named: the candidates;
* ``d`` — no Academy volume is named (unedited, or assigned to a series only);
* ``e`` — undecidable, with the reason.

The Academy volume comes from the record's ``aa_refs`` read off the
``Akademie Ausgabe`` cell (``source`` ``aa_column``; the references read off
``Bezüge`` name other witnesses and are not used), the edition from the
cell's ``Aufl.`` year where the registry lists several.

``drucke`` is the catalogue's prose. It is cut into entries at a dash that
opens one (`` -Klopp, …``), and an entry is *read* only where one of the
patterns of :data:`PATTERNS` finds a year in it. An entry no pattern reads
leaves the record undecided, never classed ``b``: a younger volume goes to
``c`` only when ``drucke`` is empty or every entry in it was read and none is
older; otherwise to ``e``. The report prints each pattern with its counts and
the commonest openings of the entries nothing read, so the owner sees what was
recognised and what was not.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from leibniz import legal

CLASSES: dict[str, str] = {
    "a": "Academy volume free (25 years or more after its year, by the registry's rule)",
    "b": "volume younger; drucke names an older print",
    "c": "volume younger; no older print named (the candidates)",
    "d": "no Academy volume named (unedited, or a series only)",
    "e": "undecidable (the reason in the table below)",
}

_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII"}

# The patterns that read a year out of one ``drucke`` entry: key, what it
# reads, the expression (group ``year``). Kept small on purpose: an entry
# none of them reads stays unread.
PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "laa",
        "an Academy print with its year: `LAA III,1 (1976)`",
        re.compile(r"\bL?AA\s+[IVX]+\s*,\s*\d+\s*\((?P<year>\d{4})\)"),
    ),
    (
        "paren-year-page",
        "a year in parentheses before the page: `Newton 2 (1960), S.57`, `1 (1749) S.467`",
        re.compile(r"\((?P<year>\d{4})\)\s*,?\s*(?:\d+\s+)?S\.\s*\d"),
    ),
    (
        "year-comma-page",
        "a year, a comma, the page: `Klopp, Werke, 10, 1877, S.54`, `Madrid 2021, S. 269`",
        re.compile(r"(?<![\d.])(?P<year>\d{4})\s*,\s*S\.\s*\d"),
    ),
    (
        "acta",
        "the Acta Eruditorum with its year: `Acta Eruditorum 1713 Jan.`, `1686.03`",
        re.compile(
            r"\bA[ck]ta\s+erud\w*\.?,?\s+(?:Supp\w*\.?\s*\d+\s*)?\(?(?P<year>\d{4})",
            re.IGNORECASE,
        ),
    ),
    (
        "monathlicher-auszug",
        "the Monathlicher Auszug with its year: `Monathlicher Auszug 1700 Jan.`",
        re.compile(r"\bMonathliche[rn]?\s+Auszug\w*,?\s+(?P<year>\d{4})"),
    ),
)

# An entry of ``drucke`` opens with a dash after a space (or at the start):
# `-E2: Turnbull, …`, ` -Leibniz: …`; a dash inside `S.54-56` opens nothing.
_ENTRY_SPLIT = re.compile(r"(?:^|\s)-(?=[^\s\d])")
_AUFL_YEAR = re.compile(r"Aufl\.\s*(?:[^()|]*?\()?(?P<year>\d{4})\)?")
_LAA_ANY = re.compile(r"\bL?AA\s+[IVX]+\s*,\s*\d+")
_FIRST_WORD = re.compile(r"[^\W\d_][\w.'’]*", re.UNICODE)
EARLIEST_YEAR = 1600  # a year before this is not read as a print's

# Which Academy holds each series and which channel entries of the licence
# registry govern its text, as `legal.LICENCES` records them (the entry
# `edition-gwlb`'s ask: "the Göttingen series (I, III, VII: … Hanover; II, VI:
# in Münster)"; the Potsdam Arbeitsstelle: Reihe IV and VIII).
SERIES_HOME: dict[int, str] = {
    1: "Göttingen",
    2: "Göttingen",
    3: "Göttingen",
    4: "Potsdam",
    6: "Göttingen",
    7: "Göttingen",
    8: "Potsdam",
}
SERIES_CHANNELS: dict[int, tuple[str, ...]] = {
    1: ("edition-gwlb",),
    2: ("edition-muenster",),
    3: (),
    4: ("edition-potsdam",),
    6: ("edition-muenster",),
    7: (),
    8: ("reihe-viii-tei",),
}


@dataclass(frozen=True, slots=True)
class Print:
    """One ``drucke`` entry a pattern read."""

    year: int
    pattern: str
    text: str


@dataclass(slots=True)
class Drucke:
    """``drucke`` cut into entries, each read or not."""

    entries: list[str] = field(default_factory=list)
    prints: list[Print] = field(default_factory=list)  # one per read entry
    unread: list[str] = field(default_factory=list)
    hits: Counter = field(default_factory=Counter)  # pattern → entries it matched

    @property
    def all_read(self) -> bool:
        return not self.unread

    def earliest(self) -> Print | None:
        return min(self.prints, key=lambda p: p.year, default=None)


def split_entries(text: str | None) -> list[str]:
    """The entries of one ``drucke`` cell, stripped, empties dropped."""
    s = " ".join(str(text or "").split())
    return [e.strip(" ;") for e in _ENTRY_SPLIT.split(s) if e.strip(" ;.")]


def read_drucke(text: str | None, today: date) -> Drucke:
    """Read every entry with :data:`PATTERNS`; an entry's year is the earliest
    plausible year (1600 to the year of ``today``) any pattern finds in it, its
    pattern the first in :data:`PATTERNS` that found that year."""
    out = Drucke(entries=split_entries(text))
    for entry in out.entries:
        found: list[tuple[int, int, str]] = []
        for order, (key, _, rx) in enumerate(PATTERNS):
            years = [int(m.group("year")) for m in rx.finditer(entry)]
            years = [y for y in years if EARLIEST_YEAR <= y <= today.year]
            if years:
                out.hits[key] += 1
                found.append((min(years), order, key))
        if found:
            year, _, key = min(found)  # the earliest year; on a tie, the first pattern
            out.prints.append(Print(year, key, entry))
        else:
            out.unread.append(entry)
    return out


def unread_opening(entry: str) -> str:
    """The first word of an unread entry (its short title, mostly)."""
    m = _FIRST_WORD.search(entry)
    return m.group(0).rstrip(".:,;") if m else entry[:12]


@dataclass(slots=True)
class FirstPrint:
    """One record, classified."""

    record_id: str
    cls: str
    reason: str = ""
    series: int | None = None
    volume: legal.Volume | None = None
    earliest: Print | None = None
    drucke: Drucke = field(default_factory=Drucke)


def _volume_value(raw: object) -> int | str:
    s = str(raw).strip()
    return int(s) if s.isdigit() else s


def _vol_label(series: int, volume: object) -> str:
    return f"{_ROMAN.get(series, str(series))},{volume}"


def resolve_volume(
    series: int,
    volume: object,
    aufl_year: int | None,
    today: date,
    registry: tuple[legal.Volume, ...] = legal.REGISTRY,
) -> tuple[legal.Volume | None, str]:
    """The registry entry of one reference, or ``None`` and the reason."""
    vol = _volume_value(volume)
    label = _vol_label(series, vol)
    entries = [v for v in registry if v.series == series and str(v.volume) == str(vol)]
    if not entries:
        return None, "volume not in the §70 registry"
    if len(entries) > 1:
        match = [v for v in entries if aufl_year and v.first_publication_year == aufl_year]
        if len(match) == 1:
            return match[0], ""
        years = ", ".join(str(v.first_publication_year) for v in entries)
        named = f"Aufl. ({aufl_year})" if aufl_year else "no Aufl."
        return None, f"{label}: the registry lists editions {years}; the record names {named}"
    entry = entries[0]
    if (
        aufl_year
        and aufl_year != entry.first_publication_year
        and date(aufl_year + legal.FREE_AFTER_YEARS, 1, 1) > today
    ):
        return None, "the record names an Auflage year the registry does not list"
    return entry, ""


def classify_record(
    record_id: str,
    metadata: Mapping[str, object],
    aa_refs: Iterable[Mapping[str, object]],
    today: date,
    registry: tuple[legal.Volume, ...] = legal.REGISTRY,
) -> FirstPrint:
    """Classify one record (the module docstring has the rules)."""
    drucke = read_drucke(str(metadata.get("drucke") or ""), today)
    refs = [r for r in aa_refs if (r.get("source") or "aa_column") == "aa_column"]
    with_volume = [r for r in refs if r.get("volume") not in (None, "")]
    if not with_volume:
        series = next((int(r["series"]) for r in refs if r.get("series") is not None), None)
        if any(_LAA_ANY.search(e) for e in drucke.entries):
            return FirstPrint(
                record_id,
                "e",
                "no Academy reference, but drucke names an Academy print",
                series=series,
                drucke=drucke,
            )
        return FirstPrint(record_id, "d", series=series, drucke=drucke)

    m = _AUFL_YEAR.search(str(metadata.get("aa") or ""))
    aufl_year = int(m.group("year")) if m else None
    resolved: list[legal.Volume] = []
    for r in with_volume:
        vol, why = resolve_volume(int(r["series"]), r["volume"], aufl_year, today, registry)
        if vol is None:
            return FirstPrint(record_id, "e", why, series=int(r["series"]), drucke=drucke)
        resolved.append(vol)
    if len({v.is_expired(today) for v in resolved}) > 1:
        return FirstPrint(
            record_id,
            "e",
            "several Academy volumes, free and not free",
            series=resolved[0].series,
            drucke=drucke,
        )
    volume = min(resolved, key=lambda v: v.first_publication_year)
    base = dict(series=volume.series, volume=volume, drucke=drucke)
    if volume.is_expired(today):
        return FirstPrint(record_id, "a", **base)
    older = [p for p in drucke.prints if p.year < volume.first_publication_year]
    if older:
        return FirstPrint(record_id, "b", earliest=min(older, key=lambda p: p.year), **base)
    if not drucke.entries:
        return FirstPrint(record_id, "c", "drucke empty", **base)
    if drucke.all_read:
        return FirstPrint(
            record_id,
            "c",
            "every print named is of the volume's year or later",
            earliest=drucke.earliest(),
            **base,
        )
    return FirstPrint(
        record_id,
        "e",
        "drucke not fully read and no older print recognised",
        earliest=drucke.earliest(),
        **base,
    )


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Census:
    today: date
    store: str
    records: list[FirstPrint]
    works_of: dict[str, list[str]]  # record → works (the crosswalk)
    pages_of: dict[str, int]  # work → pages
    lines_of: dict[str, int]  # work → lines with text

    def by_class(self) -> dict[str, list[FirstPrint]]:
        out: dict[str, list[FirstPrint]] = {k: [] for k in CLASSES}
        for r in self.records:
            out[r.cls].append(r)
        return out

    def works(self, recs: Iterable[FirstPrint]) -> set[str]:
        return {w for r in recs for w in self.works_of.get(r.record_id, ())}

    def pages_lines(self, recs: Iterable[FirstPrint]) -> tuple[int, int, int]:
        """``(works, pages, lines)`` of the works linked to these records,
        each work once."""
        ws = self.works(recs)
        return (
            len(ws),
            sum(self.pages_of.get(w, 0) for w in ws),
            sum(self.lines_of.get(w, 0) for w in ws),
        )


def census(conn: sqlite3.Connection, today: date, store: str = "") -> Census:
    """Classify every record and gather the crosswalk's pages and lines."""
    records = []
    for rid, meta, refs in conn.execute(
        "SELECT record_id, metadata, aa_refs FROM katalog_records ORDER BY record_id"
    ):
        records.append(
            classify_record(str(rid), json.loads(meta or "{}"), json.loads(refs or "[]"), today)
        )
    works_of: dict[str, list[str]] = defaultdict(list)
    for rid, wid in conn.execute("SELECT katalog_record_id, work_id FROM crosswalk"):
        works_of[str(rid)].append(str(wid))
    pages_of = {
        str(w): n for w, n in conn.execute("SELECT work_id, COUNT(*) FROM pages GROUP BY work_id")
    }
    lines_of = {
        str(w): n
        for w, n in conn.execute(
            "SELECT p.work_id, COUNT(DISTINCT l.line_id) FROM lines l "
            "JOIN pages p ON p.page_id = l.page_id "
            "WHERE l.text IS NOT NULL AND TRIM(l.text) <> '' GROUP BY p.work_id"
        )
    }
    return Census(today, store, records, dict(works_of), pages_of, lines_of)


def candidate_pages(conn: sqlite3.Connection, cen: Census) -> list[dict[str, str]]:
    """One row per page of a work linked to a class-c record."""
    by_work: dict[str, list[FirstPrint]] = defaultdict(list)
    for r in cen.by_class()["c"]:
        for w in cen.works_of.get(r.record_id, ()):
            by_work[w].append(r)
    rows = []
    for w in sorted(by_work):
        recs = by_work[w]
        free = min(r.volume.free_from for r in recs if r.volume)
        for (pid,) in conn.execute(
            "SELECT page_id FROM pages WHERE work_id = ? ORDER BY seq", (w,)
        ):
            rows.append(
                {
                    "page_id": pid,
                    "work_id": w,
                    "record_ids": ";".join(sorted(r.record_id for r in recs)),
                    "volumes": ";".join(sorted({r.volume.label for r in recs if r.volume})),
                    "free_from": free.isoformat(),
                }
            )
    return rows


CSV_COLUMNS = ("page_id", "work_id", "record_ids", "volumes", "free_from")


def write_candidates_csv(rows: list[dict[str, str]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #

EXAMPLE_CHARS = 90
UNREAD_OPENINGS = 15


def _n(x: int) -> str:
    return f"{x:,}"


def _short(text: str) -> str:
    text = text.replace("|", "/")
    return text if len(text) <= EXAMPLE_CHARS else text[: EXAMPLE_CHARS - 1] + "…"


def pattern_rows(cen: Census) -> list[dict[str, object]]:
    """Per pattern: entries it matched, records, the class-b records it
    decided, one example."""
    rows = []
    for key, what, _ in PATTERNS:
        entries = sum(r.drucke.hits[key] for r in cen.records)
        recs = sum(1 for r in cen.records if r.drucke.hits[key])
        decided = sum(1 for r in cen.records if r.cls == "b" and r.earliest.pattern == key)
        example = next(
            (p.text for r in cen.records for p in r.drucke.prints if p.pattern == key), ""
        )
        rows.append(
            {
                "key": key,
                "what": what,
                "entries": entries,
                "records": recs,
                "decided": decided,
                "example": example,
            }
        )
    return rows


def render_report(cen: Census, csv_path: str | None = None) -> str:
    by = cen.by_class()
    n_entries = sum(len(r.drucke.entries) for r in cen.records)
    n_read = sum(len(r.drucke.prints) for r in cen.records)
    n_with = sum(1 for r in cen.records if r.drucke.entries)
    out: list[str] = []
    out.append("# The pieces whose first print is recent (Phase F71)")
    out.append("")
    out.append(
        f"_Written by `leibniz legal first-prints` on {cen.today.isoformat()} from the store "
        f"`{cen.store}`, opened read-only. It counts; it decides nothing and takes no position "
        "on the law._"
    )
    out.append("")
    out.append(
        'The rule is the registry\'s own (`src/leibniz/legal.py`, "The legal rule"): a volume '
        "published in year Y is free from 1 January of Y+26. Each record's Academy volume is "
        "read from its `Akademie Ausgabe` cell (`aa_refs`, source `aa_column`; the `Bezüge` "
        "references are other witnesses and are not used), the edition from its `Aufl.` year "
        "where the registry lists several. Pages and lines are those of the GWLB works the "
        "crosswalk links to the records (whole works: the crosswalk's `page_range` is not "
        "used); a line is a line position with text in any reading run. A work linked to "
        "records of several classes counts in each."
    )
    out.append("")
    out.append("## Per class")
    out.append("")
    out.append("| class | what | records | works | pages | lines |")
    out.append("| --- | --- | ---: | ---: | ---: | ---: |")
    for k, what in CLASSES.items():
        w, p, li = cen.pages_lines(by[k])
        out.append(f"| ({k}) | {what} | {_n(len(by[k]))} | {_n(w)} | {_n(p)} | {_n(li)} |")
    w, p, li = cen.pages_lines(cen.records)
    out.append(f"| all | every record | {_n(len(cen.records))} | {_n(w)} | {_n(p)} | {_n(li)} |")
    out.append("")

    out.append("## Per series")
    out.append("")
    out.append("| series | class | records | works | pages | lines |")
    out.append("| --- | --- | ---: | ---: | ---: | ---: |")
    groups: dict[tuple[int, str], list[FirstPrint]] = defaultdict(list)
    for r in cen.records:
        groups[(r.series if r.series is not None else 0, r.cls)].append(r)
    for (s, k), recs in sorted(groups.items()):
        name = _ROMAN.get(s, "none") if s else "none"
        w, p, li = cen.pages_lines(recs)
        out.append(f"| {name} | ({k}) | {_n(len(recs))} | {_n(w)} | {_n(p)} | {_n(li)} |")
    out.append("")

    out.append("## The candidates per volume (class c)")
    out.append("")
    out.append(
        "| volume | published | the 25 years end | free from | records | works | pages | lines |"
    )
    out.append("| --- | ---: | --- | --- | ---: | ---: | ---: | ---: |")
    per_vol: dict[legal.Volume, list[FirstPrint]] = defaultdict(list)
    for r in by["c"]:
        per_vol[r.volume].append(r)
    for v in sorted(per_vol, key=lambda v: (v.free_from, v.series, str(v.volume))):
        w, p, li = cen.pages_lines(per_vol[v])
        end = v.free_from - timedelta(days=1)
        out.append(
            f"| {v.label} | {v.first_publication_year} | {end.isoformat()} | "
            f"{v.free_from.isoformat()} | {_n(len(per_vol[v]))} | {_n(w)} | {_n(p)} | {_n(li)} |"
        )
    if not per_vol:
        out.append("| — | | | | 0 | 0 | 0 | 0 |")
    w, p, li = cen.pages_lines(by["c"])
    out.append("")
    out.append(
        f"Distinct over all candidates: {_n(w)} works, {_n(p)} pages, {_n(li)} lines."
        + (f" Their page ids: `{csv_path}`." if csv_path else "")
    )
    out.append("")

    out.append("## Class (e): the reasons")
    out.append("")
    out.append("| reason | records |")
    out.append("| --- | ---: |")
    reasons = Counter(
        re.sub(r"^[IVX]+,\S+: ", "", r.reason) if "editions" in r.reason else r.reason
        for r in by["e"]
    )
    for reason, n in reasons.most_common():
        out.append(f"| {_short(reason)} | {_n(n)} |")
    out.append("")

    out.append("## How `drucke` was read")
    out.append("")
    out.append(
        f"{_n(n_with)} records have a `drucke` field; it was cut into {_n(n_entries)} entries "
        f"at a dash that opens one, of which {_n(n_read)} were read (a pattern found a year "
        f"from {EARLIEST_YEAR} to {cen.today.year} in them) and {_n(n_entries - n_read)} not. "
        "An entry's year is the earliest any pattern found in it; one entry can match "
        "more than one pattern, so the column `entries` overlaps. A record is class (b) only "
        "through a read entry older than its volume; with any unread entry and no older one "
        "it is class (e), never (b) or (c)."
    )
    out.append("")
    out.append("| pattern | reads | entries | records | decided (b) | example |")
    out.append("| --- | --- | ---: | ---: | ---: | --- |")
    for row in pattern_rows(cen):
        out.append(
            f"| `{row['key']}` | {row['what']} | {_n(row['entries'])} | {_n(row['records'])} | "
            f"{_n(row['decided'])} | {_short(str(row['example']))} |"
        )
    out.append("")
    openings = Counter(unread_opening(e) for r in cen.records for e in r.drucke.unread)
    out.append(
        f"The entries no pattern read, by their first word (the {UNREAD_OPENINGS} commonest "
        f"of {_n(len(openings))}):"
    )
    out.append("")
    out.append("| first word | entries |")
    out.append("| --- | ---: |")
    for word, n in openings.most_common(UNREAD_OPENINGS):
        out.append(f"| {_short(word)} | {_n(n)} |")
    out.append("")

    out.append("## The channel licence of each series, as the registry has it")
    out.append("")
    out.append("| series | edition | registry entry | licence (seen) | asked |")
    out.append("| --- | --- | --- | --- | --- |")
    for s in sorted(SERIES_HOME):
        keys = SERIES_CHANNELS[s]
        asked = legal.artifact("edition-gwlb").asked if SERIES_HOME[s] == "Göttingen" else ""
        if not keys:
            out.append(f"| {_ROMAN[s]} | {SERIES_HOME[s]} | none | — | {asked or '—'} |")
        for key in keys:
            a = legal.artifact(key)
            t = a.current or a.obtained
            out.append(
                f"| {_ROMAN[s]} | {SERIES_HOME[s]} | `{key}` | {t.licence} "
                f"({t.seen.isoformat()}) | {a.asked or asked or '—'} |"
            )
    out.append("")
    return "\n".join(out)


def summary_lines(cen: Census) -> list[str]:
    """What the command prints on the terminal."""
    by = cen.by_class()
    lines = [
        f"records {len(cen.records):,} on {cen.today.isoformat()}: "
        + "  ".join(f"({k}) {len(by[k]):,}" for k in CLASSES)
    ]
    for k in CLASSES:
        w, p, li = cen.pages_lines(by[k])
        lines.append(f"  ({k}) works {w:,}  pages {p:,}  lines {li:,}")
    lines.append(
        "drucke patterns: "
        + "  ".join(f"{r['key']} {r['entries']:,}" for r in pattern_rows(cen))
        + f"  unread {sum(len(r.drucke.unread) for r in cen.records):,}"
    )
    return lines


__all__ = [
    "CLASSES",
    "CSV_COLUMNS",
    "PATTERNS",
    "Census",
    "FirstPrint",
    "candidate_pages",
    "census",
    "classify_record",
    "read_drucke",
    "render_report",
    "split_entries",
    "summary_lines",
    "write_candidates_csv",
]
