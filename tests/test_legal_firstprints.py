"""Phase F71: `leibniz legal first-prints` on the fixture store."""

from __future__ import annotations

import csv
import hashlib
from datetime import date
from pathlib import Path

import pytest
from tests.conftest import W2
from typer.testing import CliRunner

from leibniz import db
from leibniz import legal_firstprints as F
from leibniz.catalog import arbeitskatalog as A
from leibniz.cli import app

runner = CliRunner()
DAY = date(2026, 12, 4)
FIXTURE = Path(__file__).parent / "fixtures" / "arbeitskatalog"


def _ref(series: int, volume: object, piece: str = "1", source: str = "aa_column") -> dict:
    return {"series": series, "volume": volume, "piece": piece, "source": source}


def _cls(drucke: str = "", refs: list[dict] | None = None, aa: str = "", today: date = DAY):
    meta = {"drucke": drucke, "aa": aa}
    return F.classify_record("r", meta, refs if refs is not None else [_ref(1, 17)], today)


# ---- drucke ---------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "year", "pattern"),
    [
        ("LAA III,1 (1976) N.89.2.", 1976, "laa"),
        ("Turnbull, Corresp. of Newton 2 (1960), S.57-64.", 1960, "paren-year-page"),
        ("Roenick 1 (1749) S.467.", 1749, "paren-year-page"),
        ("Klopp, Werke, 10, 1877, S.54-56.", 1877, "year-comma-page"),
        ("Couturat, Opuscules, 1903,S.214-215.", 1903, "year-comma-page"),
        ("Acta Eruditorum, 1686.03, 161-163", 1686, "acta"),
        ("Akta erud. Supp. 7 (1721) S.500-514 (lat.).", 1721, "paren-year-page"),
        ("Monathlicher Auszug 1700 Jan. IV S.38-42", 1700, "monathlicher-auszug"),
    ],
)
def test_each_pattern_reads_its_year(text: str, year: int, pattern: str) -> None:
    d = F.read_drucke(text, DAY)
    assert [(p.year, p.pattern) for p in d.prints] == [(year, pattern)]
    assert d.all_read


def test_entries_are_cut_at_an_opening_dash_only() -> None:
    text = "-E2: Turnbull, Newton 2 (1960), S.57-64. -E3: LAA III,1 (1976) N.89.2. -Erdmann S.705"
    assert F.split_entries(text) == [
        "E2: Turnbull, Newton 2 (1960), S.57-64.",
        "E3: LAA III,1 (1976) N.89.2.",
        "Erdmann S.705",
    ]
    d = F.read_drucke(text, DAY)
    assert [p.year for p in d.prints] == [1960, 1976]
    assert d.unread == ["Erdmann S.705"]
    assert d.earliest().year == 1960


def test_a_year_outside_the_plausible_range_is_not_read() -> None:
    assert not F.read_drucke("Foo, 1234, S.5", DAY).prints
    assert not F.read_drucke("Foo, 2031, S.5", DAY).prints  # after the day of the count


def test_bare_name_and_year_stays_unread() -> None:
    d = F.read_drucke("-Hersing 1956. -Horn 1962.", DAY)
    assert not d.prints and len(d.unread) == 2


# ---- the classes ------------------------------------------------------------ #


def test_free_volume_is_a_whatever_drucke_says() -> None:
    fp = _cls("Erdmann S.705", [_ref(6, 4)])
    assert fp.cls == "a" and fp.volume.label == "VI,4"


def test_young_volume_with_an_older_print_is_b() -> None:
    fp = _cls("Klopp, Werke, 10, 1877, S.54-56. -Erdmann S.705")
    assert fp.cls == "b"
    assert fp.earliest.year == 1877 and fp.earliest.pattern == "year-comma-page"


def test_young_volume_without_drucke_is_a_candidate() -> None:
    fp = _cls("")
    assert (fp.cls, fp.reason) == ("c", "drucke empty")
    assert fp.volume.free_from == date(2027, 1, 1)


def test_young_volume_whose_prints_are_all_younger_is_a_candidate() -> None:
    fp = _cls("Leibniz: Journal articles, Hrsg. R. Arthur, Oxford 2023, S. 56-60 (engl.)")
    assert fp.cls == "c" and fp.earliest.year == 2023


def test_an_unread_entry_never_makes_b_or_c() -> None:
    fp = _cls("Erdmann S.705-712.")
    assert fp.cls == "e" and "not fully read" in fp.reason
    fp = _cls("Hersing 1956. -Oxford 2023, S. 5")
    assert fp.cls == "e"


def test_the_day_of_the_count_moves_a_volume_to_free() -> None:
    assert _cls("", today=date(2026, 12, 31)).cls == "c"
    assert _cls("", today=date(2027, 1, 1)).cls == "a"


def test_series_alone_or_nothing_is_d() -> None:
    assert _cls("", [_ref(6, None)]).cls == "d"
    assert _cls("Gerland, Schriften, 1906, S. 216f.", []).cls == "d"


def test_an_academy_print_without_a_reference_is_e() -> None:
    fp = _cls("LAA I,17 (2001) N.5", [])
    assert fp.cls == "e" and "Academy print" in fp.reason


def test_bezuege_references_are_not_the_carrying_volume() -> None:
    assert _cls("", [_ref(1, 17, source="bezuege")]).cls == "d"


def test_volume_not_in_the_registry_is_e() -> None:
    for ref in (_ref(1, 26), _ref(8, 3), _ref(5, 4700)):
        fp = _cls("", [ref])
        assert fp.cls == "e" and fp.reason == "volume not in the §70 registry"


def test_several_editions_need_the_aufl_year() -> None:
    fp = _cls("", [_ref(2, 1)])
    assert fp.cls == "e" and "editions 1926, 2006" in fp.reason
    fp = _cls("", [_ref(2, 1)], aa="2 | 1.130 / a Teildr. Aufl. 2 (2006)")
    assert fp.cls == "c" and fp.volume.label == "II,1 (2006)"
    fp = _cls("LAA II,1 (1926) N.5.", [_ref(2, 1)], aa="2 | 1.130 Aufl. 2 (2006)")
    assert fp.cls == "b" and fp.earliest.pattern == "laa"
    fp = _cls("", [_ref(2, 1)], aa="2 | 1.130 Aufl. 1926")
    assert fp.cls == "a"


def test_a_young_aufl_the_registry_does_not_list_is_e() -> None:
    fp = _cls("", [_ref(3, 1)], aa="3 | 1.089 Aufl. 2 (2010)")
    assert fp.cls == "e" and "Auflage" in fp.reason
    assert _cls("", [_ref(3, 1)], aa="3 | 1.089 Aufl. 2 (1988)").cls == "a"


def test_string_volumes_of_the_fixture_store_resolve() -> None:
    assert _cls("", [{"series": 6, "volume": "4", "piece": "109"}]).cls == "a"


# ---- the command on the fixture store --------------------------------------- #


@pytest.fixture
def fp_store(store_path: Path) -> Path:
    conn = db.connect(store_path)
    for rec in A.records_from_export(A.read_export(FIXTURE)):
        db.upsert_katalog_record(conn, rec)
    db.upsert_crosswalk(conn, db.CrosswalkMatch("22250", W2, "gwlb_link", 1.0))  # I,17 N.155
    conn.commit()
    conn.close()
    return store_path


def test_census_on_the_fixture_export(fp_store: Path) -> None:
    conn = db.connect(fp_store)
    try:
        cen = F.census(conn, DAY, store="fixture")
        rows = F.candidate_pages(conn, cen)
    finally:
        conn.close()
    by = {r.record_id: r for r in cen.records}
    assert by["24633"].cls == "b"  # I,17 N.403, Klopp 1877
    assert by["22250"].cls == "c"  # I,17 N.155, drucke empty
    assert by["4140"].cls == "a"  # I,4 (1950)
    assert by["33"].cls == "e"  # II,1 with an Aufl. year the registry does not list
    assert by["39739"].cls == "e"  # VIII,3: not in the registry
    assert by["70639"].cls == "d"  # REIHE 9 is no series
    assert cen.pages_lines(cen.by_class()["c"]) == (1, 1, 2)
    assert [r["page_id"] for r in rows] == [f"{W2}:0001"]
    assert rows[0]["free_from"] == "2027-01-01" and rows[0]["volumes"] == "I,17"


def test_the_command_writes_report_and_csv_and_not_the_store(
    fp_store: Path, tmp_path: Path
) -> None:
    before = hashlib.sha256(fp_store.read_bytes()).hexdigest()
    out, csv_path = tmp_path / "fp.md", tmp_path / "data" / "fp.csv"
    result = runner.invoke(
        app,
        [
            "legal",
            "first-prints",
            "--db",
            str(fp_store),
            "--today",
            "2026-12-04",
            "--out",
            str(out),
            "--candidates-csv",
            str(csv_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.startswith("records 31 on 2026-12-04: (a) ")
    assert "drucke patterns: laa " in result.output and " unread " in result.output
    text = out.read_text(encoding="utf-8")
    for head in (
        "## Per class",
        "## Per series",
        "## The candidates per volume (class c)",
        "## Class (e): the reasons",
        "## How `drucke` was read",
        "## The channel licence of each series, as the registry has it",
    ):
        assert head in text
    assert "| I,17 | 2001 | 2026-12-31 | 2027-01-01 | 1 | 1 | 1 | 2 |" in text
    assert "| `year-comma-page` |" in text and "| Erdmann | 1 |" in text
    assert "| IV | Potsdam | `edition-potsdam` | CC BY-NC 4.0, stated in writing" in text
    with csv_path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert tuple(rows[0]) == F.CSV_COLUMNS and len(rows) == 1
    assert hashlib.sha256(fp_store.read_bytes()).hexdigest() == before


def test_the_command_needs_the_store(tmp_path: Path) -> None:
    result = runner.invoke(app, ["legal", "first-prints", "--db", str(tmp_path / "none.sqlite")])
    assert result.exit_code != 0 and "store not found" in result.output
