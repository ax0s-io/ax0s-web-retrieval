"""Office documents, EPUB books and notebooks as Markdown, using only the standard library and lxml.

These are untrusted archives: members are read by name into a fixed budget (a zip bomb stops at the
budget, whatever its headers claim), nothing is unpacked to disk, and XML with a DTD is refused, so
entities are never defined or expanded."""

import io
import json
import posixpath
import re
import zipfile
import zlib
from datetime import datetime, timedelta
from urllib.parse import unquote

import lxml.etree

ZIP_BUDGET = 48 * 1024 * 1024  # decompressed bytes read per document
ZIP_MEMBERS = 10_000
MAX_CELLS = 100_000
MAX_CHARS = 2_000_000
DTD = re.compile(rb"<!(?:DOCTYPE|ENTITY)", re.I)
NOTEBOOK = re.compile(rb'"nbformat"\s*:\s*\d')
KINDS = (("word/document.xml", "docx"), ("xl/workbook.xml", "xlsx"), ("ppt/presentation.xml", "pptx"),
         ("META-INF/container.xml", "epub"))


class DocumentError(ValueError):
    """The bytes are not a readable document of the kind they claim to be."""


class Archive:
    def __init__(self, body: bytes):
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(body))
        except (zipfile.BadZipFile, ValueError, OSError) as e:
            raise DocumentError(f"unreadable archive: {e}") from None
        if len(self.zip.namelist()) > ZIP_MEMBERS:
            raise DocumentError("the archive has too many members")
        self.names = set(self.zip.namelist())
        self.left = ZIP_BUDGET

    def read(self, name: str) -> bytes:
        try:
            with self.zip.open(name) as f:
                data = f.read(self.left + 1)
        except KeyError:
            return b""
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, zlib.error) as e:
            raise DocumentError(f"unreadable archive member: {type(e).__name__}") from None
        self.left -= len(data)
        if self.left < 0:
            raise MemoryError(f"the document expands past {ZIP_BUDGET // 2**20} MB")
        return data

    def xml(self, name: str):
        data = self.read(name)
        if not data:
            return None
        # Office XML never carries a DTD. UTF-16 parts would hide one from this check, so refuse those too.
        if DTD.search(data) or data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\0" in data[:64]:
            raise DocumentError("the document declares a DTD or uses an unsupported encoding")
        try:
            return lxml.etree.fromstring(data, lxml.etree.XMLParser(
                resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True, remove_pis=True))
        except lxml.etree.XMLSyntaxError as e:
            if not e.lineno:  # libxml2 reports a failed allocation this way
                raise MemoryError from None
            raise DocumentError(f"{name} is malformed: {str(e)[:60]}") from None

    def rels(self, part: str) -> dict[str, str]:
        """Relationship id -> archive path (or external URL) for one part."""
        folder, name = posixpath.split(part)
        tree = self.xml(f"{folder}/_rels/{name}.rels")
        out = {}
        for r in tree if tree is not None else ():
            target = r.get("Target") or ""
            out[r.get("Id")] = target if r.get("TargetMode") == "External" else (
                target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target)))
        return out


def zip_kind(body: bytes) -> str | None:
    """docx, xlsx, pptx or epub for a zip with that structure; None for any other archive.

    Member names are stored uncompressed, so this needs no archive parsing on the event loop."""
    return next((kind for name, kind in KINDS if name.encode() in body), None)


def is_notebook(body: bytes) -> bool:
    return body[:64].lstrip().startswith(b"{") and b'"cells"' in body and bool(NOTEBOOK.search(body))


def _name(node) -> str:
    return node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""


def _attr(node, name: str) -> str | None:
    return next((v for k, v in node.items() if k.rsplit("}", 1)[-1] == name), None)


def _child(node, *path):
    for name in path:
        node = next((c for c in node if _name(c) == name), None) if node is not None else None
    return node


def _all(node, name: str):
    return node.iter("{*}" + name)


def _table(rows: list[list[str]]) -> str:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    lines = ["| " + " | ".join(re.sub(r"\s+", " ", c).strip().replace("|", "\\|") for c in r + [""] * (width - len(r))) + " |" for r in rows]
    return "\n".join([lines[0], "|" + " --- |" * width, *lines[1:]])


def _runs(node) -> str:
    """Text of a Word or PowerPoint paragraph; deleted revisions (delText) are not text."""
    out = []
    for e in node.iter():
        name = _name(e)
        if name == "t":
            out.append(e.text or "")
        elif name in ("tab", "ptab"):
            out.append("\t" if _name(e.getparent()) == "r" else "")
        elif name in ("br", "cr"):
            out.append("\n")
        elif name == "noBreakHyphen":
            out.append("-")
    return "".join(out).strip()


def _docx(z: Archive) -> str:
    styles = {}
    if (tree := z.xml("word/styles.xml")) is not None:
        for s in _all(tree, "style"):
            label = _child(s, "name")
            styles[_attr(s, "styleId")] = (_attr(label, "val") or "").lower() if label is not None else ""
    parts = []

    def walk(node):
        for e in node:
            name = _name(e)
            if name == "p":
                if not (text := _runs(e)):
                    continue
                props = _child(e, "pPr")
                style = _child(props, "pStyle")
                style = styles.get(_attr(style, "val"), "") if style is not None else ""
                if style == "title" or (m := re.fullmatch(r"heading (\d)", style)):
                    text = "#" * (1 if style == "title" else min(6, int(m[1]))) + " " + " ".join(text.split())
                elif _child(props, "numPr") is not None or style.startswith("list"):
                    level = _child(props, "numPr", "ilvl")
                    depth = int(_attr(level, "val") or 0) if level is not None else 0
                    text = "  " * min(depth, 8) + "- " + text
                parts.append(text)
            elif name == "tbl":
                parts.append(_table([[" ".join(filter(None, map(_runs, _all(c, "p")))) for c in r if _name(c) == "tc"]
                                     for r in e if _name(r) == "tr"]))
            elif name in ("sdt", "sdtContent", "ins", "customXml", "body"):
                walk(e)

    tree = z.xml("word/document.xml")
    if tree is not None:
        walk(tree)
    for part, label in (("word/footnotes.xml", "Footnotes"), ("word/endnotes.xml", "Endnotes")):
        tree = z.xml(part)
        notes = [t for n in (tree if tree is not None else ()) if _attr(n, "type") is None and (t := _runs(n))]
        if notes:
            parts.append(f"## {label}")
            parts.extend(f"- {n}" for n in notes)
    # Consecutive list items belong to one list.
    text = "\n\n".join(p for p in parts if p)
    return re.sub(r"(?m)^(\s*- .*)\n\n(?=\s*- )", r"\1\n", text)


DATE_FORMATS = {*range(14, 23), 45, 46, 47}
QUOTED = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')


def _xlsx(z: Archive) -> tuple[str, str | None]:
    strings = []
    if (tree := z.xml("xl/sharedStrings.xml")) is not None:
        for si in tree:
            strings.append("".join(t.text or "" for t in _all(si, "t") if _name(t.getparent()) != "rPh"))
    dates = set()
    if (tree := z.xml("xl/styles.xml")) is not None:
        custom = {_attr(f, "numFmtId") for f in _all(tree, "numFmt")
                  if re.search(r"[ymdhs]", QUOTED.sub("", _attr(f, "formatCode") or ""), re.I)}
        xfs = _child(tree, "cellXfs")
        for i, xf in enumerate(xfs if xfs is not None else ()):
            fmt = _attr(xf, "numFmtId") or "0"
            if fmt in custom or (fmt.isdigit() and int(fmt) in DATE_FORMATS):
                dates.add(str(i))
    book, rels = z.xml("xl/workbook.xml"), z.rels("xl/workbook.xml")
    epoch = datetime(1899, 12, 30)
    if (pr := _child(book, "workbookPr")) is not None and _attr(pr, "date1904") in ("1", "true"):
        epoch = datetime(1904, 1, 1)

    def value(c) -> str:
        kind = c.get("t")
        if kind == "inlineStr":
            return "".join(t.text or "" for t in _all(c, "t"))
        v = _child(c, "v")
        raw = (v.text or "") if v is not None else ""
        try:
            if kind == "s":
                return strings[int(raw)]
            if kind == "b":
                return "TRUE" if raw == "1" else "FALSE"
            if raw and kind in (None, "n"):
                number = float(raw)
                if c.get("s") in dates:
                    when = (epoch + timedelta(days=number)).replace(microsecond=0)
                    return when.time().isoformat() if number < 1 else when.isoformat(sep=" ").removesuffix(" 00:00:00")
                return f"{number:.15g}"
        except (ValueError, IndexError, OverflowError):
            pass
        return raw

    parts, cells = [], 0
    sheets = _child(book, "sheets")
    for sheet in sheets if sheets is not None else ():
        if _attr(sheet, "state") in ("hidden", "veryHidden"):
            continue
        tree = z.xml(rels.get(_attr(sheet, "id"), ""))
        if tree is None:
            continue
        rows, cut = [], False
        for row in _all(tree, "row"):
            if cells > MAX_CELLS:
                cut = True
                break
            values: list[str] = []
            for c in _all(row, "c"):
                col = 0
                for ch in re.match(r"[A-Z]{0,3}", c.get("r") or "")[0]:
                    col = col * 26 + ord(ch) - 64
                values += [""] * min(col - 1 - len(values), 200)  # keep columns aligned across blanks
                values.append(value(c))
                cells += 1
            rows.append(values)
        parts.append(f"## {_attr(sheet, 'name')}\n\n{_table(rows)}" + ("\n\n[more rows not shown]" if cut else ""))
        if cut:
            return "\n\n".join(parts), f"{MAX_CELLS:,} cells"
    return "\n\n".join(parts), None


def _pptx(z: Archive) -> str:
    rels, parts = z.rels("ppt/presentation.xml"), []
    ids = _child(z.xml("ppt/presentation.xml"), "sldIdLst")
    for n, ref in enumerate(ids if ids is not None else (), 1):
        # Both `id` and `r:id` exist here; the relationship one is namespaced.
        part = rels.get(next((v for k, v in ref.items() if k.endswith("}id")), None), "")
        tree = z.xml(part)
        if tree is None:
            continue
        title, body = "", []
        for shape in tree.iter("{*}sp", "{*}tbl"):
            if _name(shape) == "tbl":
                body.append(_table([[_runs(c) for c in r if _name(c) == "tc"] for r in shape if _name(r) == "tr"]))
                continue
            kinds = {_attr(p, "type") for p in _all(shape, "ph")}
            lines = [t for p in _all(shape, "p") if (t := _runs(p))]
            if kinds & {"title", "ctrTitle"} and not title:
                title = " ".join(lines)
            elif not kinds & {"sldNum", "ftr", "dt"}:
                body.append("\n".join(f"- {t}" for t in lines) if len(lines) > 1 else "".join(lines))
        notes = next((p for p in z.rels(part).values() if "/notesSlides/" in p), None)
        if notes and (tree := z.xml(notes)) is not None:
            said = [t for s in _all(tree, "sp") if any(_attr(p, "type") == "body" for p in _all(s, "ph"))
                    for p in _all(s, "p") if (t := _runs(p))]
            if said:
                body.append("Notes: " + "\n".join(said))
        parts.append("\n\n".join([f"## Slide {n}" + (f": {' '.join(title.split())}" if title else ""), *filter(None, body)]))
    return "\n\n".join(parts)


def _epub(z: Archive) -> tuple[str, dict]:
    from .content_page import page_markdown

    container = z.xml("META-INF/container.xml")
    opf = next((_attr(r, "full-path") for r in _all(container, "rootfile")), "") or ""
    tree = z.xml(opf)
    if tree is None:
        raise DocumentError("the EPUB has no package file")
    meta = {_name(e): (e.text or "").strip() for e in reversed(list(_child(tree, "metadata")))} if _child(tree, "metadata") is not None else {}
    items = {i.get("id"): i.get("href") or "" for i in _all(tree, "item")}
    parts, size = [], 0
    for ref in _all(tree, "itemref"):
        name = posixpath.normpath(posixpath.join(posixpath.dirname(opf), unquote(items.get(ref.get("idref"), ""))))
        if ref.get("linear") == "no" or not (data := z.read(name)):
            continue
        # XHTML may carry a doctype, so it goes through the HTML parser, which expands no entities of its own.
        if text := page_markdown(re.sub(r"^\s*<\?xml[^>]*\?>", "", data.decode("utf-8", "replace")), "").strip():
            parts.append(text)
            size += len(text)
        if size > MAX_CHARS:
            break  # _office_doc cuts it and says so
    return "\n\n".join(parts), meta


def office_doc(body: bytes, kind: str) -> dict:
    try:
        return _office_doc(body, kind)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError) as e:  # DocumentError is a ValueError
        raise e if isinstance(e, DocumentError) else DocumentError(f"unexpected structure ({type(e).__name__})") from None


def _office_doc(body: bytes, kind: str) -> dict:
    z = Archive(body)
    meta: dict = {}
    limit = None
    if kind == "epub":
        text, meta = _epub(z)
    else:
        if kind == "xlsx":
            text, limit = _xlsx(z)
        else:
            text = {"docx": _docx, "pptx": _pptx}[kind](z)
        if (core := z.xml("docProps/core.xml")) is not None:
            meta = {_name(e): (e.text or "").strip() for e in core}
    if len(text) > MAX_CHARS:
        limit = f"{MAX_CHARS:,} characters"
    return {"title": meta.get("title") or None, "author": meta.get("creator") or None,
            "published_at": meta.get("date") or None, "updated_at": meta.get("modified") or None,
            "content": text[:MAX_CHARS],
            "cut": f"only the first {limit} of this file were read" if limit else None}


def notebook_doc(body: bytes) -> dict:
    """Jupyter cells in order: prose as written, code fenced, text outputs trimmed, images dropped."""
    try:
        nb = json.loads(body)
        cells = nb["cells"]
        meta = nb.get("metadata") or {}
        language = str((meta.get("language_info") or {}).get("name") or (meta.get("kernelspec") or {}).get("language") or "python")[:40]
        join = lambda v: "".join(v) if isinstance(v, list) else str(v or "")  # noqa: E731
        parts = []
        for cell in cells:
            source = join(cell.get("source")).strip()
            if cell.get("cell_type") != "code":
                parts.append(source)
                continue
            if source:
                parts.append(f"```{language}\n{source}\n```")
            for out in cell.get("outputs") or []:
                text = join(out.get("text") or (out.get("data") or {}).get("text/plain"))
                if out.get("output_type") == "error":
                    text = f"{out.get('ename')}: {out.get('evalue')}"
                if text := text.strip():
                    parts.append("Output:\n```\n" + (text if len(text) <= 2000 else text[:2000] + "\n[output trimmed]") + "\n```")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise DocumentError(f"not a readable notebook ({type(e).__name__})") from None
    text = "\n\n".join(p for p in parts if p)
    title = re.search(r"^#\s+(.+)$", text, re.M)
    return {"title": title[1].strip() if title and not text[:title.start()].count("```") % 2 else None, "content": text}
