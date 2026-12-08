"""Kindle Books: check, convert, rename and copy e-books to a Kindle connected by USB.

Two kinds of Kindle are handled, detected automatically:
  * A normal Kindle: books go to the "documents" folder as AZW3 (EPUB is converted with Calibre,
    because a Kindle does not open an EPUB copied over USB).
  * A Kindle with KOReader installed: books go to KOReader's home folder (read from KOReader's own
    settings) in a format that KOReader on that Kindle registers; EPUB is copied as it is.

After every copy the file on the Kindle is checked: it must be byte-identical to the source (MD5),
and an EPUB/AZW3 is re-checked from the Kindle copy.

Run with no arguments for the window. Command line:
    kindle_books --check FILE...   check the files and show the planned names; copy nothing
    kindle_books --send FILE...    check, convert if needed, copy to the Kindle
    kindle_books --eject           safely remove the Kindle
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

__version__ = "1.0.0"

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: no console flash for Calibre calls

CALIBRE_URL = "https://calibre-ebook.com/download"
SEND_TO_KINDLE_URL = "https://www.amazon.com/sendtokindle"

# Normal Kindle (USB "documents" folder): formats it opens as they are. Everything else -> AZW3.
KINDLE_KEEP = {".azw3", ".azw", ".mobi", ".prc", ".pdf", ".txt", ".kfx"}
# KOReader: formats copied as they are (if this KOReader registers them). Everything else -> EPUB.
KOREADER_KEEP = {".epub", ".pdf", ".djvu", ".djv", ".cbz", ".fb2", ".txt"}
# Kindle-only formats that KOReader cannot be relied on to show: always converted for KOReader.
KINDLE_ONLY = {".azw3", ".azw", ".azw4", ".mobi", ".kfx", ".prc", ".pdb"}
BOOK_TYPES = "*.epub *.azw3 *.azw *.mobi *.kfx *.prc *.pdf *.fb2 *.djvu *.cbz *.txt *.docx *.rtf"

# EPUB encryption algorithms that are font obfuscation, not DRM.
FONT_OBFUSCATION = {"http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"}


# =========================================================================== Calibre
def calibre_tool(name: str) -> Path | None:
    """Path to a Calibre command-line tool (ebook-convert, ebook-meta), or None if Calibre is missing."""
    exe = name + (".exe" if IS_WIN else "")
    candidates = []
    if IS_WIN:
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                candidates += [Path(base) / "Calibre2" / exe, Path(base) / "Calibre" / exe,
                               Path(base) / "Programs" / "Calibre2" / exe]
    elif IS_MAC:
        candidates += [Path("/Applications/calibre.app/Contents/MacOS") / name,
                       Path.home() / "Applications/calibre.app/Contents/MacOS" / name]
    for c in candidates:
        if c.exists():
            return c
    found = shutil.which(name)
    return Path(found) if found else None


def run_quiet(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=NO_WINDOW, timeout=timeout)


# =========================================================================== finding the Kindle
@dataclass
class Target:
    root: Path               # the Kindle drive
    mode: str                # "kindle" (normal library) or "koreader"
    folder: Path             # where books are copied
    formats: set[str]        # extensions copied as they are
    convert_to: str          # extension everything else is converted to

    @property
    def label(self) -> str:
        where = self.folder.relative_to(self.root).as_posix() or "/"
        return ("KOReader library" if self.mode == "koreader" else "Kindle library") + f" ({where})"


def _volume_label(root: str) -> str:
    import ctypes
    buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0)
    return buf.value if ok else ""


def looks_like_kindle(root: Path) -> bool:
    return (root / "documents").is_dir() and (root / "system").is_dir()


def find_kindles() -> list[Path]:
    """Kindle drives that are connected as a USB drive."""
    found: list[Path] = []
    if IS_WIN:
        for letter in string.ascii_uppercase[2:]:
            root = f"{letter}:\\"
            if os.path.exists(root) and _volume_label(root).lower().startswith("kindle"):
                found.append(Path(root))
    else:
        bases = [Path("/Volumes")] if IS_MAC else [Path("/media") / os.environ.get("USER", ""),
                                                   Path("/run/media") / os.environ.get("USER", "")]
        for base in bases:
            if base.is_dir():
                found += [p for p in base.iterdir() if p.name.lower().startswith("kindle")]
    return [p for p in found if looks_like_kindle(p)]


def kindle_without_drive() -> bool:
    """True if a Kindle is plugged in but is not a USB drive (2024+ Kindles and the Scribe use MTP)."""
    try:
        if IS_WIN:
            ps = ("(New-Object -ComObject Shell.Application).Namespace(17).Items() | "
                  "Where-Object { $_.Name -like '*Kindle*' -and $_.Path -like '::*' } | "
                  "ForEach-Object { $_.Name }")
            out = run_quiet(["powershell.exe", "-NoProfile", "-Command", ps], timeout=30).stdout
        elif IS_MAC:
            out = run_quiet(["system_profiler", "SPUSBDataType"], timeout=30).stdout
        else:
            return False
        return "kindle" in out.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def koreader_home(root: Path) -> Path | None:
    """KOReader's home folder on this Kindle, from its settings (Kindle paths start /mnt/us)."""
    settings = root / "koreader" / "settings.reader.lua"
    if not settings.exists():
        return None
    m = re.search(r'\["home_dir"\]\s*=\s*"([^"]+)"', settings.read_text(encoding="utf-8", errors="replace"))
    if m and m.group(1).startswith("/mnt/us"):
        rel = m.group(1)[len("/mnt/us"):].strip("/")
        folder = root / rel if rel else root
        if folder.is_dir():
            return folder
    return None


def koreader_formats(root: Path) -> set[str]:
    """Extensions registered by the KOReader on this Kindle (addProvider calls in frontend/document)."""
    exts: set[str] = set()
    for lua in (root / "koreader" / "frontend" / "document").glob("*.lua"):
        text = lua.read_text(encoding="utf-8", errors="replace")
        exts.update("." + m.lower() for m in re.findall(r'addProvider\("(\w+)"', text))
    return exts


def has_koreader(root: Path) -> bool:
    return (root / "koreader").is_dir()


def make_target(root: Path, mode: str | None = None) -> Target:
    """mode None = KOReader if it is installed, otherwise the normal Kindle library."""
    if mode is None:
        mode = "koreader" if has_koreader(root) else "kindle"
    if mode == "koreader":
        regs = koreader_formats(root) or {".epub", ".pdf"}
        folder = koreader_home(root) or root / "documents"
        keep = {e for e in KOREADER_KEEP if e in regs}
        return Target(root, "koreader", folder, keep, ".epub")
    return Target(root, "kindle", root / "documents", set(KINDLE_KEEP), ".azw3")


# =========================================================================== checking a book
@dataclass
class Report:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    title: str = ""
    authors: list[str] = field(default_factory=list)

    def fail(self, msg: str) -> None:
        self.ok = False
        self.problems.append(msg)


def check_epub(path: Path) -> Report:
    """Structural check of an EPUB: zip CRCs, mimetype, container, OPF, spine files present, no DRM."""
    r = Report()
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        r.fail(f"not a valid EPUB ({e})")
        return r
    with zf:
        try:
            bad = zf.testzip()  # reads every member and checks its CRC
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as e:
            r.fail(f"the file is damaged ({e}); download it again")
            return r
        if bad is not None:
            r.fail(f"the file is damaged (bad data in {bad}); download it again")
        names = set(zf.namelist())
        if "mimetype" in names:
            mt = zf.read("mimetype").decode("ascii", "replace").strip()
            if mt != "application/epub+zip":
                r.fail(f"not an EPUB (mimetype '{mt}')")
        if "META-INF/rights.xml" in names:
            r.fail("this book has DRM (copy protection); it cannot be read outside the store's app")
        if "META-INF/encryption.xml" in names:
            enc = ET.fromstring(zf.read("META-INF/encryption.xml"))
            algs = {el.get("Algorithm") for el in enc.iter() if el.tag.endswith("EncryptionMethod")}
            if algs - FONT_OBFUSCATION:
                r.fail("this book has DRM (copy protection); it cannot be read outside the store's app")
        if "META-INF/container.xml" not in names:
            r.fail("not a valid EPUB (META-INF/container.xml missing)")
            return r
        cont = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfiles = [el.get("full-path") for el in cont.iter() if el.tag.endswith("rootfile")]
        if not rootfiles or rootfiles[0] not in names:
            r.fail("not a valid EPUB (package file missing)")
            return r
        opf_path = rootfiles[0]
        opf = ET.fromstring(zf.read(opf_path))
        base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
        manifest: dict[str, str] = {}
        spine: list[str] = []
        for el in opf.iter():
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "title" and not r.title and el.text:
                r.title = el.text.strip()
            elif tag == "creator" and el.text:
                role = next((v for k, v in el.attrib.items() if k.endswith("role")), "aut")
                if role == "aut":
                    r.authors.append(el.text.strip())
            elif tag == "item" and el.get("id") is not None:
                manifest[el.get("id")] = el.get("href") or ""
            elif tag == "itemref":
                spine.append(el.get("idref"))
        if not spine:
            r.fail("not a valid EPUB (no chapters listed)")
        missing = []
        for idref in spine:
            href = manifest.get(idref)
            if href is None:
                missing.append(f"id '{idref}'")
                continue
            target = os.path.normpath(base + unquote(href.split("#")[0])).replace("\\", "/")
            if target not in names:
                missing.append(target)
        if missing:
            r.fail(f"{len(missing)} chapter file(s) missing, e.g. {missing[0]}")
        elif bad is None:
            r.notes.append(f"{len(spine)} chapters, all files intact")
    return r


def check_mobi_family(path: Path) -> Report:
    """AZW3/AZW/MOBI/PRC: the Palm database header must say BOOKMOBI."""
    r = Report()
    with open(path, "rb") as f:
        head = f.read(68)
    if len(head) < 68 or head[60:68] != b"BOOKMOBI":
        r.fail("not a valid Kindle book file (header is not BOOKMOBI)")
    return r


def calibre_meta(path: Path) -> tuple[str, list[str]]:
    """Title and authors via Calibre's ebook-meta (for non-EPUB files)."""
    tool = calibre_tool("ebook-meta")
    if not tool:
        return "", []
    out = run_quiet([str(tool), str(path)], timeout=120).stdout
    title, authors = "", []
    for line in out.splitlines():
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if key == "Title" and not title:
            title = val
        elif key == "Author(s)":
            val = re.sub(r"\s*\[[^\]]*\]\s*$", "", val)  # drop the "[Last, First]" sort form
            authors = [a.strip() for a in re.split(r"\s*&\s*", val) if a.strip()]
    return title, authors


def check_book(path: Path) -> Report:
    ext = path.suffix.lower()
    if ext == ".epub":
        return check_epub(path)
    if ext in {".azw3", ".azw", ".mobi", ".prc"}:
        rep = check_mobi_family(path)
    else:
        rep = Report()
    if rep.ok:
        rep.title, rep.authors = calibre_meta(path)
    return rep


# =========================================================================== naming
SERIES_TAIL = re.compile(
    r"\s*[(\[][^()\[\]]*\b(book|vol\.?|volume|series|trilogy|saga|cycle|chronicles|part)\b[^()\[\]]*[)\]]\s*$"
    r"|\s*[(\[][^()\[\]]*#\s*\d+[^()\[\]]*[)\]]\s*$",
    re.IGNORECASE,
)
# A bracketed group that names a website, e.g. "(example.org, example.net)", added by download sites.
SITE_TAG = re.compile(r"\s*\([^()]*\b[a-z0-9-]+\.[a-z]{2,4}\b[^()]*\)", re.IGNORECASE)


def clean_title(title: str) -> str:
    t = SITE_TAG.sub("", title).strip()
    for _ in range(3):
        new = SERIES_TAIL.sub("", t)
        if new == t:
            break
        t = new
    t = re.sub(r":\s*a novel\s*$", "", t, flags=re.IGNORECASE)
    return t.strip()


def first_author(authors: list[str]) -> str:
    if not authors:
        return ""
    a = authors[0].strip()
    if a.count(",") == 1:  # "Brown, Pierce" -> "Pierce Brown"
        last, first = (p.strip() for p in a.split(","))
        if first:
            a = f"{first} {last}"
    return a


def from_filename(path: Path) -> tuple[str, str]:
    """Fallback when a file has no usable metadata: 'Title (Author)' or 'Title - Author'."""
    stem = SITE_TAG.sub("", path.stem).strip()
    m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", stem)
    if m:
        return m.group(1), m.group(2)
    if " - " in stem:
        t, a = stem.rsplit(" - ", 1)
        return t, a
    return stem, ""


def safe_name(text: str) -> str:
    """A file-name part that is valid on FAT32 (Kindle drives), Windows and Mac."""
    text = re.sub(r"(\w):\s", r"\1 - ", text).replace(":", "")
    text = re.sub(r'[<>"/\\|?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text[:150].strip()


def book_name(title: str, author: str, ext: str) -> str:
    t, a = safe_name(clean_title(title)), safe_name(author)
    return f"{t} - {a}{ext}" if a else f"{t}{ext}"


# =========================================================================== plan and send
@dataclass
class Plan:
    src: Path
    action: str      # "copy" or "convert"
    out_ext: str
    name: str        # file name on the Kindle
    report: Report


def plan_file(src: Path, target: Target) -> Plan:
    ext = src.suffix.lower()
    if ext in target.formats and not (target.mode == "koreader" and ext in KINDLE_ONLY):
        action, out_ext = "copy", ext
    else:
        action, out_ext = "convert", target.convert_to
    rep = check_book(src)
    title, authors = rep.title, rep.authors
    if action == "convert" and not calibre_tool("ebook-convert"):
        rep.fail(f"this book must be converted, and that needs Calibre (free): {CALIBRE_URL}")
    author = first_author(authors)
    if not title or title.lower() in {"unknown", "untitled"}:
        title, fa = from_filename(src)
        author = author or fa
    if not author or author.lower() == "unknown":
        author = from_filename(src)[1]
    return Plan(src, action, out_ext, book_name(title, author, out_ext), rep)


def md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def already_there(folder: Path, name: str) -> Path | None:
    target = name.lower()
    if not folder.is_dir():
        return None
    for p in folder.rglob("*"):
        if p.is_file() and p.name.lower() == target:
            return p
    return None


def send(plan: Plan, target: Target, overwrite: bool = False, log=print) -> bool:
    """Convert if needed, copy to the Kindle, verify the copy. Returns True on success."""
    if not plan.report.ok:
        log(f"SKIP {plan.src.name}: " + "; ".join(plan.report.problems))
        return False
    dup = already_there(target.folder, plan.name)
    if dup and not overwrite:
        log(f"SKIP {plan.name}: already on the Kindle")
        return False
    target.folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = plan.src
        if plan.action == "convert":
            work = Path(tmp) / ("book" + plan.out_ext)
            log(f"Converting {plan.src.name} to {plan.out_ext[1:].upper()} (takes up to a minute)...")
            res = run_quiet([str(calibre_tool("ebook-convert")), str(plan.src), str(work)])
            if res.returncode != 0 or not work.exists():
                tail = (res.stderr or res.stdout).strip().splitlines()[-2:]
                log(f"FAIL could not convert {plan.src.name}: " + " | ".join(tail))
                return False
        rep = check_book(work) if work.suffix.lower() in {".epub", ".azw3"} else Report()
        if not rep.ok:
            log(f"FAIL {plan.name} did not pass the check: " + "; ".join(rep.problems))
            return False
        dest = target.folder / plan.name
        part = dest.with_name(dest.name + ".part")
        shutil.copyfile(work, part)
        if md5(part) != md5(work):
            part.unlink(missing_ok=True)
            log(f"FAIL {plan.name}: the copy on the Kindle is not identical; try again")
            return False
        os.replace(part, dest)
        if dest.suffix.lower() in {".epub", ".azw3"}:
            rep = check_epub(dest) if dest.suffix.lower() == ".epub" else check_mobi_family(dest)
            if not rep.ok:
                log(f"FAIL {plan.name} on the Kindle did not pass the check: " + "; ".join(rep.problems))
                return False
    log(f"OK   {plan.name} is on the Kindle (copy verified)")
    return True


# =========================================================================== Downloads clean-up
def downloads_folder() -> Path:
    return Path.home() / "Downloads"


def in_downloads(path: Path) -> bool:
    try:
        path.resolve().relative_to(downloads_folder().resolve())
        return True
    except ValueError:
        return False


def to_trash(path: Path) -> bool:
    """Move a file to the Recycle Bin / Trash (it can be restored from there)."""
    from send2trash import send2trash
    try:
        send2trash(str(path))
    except OSError:
        return False
    return not path.exists()


# =========================================================================== eject
def eject(root: Path) -> tuple[bool, str]:
    if IS_WIN:
        return _eject_windows(root)
    if IS_MAC:
        res = run_quiet(["diskutil", "eject", str(root)], timeout=60)
        if res.returncode == 0:
            return True, "Kindle ejected. You can unplug it."
        return False, ("The Mac refused to eject the Kindle: " + (res.stderr or res.stdout).strip()
                       + ". Close Finder windows and apps using it, then try again.")
    return False, "Eject the Kindle from your file manager."


def _eject_windows(root: Path) -> tuple[bool, str]:
    """Same mechanism as "Safely Remove Hardware": volume -> disk -> its USB device -> eject request.
    Unlike the Explorer "Eject" verb, it reports what is blocking the eject."""
    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8)]

    class IFACE(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("Guid", GUID), ("Flags", ctypes.c_ulong), ("Reserved", ctypes.c_size_t)]

    class DEVINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("Guid", GUID), ("DevInst", ctypes.c_ulong), ("Reserved", ctypes.c_size_t)]

    class DEVNUM(ctypes.Structure):
        _fields_ = [("DeviceType", ctypes.c_ulong), ("DeviceNumber", ctypes.c_ulong), ("PartitionNumber", ctypes.c_ulong)]

    k32 = ctypes.WinDLL("kernel32")
    sa = ctypes.WinDLL("setupapi")
    cm = ctypes.WinDLL("cfgmgr32")
    k32.CreateFileW.restype = ctypes.c_void_p
    sa.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    disk_guid = GUID(0x53F56307, 0xB6BF, 0x11D0, (ctypes.c_ubyte * 8)(0x94, 0xF2, 0x00, 0xA0, 0xC9, 0x1E, 0xFB, 0x8B))

    def devnum(path: str):
        h = k32.CreateFileW(path, 0, 3, None, 3, 0, None)
        if h in (None, ctypes.c_void_p(-1).value):
            return None
        try:
            d, ret = DEVNUM(), ctypes.c_ulong()
            ok = k32.DeviceIoControl(ctypes.c_void_p(h), 0x2D1080, None, 0, ctypes.byref(d), ctypes.sizeof(d),
                                     ctypes.byref(ret), None)  # IOCTL_STORAGE_GET_DEVICE_NUMBER
            return (d.DeviceType, d.DeviceNumber) if ok else None
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))

    want = devnum(f"\\\\.\\{str(root)[0]}:")
    if want is None:
        return False, "Could not read the Kindle drive. Is it still connected?"
    devinst = None
    hdev = sa.SetupDiGetClassDevsW(ctypes.byref(disk_guid), None, None, 0x12)  # PRESENT | DEVICEINTERFACE
    try:
        i = 0
        while devinst is None:
            ifd = IFACE(cbSize=ctypes.sizeof(IFACE))
            if not sa.SetupDiEnumDeviceInterfaces(ctypes.c_void_p(hdev), None, ctypes.byref(disk_guid), i, ctypes.byref(ifd)):
                break
            i += 1
            need = ctypes.c_ulong()
            sa.SetupDiGetDeviceInterfaceDetailW(ctypes.c_void_p(hdev), ctypes.byref(ifd), None, 0, ctypes.byref(need), None)
            buf = ctypes.create_string_buffer(need.value)
            ctypes.cast(buf, ctypes.POINTER(ctypes.c_ulong))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            info = DEVINFO(cbSize=ctypes.sizeof(DEVINFO))
            if sa.SetupDiGetDeviceInterfaceDetailW(ctypes.c_void_p(hdev), ctypes.byref(ifd), buf, need, None, ctypes.byref(info)):
                if devnum(ctypes.wstring_at(ctypes.addressof(buf) + 4)) == want:
                    parent = ctypes.c_ulong()
                    if cm.CM_Get_Parent(ctypes.byref(parent), info.DevInst, 0) == 0:
                        devinst = parent.value
    finally:
        sa.SetupDiDestroyDeviceInfoList(ctypes.c_void_p(hdev))
    if devinst is None:
        return False, "Could not find the Kindle's USB device. Use 'Safely Remove Hardware' in the taskbar."

    reasons = {2: "a program is using it", 4: "an open file is using it", 8: "a window is open on it",
               12: "it is still in use"}
    msg = ""
    for _ in range(3):
        veto, name = ctypes.c_int(0), ctypes.create_unicode_buffer(260)
        rc = cm.CM_Request_Device_EjectW(devinst, ctypes.byref(veto), name, 260, 0)
        if rc == 0 and veto.value == 0:
            for _ in range(20):
                if not os.path.exists(str(root)):
                    break
                time.sleep(0.25)
            return True, "Kindle ejected. You can unplug it."
        why = reasons.get(veto.value, f"code {veto.value}")
        msg = f"Windows refused to eject the Kindle: {why}" + (f" ({name.value})" if name.value else "")
        time.sleep(1)
    return False, msg + ". Close File Explorer windows on the Kindle, then try again."


# =========================================================================== window
def run_gui() -> None:
    import queue
    import threading
    import tkinter as tk
    import webbrowser
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"Kindle Books {__version__}")
    root.geometry("1000x580")
    q: queue.Queue = queue.Queue()
    plans: dict[str, Plan] = {}
    state: dict = {"kindle": None}

    bar = ttk.Frame(root, padding=(8, 8, 8, 2))
    bar.pack(fill="x")
    opts = ttk.Frame(root, padding=(8, 0, 8, 4))
    opts.pack(fill="x")
    status = ttk.Label(root, text="", padding=(8, 0), font=("TkDefaultFont", 10, "bold"))
    status.pack(fill="x")

    cols = ("file", "name", "action", "status")
    tree = ttk.Treeview(root, columns=cols, show="headings", height=10)
    for c, w, t in [("file", 290, "Book file"), ("name", 380, "Name on the Kindle (double-click to change)"),
                    ("action", 120, "What happens"), ("status", 180, "Status")]:
        tree.heading(c, text=t)
        tree.column(c, width=w, anchor="w")
    tree.pack(fill="both", expand=True, padx=8, pady=4)

    logbox = tk.Text(root, height=8, font=("Courier", 9), state="disabled", wrap="word")
    logbox.pack(fill="x", padx=8, pady=(0, 8))

    mode_var = tk.StringVar(value="koreader")
    overwrite_var = tk.BooleanVar(value=False)
    trash_var = tk.BooleanVar(value=True)

    def log(msg: str) -> None:
        q.put(("log", msg))

    def pump() -> None:
        while not q.empty():
            kind, *rest = q.get()
            if kind == "log":
                logbox.configure(state="normal")
                logbox.insert("end", rest[0] + "\n")
                logbox.see("end")
                logbox.configure(state="disabled")
            elif kind == "row":
                iid, values = rest
                if tree.exists(iid):
                    tree.item(iid, values=values)
                else:
                    tree.insert("", "end", iid=iid, values=values)
            elif kind == "busy":
                for b in (add_btn, send_btn, eject_btn):
                    b.configure(state="disabled" if rest[0] else "normal")
            elif kind == "call":
                rest[0]()
        root.after(150, pump)

    def target() -> Target | None:
        k = state["kindle"]
        if not k:
            return None
        return make_target(k, mode_var.get() if has_koreader(k) else "kindle")

    def refresh() -> None:
        kindles = find_kindles()
        state["kindle"] = kindles[0] if kindles else None
        k = state["kindle"]
        for w in (rb_ko, rb_ki):
            w.pack_forget()
        if k:
            if has_koreader(k):
                rb_ko.pack(side="left")
                rb_ki.pack(side="left", padx=(0, 12))
            status.configure(text=f"Kindle found: {k}  ->  books go to the {target().label}", foreground="dark green")
        else:
            status.configure(text="No Kindle found. Plug it in with a USB cable and wait until it shows "
                                  "the USB screen, then click Refresh.", foreground="dark red")
        for iid, pl in list(plans.items()):  # re-plan for the new target
            if k:
                replan(iid, pl.src)

    def replan(iid: str, src: Path) -> None:
        t = target()
        if not t:
            return
        pl = plan_file(src, t)
        plans[iid] = pl
        st = "ready" if pl.report.ok else "PROBLEM (see below)"
        if pl.report.ok and already_there(t.folder, pl.name):
            st = "already on the Kindle"
        act = "copy" if pl.action == "copy" else f"convert to {pl.out_ext[1:].upper()}"
        q.put(("row", iid, (src.name, pl.name, act, st)))
        for pr in pl.report.problems:
            log(f"PROBLEM {src.name}: {pr}")

    def add_files() -> None:
        paths = filedialog.askopenfilenames(title="Choose books", initialdir=str(downloads_folder()),
                                            filetypes=[("Books", BOOK_TYPES), ("All files", "*.*")])
        if not paths:
            return
        if not target():
            refresh()
        if not target():
            messagebox.showinfo("Kindle Books", "Connect the Kindle first, then add the books.")
            return

        def work() -> None:
            q.put(("busy", True))
            for p in paths:
                src = Path(p)
                q.put(("row", str(src), (src.name, "", "", "checking...")))
                try:
                    replan(str(src), src)
                except Exception as e:  # report it; never close the window
                    q.put(("row", str(src), (src.name, "", "", "ERROR")))
                    log(f"ERROR {src.name}: {e}")
            q.put(("busy", False))

        threading.Thread(target=work, daemon=True).start()

    def edit_name(event) -> None:
        iid = tree.identify_row(event.y)
        if not iid or tree.identify_column(event.x) != "#2" or iid not in plans:
            return
        x, y, w, h = tree.bbox(iid, "#2")
        ent = ttk.Entry(tree)
        ent.place(x=x, y=y, width=w, height=h)
        ent.insert(0, plans[iid].name)
        ent.focus_set()

        def done(_event=None) -> None:
            pl = plans[iid]
            text = ent.get().strip()
            if text.lower().endswith(pl.out_ext):
                text = text[: -len(pl.out_ext)]
            if safe_name(text):
                pl.name = safe_name(text) + pl.out_ext
                vals = list(tree.item(iid, "values"))
                vals[1] = pl.name
                tree.item(iid, values=vals)
            ent.destroy()

        ent.bind("<Return>", done)
        ent.bind("<FocusOut>", done)
        ent.bind("<Escape>", lambda _event: ent.destroy())

    def send_all() -> None:
        t = target()
        if not t:
            refresh()
            t = target()
        if not t:
            if kindle_without_drive():
                if messagebox.askyesno("Kindle Books", "Your Kindle is connected, but it is a newer model that does "
                                       "not show up as a drive, so this app cannot copy to it.\n\nUse Amazon's Send "
                                       "to Kindle instead (it accepts EPUB). Open the Send to Kindle page?"):
                    webbrowser.open(SEND_TO_KINDLE_URL)
            else:
                messagebox.showinfo("Kindle Books", "No Kindle found. Plug it in, wait for the USB screen, click Refresh.")
            return
        todo = [iid for iid in tree.get_children() if iid in plans]
        overwrite, trash = overwrite_var.get(), trash_var.get()

        def work() -> None:
            q.put(("busy", True))
            for iid in todo:
                pl = plans[iid]
                vals = list(tree.item(iid, "values"))
                vals[3] = "working..."
                q.put(("row", iid, tuple(vals)))
                try:
                    ok = send(pl, t, overwrite=overwrite, log=log)
                except Exception as e:
                    ok = False
                    log(f"ERROR {pl.src.name}: {e}")
                vals[3] = "ON THE KINDLE" if ok else "not sent (see below)"
                if ok and trash and in_downloads(pl.src):
                    if to_trash(pl.src):
                        vals[3] = "ON THE KINDLE (download trashed)"
                    else:
                        log(f"Could not move {pl.src.name} to the trash; it is still in Downloads.")
                q.put(("row", iid, tuple(vals)))
            log("Done. Click 'Eject Kindle' before you unplug it.")
            q.put(("busy", False))

        threading.Thread(target=work, daemon=True).start()

    def do_eject() -> None:
        k = state["kindle"]
        if not k:
            return

        def work() -> None:
            q.put(("busy", True))
            try:
                ok, msg = eject(k)
            except Exception as e:
                ok, msg = False, f"Eject failed: {e}"
            log(msg)
            q.put(("busy", False))
            q.put(("call", refresh))
            if not ok:
                q.put(("call", lambda: messagebox.showwarning("Eject Kindle", msg)))

        threading.Thread(target=work, daemon=True).start()

    def open_folder() -> None:
        t = target()
        if not t:
            return
        if IS_WIN:
            os.startfile(t.folder)  # noqa: S606
        else:
            subprocess.run(["open" if IS_MAC else "xdg-open", str(t.folder)])

    add_btn = ttk.Button(bar, text="Add books...", command=add_files)
    send_btn = ttk.Button(bar, text="Send to Kindle", command=send_all)
    eject_btn = ttk.Button(bar, text="Eject Kindle", command=do_eject)
    for b in (add_btn, send_btn, eject_btn):
        b.pack(side="left", padx=(0, 6))
    ttk.Button(bar, text="Refresh", command=refresh).pack(side="left", padx=(0, 6))
    ttk.Button(bar, text="Open Kindle folder", command=open_folder).pack(side="left", padx=(0, 6))
    ttk.Button(bar, text="Clear list", command=lambda: (tree.delete(*tree.get_children()), plans.clear())).pack(side="left")

    rb_ko = ttk.Radiobutton(opts, text="KOReader library", variable=mode_var, value="koreader", command=refresh)
    rb_ki = ttk.Radiobutton(opts, text="Kindle's own library", variable=mode_var, value="kindle", command=refresh)
    ttk.Checkbutton(opts, text="Replace books already on the Kindle", variable=overwrite_var).pack(side="right")
    ttk.Checkbutton(opts, text="Move sent books from Downloads to the trash",
                    variable=trash_var).pack(side="right", padx=12)
    tree.bind("<Double-1>", edit_name)

    if not (calibre_tool("ebook-convert")):
        log(f"Note: Calibre is not installed. EPUB books need it to go on a normal Kindle. Free download: {CALIBRE_URL}")
    refresh()
    root.after(150, pump)
    root.mainloop()


# =========================================================================== command line
def main(argv: list[str]) -> int:
    if sys.stdout is None:  # a windowed app build has no console
        sys.stdout = sys.stderr = open(os.devnull, "w")
    if not argv:
        run_gui()
        return 0
    if argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] == "--version":
        print(__version__)
        return 0
    mode, files = argv[0], [Path(a) for a in argv[1:]]
    kindles = find_kindles()
    if not kindles:
        print("No Kindle drive found." + (" A newer Kindle is connected without a drive; use Send to Kindle."
                                           if kindle_without_drive() else ""))
        if mode != "--check":
            return 2
    if mode == "--eject":
        ok, msg = eject(kindles[0])
        print(msg)
        return 0 if ok else 1
    t = make_target(kindles[0]) if kindles else Target(Path("."), "kindle", Path("documents"), set(KINDLE_KEEP), ".azw3")
    print(f"Target: {t.label if kindles else 'no Kindle (showing the plan for a normal Kindle)'}")
    rc = 0
    for f in files:
        pl = plan_file(f, t)
        print(f"{f.name}\n  -> {pl.name}  [{pl.action}]  {'OK' if pl.report.ok else 'PROBLEM'}")
        for n in pl.report.notes:
            print(f"     {n}")
        for p in pl.report.problems:
            print(f"     PROBLEM: {p}")
        if mode == "--send":
            rc |= 0 if send(pl, t) else 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
