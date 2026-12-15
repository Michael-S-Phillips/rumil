"""Attaching PDFs that are already on disk: Rumil.attach_file / attach_folder / remove_attachment and the
interfaces built on them (MCP, CLI, .bib import, the library window's upload route)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rumil.fulltext import item_fulltext

TITLE_A = "Small crater modification on Meridiani Planum and implications for erosion rates"
TITLE_B = "Erosion rates at the Mars Exploration Rover landing sites and long-term climate change"
TITLE_C = "Morphometry of small recent impact craters on Mars"


def make_pdf(lines: list[str] | None) -> bytes:
    """A minimal one-page PDF. With lines, a Helvetica text stream pypdf can extract; with None, only a drawn line
    (no text layer, like a scan)."""
    if lines:
        esc = [ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for ln in lines]
        content = ("BT /F1 11 Tf 72 720 Td 14 TL\n" + "\n".join(f"({ln}) Tj T*" for ln in esc) + "\nET").encode("latin-1")
    else:
        content = b"0 0 m 200 200 l S"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def paper_pdf(path: Path, title: str, authors: str = "M. P. Golombek, N. H. Warner, and R. Sullivan") -> Path:
    # Titles wrap across lines and break with a hyphen, as they do on a real first page.
    words = title.split()
    half = len(words) // 2
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_pdf([" ".join(words[:half]), " ".join(words[half:]), authors,
                               "Abstract. We measured the depth and rim height of craters in this region."]))
    return path


@pytest.fixture
def lib_items(svc):
    a = svc.lib.add_item({"type": "article-journal", "title": TITLE_A, "author": [{"family": "Golombek", "given": "M. P."}],
                          "issued": {"date-parts": [[2014]]}}, source="test", citekey="golombekSmallCraterModification2014")
    b = svc.lib.add_item({"type": "article-journal", "title": TITLE_B, "author": [{"family": "Golombek", "given": "M. P."}],
                          "issued": {"date-parts": [[2006]]}}, source="test", citekey="golombekErosionRatesMars2006")
    c = svc.lib.add_item({"type": "article-journal", "title": TITLE_C, "author": [{"family": "Watters", "given": "W. A."}],
                          "issued": {"date-parts": [[2015]]}}, source="test", citekey="wattersMorphometrySmallRecent2015")
    svc.lib.add_alias(c["id"], "watters2015")
    return a, b, c


def n_attachments(svc) -> int:
    return svc.lib.q1("SELECT COUNT(*) FROM attachments")[0]


def test_hand_built_pdf_has_extractable_text(tmp_path):
    from rumil.fulltext import _pdf_text
    p = paper_pdf(tmp_path / "x.pdf", TITLE_A)
    assert "Meridiani" in _pdf_text(p) and "Golombek" in _pdf_text(p)
    (tmp_path / "scan.pdf").write_bytes(make_pdf(None))
    assert _pdf_text(tmp_path / "scan.pdf").strip() == ""


# 1
def test_copy_mode_stores_under_storage_and_is_readable(svc, cfg, lib_items, tmp_path):
    src = paper_pdf(tmp_path / "dl" / "golombek.pdf", TITLE_A)
    pdfs_before = svc.lib.stats()["pdfs"]
    r = svc.attach_file("golombekSmallCraterModification2014", src)
    assert r["status"] == "attached", r
    assert r["check"]["status"] == "passed" and not r["warnings"]
    stored = Path(r["path"])
    assert stored == cfg.storage_dir / "golombekSmallCraterModification2014" / "golombekSmallCraterModification2014.pdf"
    assert stored.read_bytes() == src.read_bytes()
    a = svc.lib.attachment(r["attachment_id"])
    assert a["link_mode"] == "imported_file" and a["content_type"] == "application/pdf" and a["title"] == "Full Text PDF"
    assert a["zotero_key"] is None
    ft = item_fulltext(svc.lib, "golombekSmallCraterModification2014")
    assert ft["available"] and ft["source"][0]["from"] == "PDF text extraction" and "Meridiani" in ft["text"]
    assert svc.lib.stats()["pdfs"] == pdfs_before + 1
    hist = svc.lib.history("golombekSmallCraterModification2014")
    h = next(x for x in hist if x["action"] == "attach-file")
    assert h["detail"]["original_path"] == str(src) and h["detail"]["stored_path"] == str(stored)
    assert h["detail"]["mode"] == "copy" and len(h["detail"]["sha256"]) == 64
    det = svc.item_detail("golombekSmallCraterModification2014")
    assert det["attachments"][0]["from_zotero"] is False and det["attachments"][0]["id"] == r["attachment_id"]
    # Removing the source (an unplugged drive) doesn't matter: Rumil has its own copy.
    src.unlink()
    assert item_fulltext(svc.lib, "golombekSmallCraterModification2014")["available"]


def test_copy_mode_picks_a_free_name(svc, cfg, lib_items, tmp_path):
    folder = cfg.storage_dir / "golombekSmallCraterModification2014"
    folder.mkdir(parents=True)
    (folder / "golombekSmallCraterModification2014.pdf").write_bytes(b"%PDF-1.4 someone else's file")
    r = svc.attach_file("golombekSmallCraterModification2014", paper_pdf(tmp_path / "a.pdf", TITLE_A))
    assert r["status"] == "attached" and r["path"].endswith("golombekSmallCraterModification2014-2.pdf")


# 2
def test_link_mode_records_path_and_copies_nothing(svc, cfg, lib_items, tmp_path):
    src = paper_pdf(tmp_path / "drive" / "golombek.pdf", TITLE_A)
    r = svc.attach_file("golombekSmallCraterModification2014", src, mode="link", title="Author manuscript")
    assert r["status"] == "attached" and r["path"] == str(src)
    a = svc.lib.attachment(r["attachment_id"])
    assert a["link_mode"] == "linked_file" and a["path"] == str(src) and a["title"] == "Author manuscript"
    assert not cfg.storage_dir.exists() or not any(cfg.storage_dir.rglob("*.pdf"))


# 3
def test_missing_path_and_non_pdf_are_refused(svc, cfg, lib_items, tmp_path):
    r = svc.attach_file("golombekSmallCraterModification2014", tmp_path / "nope.pdf")
    assert r["status"] == "refused" and "No file" in r["reason"]
    fake = tmp_path / "golombek.pdf"
    fake.write_text("<html>Access denied</html>")
    r = svc.attach_file("golombekSmallCraterModification2014", fake)
    assert r["status"] == "refused" and "not a PDF" in r["reason"]
    r = svc.attach_file("golombekSmallCraterModification2014", tmp_path)
    assert r["status"] == "refused"
    assert n_attachments(svc) == 0 and not cfg.storage_dir.exists()
    assert not [h for h in svc.lib.history("golombekSmallCraterModification2014") if h["action"] == "attach-file"]


# 4
def test_wrong_paper_is_refused_unless_forced(svc, cfg, lib_items, tmp_path):
    # Same first author and most of the same words, different paper: the case a word-count check gets wrong.
    other = paper_pdf(tmp_path / "golombek2006.pdf", TITLE_B)
    r = svc.attach_file("golombekSmallCraterModification2014", other)
    assert r["status"] == "refused", r
    assert "Small crater modification" in r["reason"] and "found" in r["reason"] and "force" in r["reason"]
    assert n_attachments(svc) == 0
    r2 = svc.attach_file("golombekSmallCraterModification2014", other, force=True)
    assert r2["status"] == "attached" and any("forced" in w for w in r2["warnings"])
    h = next(x for x in svc.lib.history("golombekSmallCraterModification2014") if x["action"] == "attach-file")
    assert h["detail"]["forced"] is True


def test_right_paper_check_tolerates_extraction_quirks():
    from rumil.service import check_pdf_matches
    csl = {"title": TITLE_C, "author": [{"family": "Watters"}]}
    squashed = "JournalofGeophysicalResearch: Planets\nMorphometryofsmallrecentimpact craters on Mars\nW. A. Watters"
    assert check_pdf_matches(csl, squashed)["ok"]
    hyphen = "Morpho-\nmetry of small re-\ncent impact craters on Mars\nWatters et al."
    assert check_pdf_matches(csl, hyphen)["ok"]
    lig = {"title": "Modification of craters", "author": [{"family": "Golombek"}]}
    assert check_pdf_matches(lig, "Modiﬁcation of craters on Mars, M. Golombek")["ok"]
    assert not check_pdf_matches(lig, "Modification of terrain near craters. M. Smith. " * 3)["ok"]


# 5
def test_pdf_without_text_layer_is_attached_with_a_warning(svc, lib_items, tmp_path):
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(make_pdf(None))
    r = svc.attach_file("golombekSmallCraterModification2014", scan)
    assert r["status"] == "attached" and r["check"]["status"] == "no_text"
    assert any("no text layer" in w for w in r["warnings"])


# 6
def test_same_file_twice_is_already_attached(svc, lib_items, tmp_path):
    src = paper_pdf(tmp_path / "a.pdf", TITLE_A)
    first = svc.attach_file("golombekSmallCraterModification2014", src)
    again = svc.attach_file("golombekSmallCraterModification2014", src)
    assert again["status"] == "already_attached" and again["attachment_id"] == first["attachment_id"]
    copy = tmp_path / "elsewhere" / "renamed.pdf"
    copy.parent.mkdir()
    copy.write_bytes(src.read_bytes())
    assert svc.attach_file("golombekSmallCraterModification2014", copy)["status"] == "already_attached"  # same SHA-256
    linked = svc.attach_file("golombekErosionRatesMars2006", paper_pdf(tmp_path / "b.pdf", TITLE_B), mode="link")
    assert svc.attach_file("golombekErosionRatesMars2006", tmp_path / "b.pdf", mode="link")["status"] == "already_attached"
    assert linked["status"] == "attached"
    assert n_attachments(svc) == 2


def test_dry_run_writes_nothing(svc, cfg, lib_items, tmp_path):
    r = svc.attach_file("golombekSmallCraterModification2014", paper_pdf(tmp_path / "a.pdf", TITLE_A), dry_run=True)
    assert r["status"] == "would_attach" and r["check"]["status"] == "passed" and r["attachment_id"] is None
    assert n_attachments(svc) == 0 and not cfg.storage_dir.exists()


# 7
def test_attach_folder(svc, cfg, lib_items, tmp_path):
    d = tmp_path / "references"
    paper_pdf(d / "golombekSmallCraterModification2014.pdf", TITLE_A)            # exact citekey
    paper_pdf(d / "watters2015.pdf", TITLE_C, authors="W. A. Watters")           # alias
    paper_pdf(d / "GOLOMBEKEROSIONRATESMARS2006.pdf", TITLE_B)                     # citekey, other case
    paper_pdf(d / "Kite_2015_MDAP_proposal_Unscrambling_Noachian_crater_modification.pdf", "Unscrambling Noachian crater modification")
    (d / "notes.txt").write_text("not a pdf")
    (d / "._golombekSmallCraterModification2014.pdf").write_bytes(b"\x00\x05\x16\x07")  # macOS resource fork
    paper_pdf(d / "sub" / "golombekErosionRatesMars2006.pdf", TITLE_B)

    dry = svc.attach_folder(d, dry_run=True)
    assert dry["counts"] == {"would_attach": 3}, dry
    assert {r["citekey"]: r["matched_by"] for r in dry["results"]} == {
        "golombekSmallCraterModification2014": "citekey", "wattersMorphometrySmallRecent2015": "alias",
        "golombekErosionRatesMars2006": "citekey or alias (ignoring case)"}
    assert all(r["check"]["status"] == "passed" for r in dry["results"])
    assert [Path(u["file"]).name for u in dry["unmatched"]] == [
        "Kite_2015_MDAP_proposal_Unscrambling_Noachian_crater_modification.pdf"]
    assert dry["skipped"] == 1 and "dry run" in dry["summary"]
    assert n_attachments(svc) == 0 and not cfg.storage_dir.exists()

    real = svc.attach_folder(d)
    assert real["counts"] == {"attached": 3}
    rec = svc.attach_folder(d, recursive=True)  # the copy in sub/ is the same file as one already attached
    assert rec["counts"] == {"already_attached": 4}, rec
    assert n_attachments(svc) == 3


# 8
def test_bib_import_attaches_file_fields(svc, cfg, lib_items, tmp_path):
    d = tmp_path / "paper"
    pdfs = d / "pdfs"
    paper_pdf(pdfs / "bare.pdf", "Ancient lakes in Gale crater sediments", authors="A. Grotzinger")
    paper_pdf(pdfs / "zot.pdf", "Hydrated silica on the Martian surface", authors="B. Milliken")
    paper_pdf(pdfs / "jab.pdf", "Thermal inertia of dune fields", authors="C. Fenton")
    paper_pdf(pdfs / "mend.pdf", "Recurring slope lineae seasonal flows", authors="D. McEwen")
    paper_pdf(pdfs / "multi1.pdf", "Olivine in the Nili Fossae region", authors="E. Mustard")
    paper_pdf(pdfs / "my:paper.pdf", "Chloride deposits in the southern highlands", authors="F. Osterloo")
    paper_pdf(pdfs / "existing.pdf", TITLE_A)
    (pdfs / "snap.html").write_text("<html></html>")
    bib = d / "refs.bib"
    bib.write_text(f"""
@article{{grotzinger2014, title={{Ancient lakes in Gale crater sediments}}, author={{Grotzinger, A.}}, year={{2014}},
  journal={{Science}}, file={{{pdfs / 'bare.pdf'}}}}}
@article{{milliken2008, title={{Hydrated silica on the Martian surface}}, author={{Milliken, B.}}, year={{2008}},
  journal={{Geology}}, file={{Full Text PDF:{pdfs / 'zot.pdf'}:application/pdf}}}}
@article{{fenton2005, title={{Thermal inertia of dune fields}}, author={{Fenton, C.}}, year={{2005}},
  journal={{JGR}}, file={{Fenton 2005:pdfs/jab.pdf:PDF}}}}
@article{{mcewen2011, title={{Recurring slope lineae seasonal flows}}, author={{McEwen, D.}}, year={{2011}},
  journal={{Science}}, file={{:{str(pdfs / 'mend.pdf').lstrip('/')}:pdf}}}}
@article{{mustard2008, title={{Olivine in the Nili Fossae region}}, author={{Mustard, E.}}, year={{2008}},
  journal={{Nature}}, file={{Full Text:{pdfs / 'multi1.pdf'}:application/pdf;Snapshot:{pdfs / 'snap.html'}:text/html;:{pdfs / 'gone.pdf'}:PDF}}}}
@article{{osterloo2008, title={{Chloride deposits in the southern highlands}}, author={{Osterloo, F.}}, year={{2008}},
  journal={{Science}}, file={{Desc:{pdfs / 'my'}\\:paper.pdf:PDF}}}}
@article{{golombek2014, title={{{TITLE_A}}}, author={{Golombek, M. P.}}, year={{2014}}, journal={{JGR}},
  file={{:{pdfs / 'existing.pdf'}:PDF}}}}
@article{{nofile2020, title={{Wind streaks at Gale}}, author={{Smith, G.}}, year={{2020}}, journal={{Icarus}},
  file={{{d / 'missing.pdf'}}}}}
""")
    from rumil.importers import import_file
    dry = import_file(svc.lib, bib, dry_run=True, attach=svc.attach_file)
    assert not dry["attached"] and n_attachments(svc) == 0
    assert {Path(m["file"]).name for m in dry["missing_files"]} == {"gone.pdf", "missing.pdf"}

    rep = svc.import_bibfile(str(bib), verify=False)
    got = {a["citekey"]: Path(a["file"]).name for a in rep["attached"]}
    assert got == {"grotzinger2014": "bare.pdf", "milliken2008": "zot.pdf", "fenton2005": "jab.pdf",
                   "mcewen2011": "mend.pdf", "mustard2008": "multi1.pdf", "osterloo2008": "my:paper.pdf",
                   "golombekSmallCraterModification2014": "existing.pdf"}, rep
    assert {Path(m["file"]).name for m in rep["missing_files"]} == {"gone.pdf", "missing.pdf"}
    assert not rep["refused"] and "PDFs: 7 attached" in rep["summary"]
    assert any(x["library_key"] == "golombekSmallCraterModification2014" for x in rep["already_in_library"])
    ft = item_fulltext(svc.lib, "milliken2008")
    assert ft["available"] and "Hydrated silica" in ft["text"]
    # Importing again adds nothing.
    rep2 = svc.import_bibfile(str(bib), verify=False)
    assert not rep2["attached"] and len(rep2["already_attached"]) == 7


def test_bib_import_refuses_the_wrong_pdf(svc, tmp_path):
    paper_pdf(tmp_path / "wrong.pdf", TITLE_B)
    bib = tmp_path / "refs.bib"
    bib.write_text(f"@article{{x2020, title={{{TITLE_C}}}, author={{Watters, W. A.}}, year={{2015}}, journal={{JGR}},"
                   f" file={{:{tmp_path / 'wrong.pdf'}:PDF}}}}\n")
    rep = svc.import_bibfile(str(bib), verify=False)
    assert len(rep["added"]) == 1 and not rep["attached"] and rep["refused"][0]["citekey"] == "x2020"
    assert n_attachments(svc) == 0


def test_check_latex_import_missing_attaches(svc, tmp_path):
    paper_pdf(tmp_path / "pdfs" / "a.pdf", "Ancient lakes in Gale crater sediments", authors="A. Grotzinger")
    (tmp_path / "refs.bib").write_text("@article{grotzinger2014, title={Ancient lakes in Gale crater sediments},"
                                       " author={Grotzinger, A.}, year={2014}, journal={Science}, file={:pdfs/a.pdf:PDF}}\n")
    tex = tmp_path / "paper.tex"
    tex.write_text("\\documentclass{article}\\begin{document}Lakes \\citep{grotzinger2014}.\\bibliography{refs}\\end{document}\n")
    rep = svc.check_latex(str(tex), import_missing=True)
    assert [a["citekey"] for a in rep["imported"]["attached"]] == ["grotzinger2014"]
    assert item_fulltext(svc.lib, "grotzinger2014")["available"]


# 9
def test_zotero_resync_keeps_rumil_attachments(svc, minizotero, tmp_path):
    from rumil.zotero import import_zotero
    import_zotero(svc.lib)
    key = "phillipsSaltConstructsPaleoLake2023a"
    title = "Salt Constructs in Paleo-Lake Basins as High-Priority Astrobiology Targets"
    r = svc.attach_file(key, paper_pdf(tmp_path / "salt.pdf", title, authors="Michael S. Phillips"))
    assert r["status"] == "attached"
    iid = minizotero.db.execute("SELECT itemID FROM items WHERE key = 'AAAA1111'").fetchone()[0]
    minizotero.set_fields(iid, {"volume": "16"}, modified="2025-06-01 00:00:00")
    import_zotero(svc.lib)
    import_zotero(svc.lib)
    atts = svc.lib.get(key)["attachments"]
    assert len(atts) == 2
    assert {a["from_zotero"] for a in atts} == {True, False}
    ours = next(a for a in atts if not a["from_zotero"])
    assert ours["id"] == r["attachment_id"] and ours["path"] == r["path"] and Path(ours["path"]).is_file()


# 10
def test_merge_keeps_rumil_attachments(svc, lib_items, tmp_path):
    dup = svc.lib.add_item({"type": "article-journal", "title": TITLE_A, "author": [{"family": "Golombek"}],
                            "issued": {"date-parts": [[2014]]}}, source="test", citekey="golombek2014dup")
    r = svc.attach_file("golombek2014dup", paper_pdf(tmp_path / "a.pdf", TITLE_A))
    svc.lib.merge("golombekSmallCraterModification2014", ["golombek2014dup"])
    atts = svc.lib.get("golombekSmallCraterModification2014")["attachments"]
    assert [a["id"] for a in atts] == [r["attachment_id"]] and Path(atts[0]["path"]).is_file()
    assert svc.lib.resolve_id("golombek2014dup") == svc.lib.resolve_id("golombekSmallCraterModification2014")
    assert dup["id"] != svc.lib.resolve_id("golombekSmallCraterModification2014")


# 11
def test_remove_attachment(svc, cfg, minizotero, lib_items, tmp_path):
    copied = svc.attach_file("golombekSmallCraterModification2014", paper_pdf(tmp_path / "a.pdf", TITLE_A))
    stored = Path(copied["path"])
    out = svc.remove_attachment("golombekSmallCraterModification2014", copied["attachment_id"])
    assert out["status"] == "removed" and out["file_deleted"] and not stored.exists() and not stored.parent.exists()
    assert (tmp_path / "a.pdf").exists()  # the original is never touched
    assert any(h["action"] == "remove-attachment" for h in svc.lib.history("golombekSmallCraterModification2014"))

    src = paper_pdf(tmp_path / "drive" / "b.pdf", TITLE_B)
    linked = svc.attach_file("golombekErosionRatesMars2006", src, mode="link")
    out = svc.remove_attachment("golombekErosionRatesMars2006", linked["attachment_id"])
    assert out["status"] == "removed" and not out["file_deleted"] and src.exists()

    from rumil.db import NotFound
    other = svc.attach_file("wattersMorphometrySmallRecent2015", paper_pdf(tmp_path / "c.pdf", TITLE_C, authors="W. Watters"))
    with pytest.raises(NotFound):
        svc.remove_attachment("golombekErosionRatesMars2006", other["attachment_id"])  # belongs to another item

    from rumil.zotero import import_zotero
    import_zotero(svc.lib)
    zatt = svc.lib.get("phillipsSaltConstructsPaleoLake2023a")["attachments"][0]
    refused = svc.remove_attachment("phillipsSaltConstructsPaleoLake2023a", zatt["id"])
    assert refused["status"] == "refused" and "Zotero" in refused["reason"]
    assert svc.lib.attachment(zatt["id"]) is not None and Path(zatt["path"]).exists()


# 12
@pytest.fixture
def web(svc, monkeypatch):
    from starlette.testclient import TestClient
    import rumil.web as web
    monkeypatch.setattr(web, "_svc", svc)
    return TestClient(web.build_app(23120), base_url="http://127.0.0.1:23120")


def test_upload_route(web, svc, lib_items, tmp_path):
    a = lib_items[0]
    pdf = paper_pdf(tmp_path / "a.pdf", TITLE_A).read_bytes()
    hdr = {"Content-Type": "application/pdf", "X-Filename": "Golombek%202014.pdf"}
    r = web.post(f"/api/items/{a['id']}/attachments", content=pdf, headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "attached" and Path(r.json()["path"]).read_bytes() == pdf
    h = next(x for x in svc.lib.history(a["id"]) if x["action"] == "attach-file")
    assert h["detail"]["original_path"].endswith("Golombek 2014.pdf")
    assert not Path(h["detail"]["original_path"]).exists()  # the temporary upload is gone

    assert web.post(f"/api/items/{a['id']}/attachments", content=pdf, headers=hdr).json()["status"] == "already_attached"
    bad = web.post(f"/api/items/{a['id']}/attachments", content=b"<html>login</html>", headers=hdr)
    assert bad.status_code == 415
    wrong = paper_pdf(tmp_path / "b.pdf", TITLE_B).read_bytes()
    ref = web.post(f"/api/items/{a['id']}/attachments", content=wrong, headers=hdr).json()
    assert ref["status"] == "refused" and ref["check"]["status"] == "failed"
    assert web.post(f"/api/items/{a['id']}/attachments?force=1", content=wrong, headers=hdr).json()["status"] == "attached"
    evil = web.post(f"/api/items/{a['id']}/attachments", content=pdf, headers={**hdr, "Origin": "https://evil.example"})
    assert evil.status_code == 403
    ext = web.post(f"/api/items/{a['id']}/attachments", content=pdf,
                   headers={**hdr, "Origin": "chrome-extension://melhjdcjdcnjigajdciofmkijnehmcjm"})
    assert ext.status_code == 403
    # Only this route takes a raw body; everything else still needs JSON.
    assert web.post("/api/items", content=pdf, headers=hdr).status_code == 415
    assert web.post(f"/api/items/{a['id']}/attachments/x", content=pdf, headers=hdr).status_code == 415

    d = web.get(f"/api/items/{a['id']}").json()
    assert all(x["from_zotero"] is False for x in d["attachments"])
    served = web.get(f"/api/attachments/{d['attachments'][0]['id']}/file")
    assert served.headers["content-type"] == "application/pdf" and served.headers["content-disposition"].startswith("inline")
    gone = web.request("DELETE", f"/api/attachments/{d['attachments'][0]['id']}", json={})
    assert gone.status_code == 200 and gone.json()["file_deleted"]
    assert len(web.get(f"/api/items/{a['id']}").json()["attachments"]) == 1
    js = web.get("/static/app.js").text
    assert "d-attach" in js and "data-rmatt" in js


# Interfaces: MCP tools and CLI
def test_mcp_tools(svc, lib_items, tmp_path, monkeypatch):
    import rumil.mcp_server as m
    monkeypatch.setattr(m, "_svc", svc)
    assert "attach_file" in m.INSTRUCTIONS
    r = m.attach_file("golombekSmallCraterModification2014", str(paper_pdf(tmp_path / "a.pdf", TITLE_A)))
    assert r["status"] == "attached"
    assert svc.lib.history("golombekSmallCraterModification2014")[0]["actor"] == "claude"
    ref = m.get_reference("golombekSmallCraterModification2014")
    assert ref["attachments"][0]["from_zotero"] is False
    folder = tmp_path / "f"
    paper_pdf(folder / "golombekErosionRatesMars2006.pdf", TITLE_B)
    assert m.attach_folder(str(folder), dry_run=True)["counts"] == {"would_attach": 1}
    assert m.remove_attachment("golombekSmallCraterModification2014", r["attachment_id"])["status"] == "removed"


def test_cli_attach_and_detach(svc, cfg, lib_items, tmp_path, capsys):
    from rumil import cli
    svc.flush()
    src = paper_pdf(tmp_path / "a.pdf", TITLE_A)
    cli.main(["attach", "golombekSmallCraterModification2014", str(src), "--dry-run"])
    assert "would attach" in capsys.readouterr().out and n_attachments(svc) == 0
    cli.main(["attach", "golombekSmallCraterModification2014", str(src), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "attached"
    with pytest.raises(SystemExit):
        cli.main(["attach", "golombekSmallCraterModification2014", str(paper_pdf(tmp_path / "b.pdf", TITLE_B))])
    assert "refused" in capsys.readouterr().out
    folder = tmp_path / "f"
    paper_pdf(folder / "golombekErosionRatesMars2006.pdf", TITLE_B)
    (folder / "unknownPaper2020.pdf").write_bytes(make_pdf(["x"]))
    cli.main(["attach", "--folder", str(folder), "--dry-run"])
    text = capsys.readouterr().out
    assert "would attach" in text and "unmatched" in text and "unknownPaper2020.pdf" in text
    cli.main(["detach", "golombekSmallCraterModification2014", str(out["attachment_id"])])
    assert "removed attachment" in capsys.readouterr().out
    assert n_attachments(svc) == 0
