"""LT1b: the reader on the reference lines through kraken's extraction, the site's own
text end to end, order-free, the decomposition, and the small items (fixtures only)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import NEEDS_PILLOW
from typer.testing import CliRunner

from leibniz import db
from leibniz.htr import pageread as R
from leibniz.htr import pagereport as PR
from leibniz.htr import pagescore as S
from leibniz.images.twins import TwinGroup, TwinIndex

NS = "http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15"
LEFT = ["Mechanici scriptores plerique olim", "non nisi de quinque Machinis"]
RIGHT = ["Fundamentalibus agunt", "vectis axis in peritrochio"]


def _xml(lines: list[tuple[str, int, int, int, bool]], width: int = 1000) -> str:
    """``(text, x0, x1, y, with_baseline)`` per line, in document order."""
    body = ""
    for i, (text, x0, x1, y, bl) in enumerate(lines):
        base = f'<Baseline points="{x0},{y + 30} {x1},{y + 30}"/>' if bl else ""
        body += (
            f'<TextLine id="l{i}"><Coords points="{x0},{y} {x1},{y} {x1},{y + 40} {x0},{y + 40}"/>'
            f"{base}<TextEquiv><Unicode>{text}</Unicode></TextEquiv></TextLine>"
        )
    return (
        f'<PcGts xmlns="{NS}"><Page imageFilename="p.jpg" imageWidth="{width}" '
        f'imageHeight="800"><TextRegion id="r0">{body}</TextRegion></Page></PcGts>'
    )


def _jpeg() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (1000, 800), (220, 210, 190)).save(buf, format="JPEG")
    return buf.getvalue()


def _val(tmp_path: Path) -> Path:
    d = tmp_path / "val"
    d.mkdir()
    # A: one folio; B: an opening (two folios on one scan); C: not in the store
    a = [(t, 50, 450, 100 + 80 * i, True) for i, t in enumerate(LEFT + RIGHT)]
    a[3] = (a[3][0], 50, 450, 340, False)  # the last line has no baseline
    b = [(t, 50, 450, 100 + 80 * i, True) for i, t in enumerate(LEFT)]
    b += [(t, 550, 950, 100 + 80 * i, True) for i, t in enumerate(RIGHT)]
    for stem, lines in (("A_0001r", a), ("B_0002v-0003r", b), ("C_0004r", a)):
        (d / f"{stem}.xml").write_text(_xml(lines), encoding="utf-8")
        (d / f"{stem}.jpg").write_bytes(_jpeg())
    return d


def _rows() -> list[R.PageRow]:
    heldout = {"A_0001r": ["W:0001"], "B_0002v-0003r": ["W:0002", "W:0003"]}
    return R.philiumm_rows(["A_0001r", "B_0002v-0003r", "C_0004r"], heldout)


# --------------------------------------------------------------------------- #
# Item 1: kraken's own line extraction (the cutter replaced; kraken is not here)
# --------------------------------------------------------------------------- #


@NEEDS_PILLOW
def test_cut_page_lines_through_the_kraken_extraction_keeps_ids_paired(tmp_path: Path) -> None:
    d = _val(tmp_path)
    seen: list[tuple[str, int]] = []

    def fake(im, line):
        seen.append((line.text, len(line.baseline)))
        return None if line.text == RIGHT[0] else b"png"

    out = tmp_path / "lines"
    n = S.cut_page_lines(d, out, stems=["A_0001r"], extract="kraken", crop=fake)
    # 4 lines with text; the one without a baseline is not cut; one is refused by kraken
    assert n == 2 and all(bl > 0 for _, bl in seen) and len(seen) == 3
    assert (out / "A_0001r__000.png").exists() and (out / "A_0001r__001.gt.txt").exists()
    assert not (out / "A_0001r__002.png").exists() and not (out / "A_0001r__003.png").exists()
    with pytest.raises(ValueError):
        S.cut_page_lines(d, out, extract="masked")


@NEEDS_PILLOW
def test_page_lines_cli_names_the_extraction(tmp_path: Path, monkeypatch) -> None:
    from leibniz.htr.cli import app

    d = _val(tmp_path)
    monkeypatch.setattr(S, "kraken_crop", lambda im, line: b"png")
    out = tmp_path / "cut"
    res = CliRunner().invoke(app, ["page-lines", "--val-pages", str(d), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "extraction" in res.output and (out / "B_0002v-0003r__003.png").exists()
    bad = CliRunner().invoke(app, ["page-lines", "--val-pages", str(d), "--extract", "x"])
    assert bad.exit_code != 0


# --------------------------------------------------------------------------- #
# Item 5: a line dump in the readings folder is skipped
# --------------------------------------------------------------------------- #


def test_is_readings_file_tells_readings_from_a_line_dump(tmp_path: Path) -> None:
    rd = tmp_path / "m.jsonl"
    rd.write_text(json.dumps({"page_id": "philiumm:A", "column": "whole"}) + "\n")
    dump = tmp_path / "kraken-val-lines.jsonl"
    dump.write_text("\n" + json.dumps({"line_id": "line:A__000", "hyp": "x"}) + "\n")
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    assert R.is_readings_file(rd)
    assert not R.is_readings_file(dump) and not R.is_readings_file(empty)
    assert not R.is_readings_file(tmp_path / "absent.jsonl")


# --------------------------------------------------------------------------- #
# Item 2: the site's text, joined as the Text block joins it
# --------------------------------------------------------------------------- #


def _store(path: Path) -> None:
    conn = db.init_db(path)
    db.upsert_work(conn, db.Work("W", "LeibnizHandschriften", shelfmarks=["LH 1"]))
    seg = db.start_run(conn, "segment", model="seg")
    rec = db.start_run(conn, "recognize", model="htr@v1")
    texts = {
        1: [("Mechanici scriptores\nplerique olim", 100), ("  ", 180), (LEFT[1], 260)],
        2: [(t, 100 + 80 * i) for i, t in enumerate(LEFT)],
        3: [(t, 100 + 80 * i) for i, t in enumerate(RIGHT)],
    }
    for seq, lab in ((1, "1r"), (2, "2v"), (3, "3r")):
        pid = f"W:{seq:04d}"
        db.upsert_page(conn, db.Page(work_id="W", seq=seq, label=lab, status="recognized"))
        for k, (text, y) in enumerate(texts[seq]):
            poly = [[50, y], [450, y], [450, y + 40], [50, y + 40]]
            db.insert_line(
                conn, db.Line(page_id=pid, line_seq=k, run_id=seg, polygon=poly, status="machine")
            )
            db.set_line_recognition(conn, pid, k, text=text, conf=0.9, model="h", run_id=rec)
    conn.commit()
    conn.close()


def test_text_block_lines_mirrors_the_viewer() -> None:
    lines = [
        SimpleNamespace(text=" a\r\n b "),
        SimpleNamespace(text="  "),
        SimpleNamespace(text=None),
    ]
    assert S.text_block_lines(lines) == ["a b"]


def test_site_scan_lines_joins_pages_names_the_absent_and_gives_a_fold_once(
    tmp_path: Path,
) -> None:
    store = tmp_path / "inv.sqlite"
    _store(store)
    heldout = {"A": ["W:0001"], "B": ["W:0002", "W:0003"], "C": [], "D": ["W:0099"]}
    conn = db.connect(store)
    try:
        scans, absent = S.site_scan_lines(conn, heldout, ["A", "B", "C", "D"])
        assert absent == ["C", "D"]
        assert scans["A"].lines == ["Mechanici scriptores plerique olim", LEFT[1]]
        assert scans["B"].lines == LEFT + RIGHT and scans["B"].join.startswith("two canvases")
        fold = TwinGroup(
            "W", "fold", ["W:0002", "W:0003"], ["2v", "3r"], 1000, 800, primary="W:0003"
        )
        scans, _ = S.site_scan_lines(conn, heldout, ["B"], twins=TwinIndex([fold]))
        assert scans["B"].lines == RIGHT and "fold" in scans["B"].join
        spread = TwinGroup(
            "W", "spread", ["W:0001", "W:0002"], ["1r", "2v"], 1000, 800,
            fold_x=500, left="W:0002", right="W:0001",
        )  # fmt: skip
        both = {"A": ["W:0001"]}
        scans, _ = S.site_scan_lines(conn, both, ["A"], twins=TwinIndex([spread]))
        assert scans["A"].lines == []  # its lines lie on the left half: the verso's
        assert scans["A"].join == "one page (spread)"
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Items 3 and 4: order-free, the line counts, the decomposition
# --------------------------------------------------------------------------- #


def test_best_matches_and_line_counts_are_order_free() -> None:
    ref = ["alpha beta gamma", "delta epsilon", "zeta eta theta"]
    hyp = ["zeta eta thета", "alpha beta gamma", "qqqqqqqqqqqq"]
    assert S.best_matches(ref, hyp) == [1, None, 0]
    c = S.line_counts(ref, hyp)
    assert c == {"ref_lines": 3, "hyp_lines": 3, "ref_only": 1, "hyp_only": 1}


def test_order_agreement_counts_concordant_and_discordant_pairs() -> None:
    seg = ["one two three", "four five six", "seven eight nine"]
    same = S.order_agreement(seg, seg)
    assert same["concordant"] == 3 and same["discordant"] == 0 and same["tau"] == 1.0
    swapped = S.order_agreement([seg[2], seg[0], seg[1], "zzzz"], seg)
    assert swapped["matched"] == 3 and swapped["concordant"] == 1 and swapped["discordant"] == 2
    assert swapped["tau"] == pytest.approx(-1 / 3)
    assert S.order_agreement([], seg)["tau"] is None


def test_pool_order_per_model_from_the_readings() -> None:
    seg = ["one two three", "four five six", "seven eight nine"]
    lines = {
        "L1": [
            SimpleNamespace(page_id="P1", line_id=f"P1:{i:03d}", v1_text=t)
            for i, t in enumerate(seg)
        ]
    }
    letters = [SimpleNamespace(letter_id="L1", page_ids=["P1"])]
    rd = {
        "m": {("P1", "whole"): {"status": "ok", "text": "\n".join([seg[1], seg[0], seg[2]])}},
        "n": {("P1", "whole"): {"status": "empty", "text": ""}},
    }
    rows = S.pool_order(letters, lines, {}, rd, reader="k3-trocr")
    m = next(r for r in rows if r["model"] == "page:m")
    assert m["pages"] == 1 and m["concordant"] == 2 and m["discordant"] == 1
    assert m["concordant_share"] == pytest.approx(2 / 3) and m["pages_all_in_order"] == 0
    n = next(r for r in rows if r["model"] == "page:n")
    assert n["pages"] == 0 and n["concordant_share"] is None


def test_score_end_to_end_separates_order_from_extraction(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    d = _val(tmp_path)
    refs, missing = S.scan_refs(_rows(), d)
    assert len(refs) == 3 and not missing  # one ref per scan: the opening is whole
    b = refs[("philiumm:B_0002v-0003r", "whole")]
    assert b.lines == LEFT + RIGHT
    site = {
        "A_0001r": S.SiteScan("A_0001r", ["W:0001"], LEFT + RIGHT, "one page"),
        # the site's order differs from the reference's; one extra line the reference lacks
        "B_0002v-0003r": S.SiteScan(
            "B_0002v-0003r", ["W:0002", "W:0003"], RIGHT + LEFT + ["Signatur LH 1"], "two"
        ),
    }
    hyps = {
        S.line_file_stem(r.stem, i): t
        for r in refs.values()
        for i, t in zip(r.indices, r.lines, strict=True)
    }
    e2e = S.score_end_to_end(refs, site, absent=["C_0004r"], kraken_hyps=hyps)
    assert e2e["scans"] == 3 and e2e["held"] == 2 and e2e["not_held"] == ["C_0004r"]
    agg = e2e["aggregate"]
    cer = {k: agg[k]["philiumm"]["charged"]["cer"] for k in e2e["readers"]}
    assert cer[S.REF_LINES] == 0.0 and cer[S.SITE_FREE] == 0.0  # every line found, in any order
    assert cer[S.SITE_ORDER] > 0.0  # the order costs, under the page CER
    assert agg[S.SITE_ORDER]["philiumm"]["charged"]["pages"] == 2
    assert e2e["reference_lines_all"]["aggregate"]["philiumm"]["charged"]["pages"] == 3
    assert e2e["lines"]["store_only"] == 1 and e2e["lines"]["ref_only"] == 0
    page_b = next(p for p in e2e["pages"] if p["scan"] == "B_0002v-0003r")
    assert page_b["cer_free"] == 0.0 and page_b["cer_site"] > 0 and page_b["store_only"] == 1
    # rendered: the three rows, the differences, the absent scan named
    md = PR.render({"philiumm": {"end_to_end": e2e, "aggregate": {}}, "pool": {}})
    assert "(3) the site, end to end, order-free | **0.0 %**" in md
    assert (
        "reading order, (2) − (3): +" in md
        and "not held, so not in rows (2) and (3): C_0004r" in md
    )
    # the same reference characters under both end-to-end rows: the numbers subtract
    free = S.order_free_page(b, site["B_0002v-0003r"].lines, model="x")
    assert free.ref_chars == S.score_page(b, "\n".join(LEFT), status="ok", model="y").ref_chars


def test_report_shows_pending_rows_without_their_inputs() -> None:
    md = PR.render({"philiumm": {"aggregate": {}}, "pool": {"models": {"m": {}}}})
    assert md.splitlines()[2].startswith("**Which number is which.** B1's 7.95 %")
    assert "| philiumm-kraken (kraken's line extraction) | pending |" in md
    assert "| (2) the site, end to end, its order | pending |" in md
    assert "| page:m | pending |" in md
    dated = PR.render({"philiumm": {}, "pool": {}, "generated": {"date": "2026-10-30T13:25:24Z"}})
    assert "Generated 2026-10-30." in dated


def test_page_score_cli_site_end_to_end_and_a_dump_in_the_readings_folder(
    tmp_path: Path,
) -> None:
    pytest.importorskip("numpy")
    from leibniz.htr.cli import app

    d = _val(tmp_path)
    plist = R.write_page_list(_rows(), tmp_path / "page-list-philiumm.csv")
    readings = tmp_path / "readings"
    readings.mkdir()
    rows = [
        {
            "page_id": r.page_id,
            "column": r.column,
            "set": "philiumm",
            "model": "m",
            "status": "ok",
            "text": "\n".join(LEFT + RIGHT),
        }
        for r in _rows()
    ]
    (readings / "m.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (readings / "kraken-val-lines.jsonl").write_text(
        json.dumps({"line_id": "line:A_0001r__000", "hyp": LEFT[0]}) + "\n"
    )
    store = tmp_path / "inv.sqlite"
    _store(store)
    heldout = tmp_path / "heldout.csv"
    heldout.write_text(
        "page_id,work_id,file,split,status\n"
        "W:0001,W,A_0001r,val,resolved\nW:0002,W,B_0002v-0003r,val,resolved\n"
        "W:0003,W,B_0002v-0003r,val,resolved\n"
    )
    scores = tmp_path / "scores.json"
    dump = tmp_path / "kraken-lines.jsonl"
    dump.write_text(
        "\n".join(
            json.dumps({"line_id": f"line:{stem}__{i:03d}", "hyp": t})
            for stem in ("A_0001r", "B_0002v-0003r", "C_0004r")
            for i, t in enumerate(LEFT + RIGHT)
        )
        + "\n"
    )
    args = ["page-score", "--set", "philiumm", "--pages", str(plist), "--readings", str(readings)]
    args += ["--val-pages", str(d), "--scores", str(scores), "--kraken-lines", str(dump)]
    args += ["--site", "--db", str(store), "--heldout", str(heldout)]
    res = CliRunner().invoke(app, args)
    assert res.exit_code == 0, res.output
    assert "skipped kraken-val-lines.jsonl" in res.output
    assert "2 of 3 scans in the store; not held: C_0004r" in res.output
    e2e = json.loads(scores.read_text())["philiumm"]["end_to_end"]
    assert e2e["held"] == 2 and e2e["aggregate"][S.REF_LINES]["philiumm"]["charged"]["cer"] == 0
    md = tmp_path / "page-llm.md"
    res = CliRunner().invoke(app, ["page-report", "--scores", str(scores), "--out", str(md)])
    assert res.exit_code == 0, res.output
    text = md.read_text()
    assert (
        "(1) kraken on the reference lines | **0.0 %**" in text
        and "| pending |" not in text.split("## The GWLB")[0]
    )
