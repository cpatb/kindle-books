"""Tests that need no Kindle and no Calibre: synthetic EPUBs and fake Kindle folder trees."""
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import kindle_books as kb  # noqa: E402

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""

OPF = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>{title}</dc:title>
    <dc:creator opf:role="aut">{author}</dc:creator>
    <dc:creator opf:role="edt">An Editor</dc:creator>
  </metadata>
  <manifest>
    <item id="c1" href="Text/chapter%201.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="Text/chapter2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""

CHAPTER = "<html xmlns='http://www.w3.org/1999/xhtml'><body><p>" + "Words. " * 500 + "</p></body></html>"


def make_epub(path: Path, title="Golden Son (The Red Rising Trilogy, Book 2)", author="Brown, Pierce",
              drop=None, extra=None) -> Path:
    files = {
        "META-INF/container.xml": CONTAINER,
        "OEBPS/content.opf": OPF.format(title=title, author=author),
        "OEBPS/Text/chapter 1.xhtml": CHAPTER,
        "OEBPS/Text/chapter2.xhtml": CHAPTER,
    }
    files.update(extra or {})
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            if name != drop:
                z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return path


def make_kindle(tmp_path: Path, koreader_home: str | None = None, providers=("epub", "pdf")) -> Path:
    root = tmp_path / "Kindle"
    (root / "documents").mkdir(parents=True)
    (root / "system").mkdir()
    if koreader_home is not None:
        docdir = root / "koreader" / "frontend" / "document"
        docdir.mkdir(parents=True)
        (docdir / "credocument.lua").write_text(
            "\n".join(f'DocumentRegistry:addProvider("{p}", "application/x", self)' for p in providers))
        (root / "koreader" / "settings.reader.lua").write_text(
            f'return {{\n    ["home_dir"] = "{koreader_home}",\n    ["lock_home_folder"] = true,\n}}\n')
        (root / "books").mkdir()
    return root


# ---------------------------------------------------------------- EPUB check
def test_good_epub_passes_and_reads_metadata(tmp_path):
    rep = kb.check_epub(make_epub(tmp_path / "a.epub"))
    assert rep.ok, rep.problems
    assert rep.title == "Golden Son (The Red Rising Trilogy, Book 2)"
    assert rep.authors == ["Brown, Pierce"]  # the editor is not an author


def test_truncated_epub_fails(tmp_path):
    good = make_epub(tmp_path / "a.epub").read_bytes()
    bad = tmp_path / "b.epub"
    bad.write_bytes(good[: len(good) // 2])
    assert not kb.check_epub(bad).ok


def test_bit_rot_fails_crc(tmp_path):
    data = bytearray(make_epub(tmp_path / "a.epub").read_bytes())
    i = data.find(b"Text/chapter2.xhtml")  # first occurrence: the local header; damage its data after it
    data[i + 60: i + 160] = b"\x00" * 100
    bad = tmp_path / "b.epub"
    bad.write_bytes(bytes(data))
    rep = kb.check_epub(bad)
    assert not rep.ok
    assert any("damaged" in p or "not a valid" in p for p in rep.problems)


def test_missing_chapter_fails(tmp_path):
    rep = kb.check_epub(make_epub(tmp_path / "a.epub", drop="OEBPS/Text/chapter2.xhtml"))
    assert not rep.ok and any("missing" in p for p in rep.problems)


def test_drm_fails_but_font_obfuscation_passes(tmp_path):
    enc = ('<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
           'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
           '<enc:EncryptionMethod Algorithm="{alg}"/></enc:EncryptedData></encryption>')
    drm = make_epub(tmp_path / "drm.epub",
                    extra={"META-INF/encryption.xml": enc.format(alg="http://www.w3.org/2001/04/xmlenc#aes128-cbc")})
    font = make_epub(tmp_path / "font.epub",
                     extra={"META-INF/encryption.xml": enc.format(alg="http://www.idpf.org/2008/embedding")})
    adobe = make_epub(tmp_path / "adobe.epub", extra={"META-INF/rights.xml": "<rights/>"})
    assert not kb.check_epub(drm).ok
    assert not kb.check_epub(adobe).ok
    assert kb.check_epub(font).ok


def test_mobi_header_check(tmp_path):
    good, bad = tmp_path / "g.azw3", tmp_path / "b.azw3"
    good.write_bytes(b"\0" * 60 + b"BOOKMOBI" + b"\0" * 100)
    bad.write_bytes(b"\0" * 60 + b"NOTABOOK" + b"\0" * 100)
    assert kb.check_mobi_family(good).ok
    assert not kb.check_mobi_family(bad).ok


# ---------------------------------------------------------------- naming
@pytest.mark.parametrize("title,author,ext,expected", [
    ("Golden Son (The Red Rising Trilogy, Book 2)", "Pierce Brown", ".epub", "Golden Son - Pierce Brown.epub"),
    ("Dune (Dune Chronicles #1)", "Frank Herbert", ".azw3", "Dune - Frank Herbert.azw3"),
    ("Educated: A Memoir", "Tara Westover", ".epub", "Educated - A Memoir - Tara Westover.epub"),
    ("The Road: A Novel", "Cormac McCarthy", ".epub", "The Road - Cormac McCarthy.epub"),
    ('What If? "Serious" Answers', "Randall Munroe", ".pdf", "What If Serious Answers - Randall Munroe.pdf"),
    ("No Author Book", "", ".epub", "No Author Book.epub"),
])
def test_book_name(title, author, ext, expected):
    assert kb.book_name(title, author, ext) == expected


def test_author_flip_and_filename_fallback():
    assert kb.first_author(["Brown, Pierce", "Someone Else"]) == "Pierce Brown"
    assert kb.first_author(["Pierce Brown"]) == "Pierce Brown"
    t, a = kb.from_filename(Path("Golden Son (Pierce Brown) (example.sk, example2.sk).epub"))
    assert (t, a) == ("Golden Son", "Pierce Brown")
    assert kb.from_filename(Path("Dune - Frank Herbert.epub")) == ("Dune", "Frank Herbert")


# ---------------------------------------------------------------- Kindle detection and routing
def test_normal_kindle_target(tmp_path):
    root = make_kindle(tmp_path)
    assert kb.looks_like_kindle(root)
    t = kb.make_target(root)
    assert t.mode == "kindle" and t.folder == root / "documents" and t.convert_to == ".azw3"


def test_koreader_target_uses_its_home_folder_and_formats(tmp_path):
    root = make_kindle(tmp_path, koreader_home="/mnt/us/books", providers=("epub", "pdf", "mobi"))
    t = kb.make_target(root)
    assert t.mode == "koreader" and t.folder == root / "books"
    assert t.formats == {".epub", ".pdf"}  # mobi is registered but KINDLE_ONLY, so it is converted
    # The user can still choose the normal Kindle library on a KOReader Kindle.
    assert kb.make_target(root, "kindle").folder == root / "documents"


def test_koreader_home_fallback(tmp_path):
    root = make_kindle(tmp_path, koreader_home="/mnt/us/no_such_folder")
    assert kb.make_target(root).folder == root / "documents"


def test_plan_routing(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "calibre_tool", lambda name: Path("ebook-convert"))  # pretend Calibre exists
    epub = make_epub(tmp_path / "Golden Son (Pierce Brown) (example.sk).epub")
    normal = kb.make_target(make_kindle(tmp_path / "n"))
    ko = kb.make_target(make_kindle(tmp_path / "k", koreader_home="/mnt/us/books"))
    p1, p2 = kb.plan_file(epub, normal), kb.plan_file(epub, ko)
    assert (p1.action, p1.name) == ("convert", "Golden Son - Pierce Brown.azw3")
    assert (p2.action, p2.name) == ("copy", "Golden Son - Pierce Brown.epub")


def test_plan_reports_missing_calibre(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "calibre_tool", lambda name: None)
    pl = kb.plan_file(make_epub(tmp_path / "a.epub"), kb.make_target(make_kindle(tmp_path)))
    assert not pl.report.ok and any("Calibre" in p for p in pl.report.problems)


def test_send_copies_verifies_and_skips_duplicates(tmp_path):
    epub = make_epub(tmp_path / "a.epub")
    t = kb.make_target(make_kindle(tmp_path, koreader_home="/mnt/us/books"))
    pl = kb.plan_file(epub, t)
    msgs = []
    assert kb.send(pl, t, log=msgs.append)
    dest = t.folder / "Golden Son - Pierce Brown.epub"
    assert dest.read_bytes() == epub.read_bytes()
    assert not list(t.folder.glob("*.part"))
    assert not kb.send(pl, t, log=msgs.append)  # already there
    assert "already on the Kindle" in msgs[-1]
    assert kb.send(pl, t, overwrite=True, log=msgs.append)


def test_send_refuses_a_bad_book(tmp_path):
    bad = tmp_path / "bad.epub"
    bad.write_bytes(b"not a zip")
    t = kb.make_target(make_kindle(tmp_path, koreader_home="/mnt/us/books"))
    assert not kb.send(kb.plan_file(bad, t), t, log=lambda m: None)
    assert not any(t.folder.iterdir())


def test_in_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "downloads_folder", lambda: tmp_path / "Downloads")
    (tmp_path / "Downloads").mkdir()
    assert kb.in_downloads(tmp_path / "Downloads" / "x.epub")
    assert not kb.in_downloads(tmp_path / "Desktop" / "x.epub")
