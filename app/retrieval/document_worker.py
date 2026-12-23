"""The child side of documents.py: parse one document from stdin and print it as JSON lines.

Run as `python -m retrieval.document_worker KIND PAGES SECONDS MEMORY`. Each line updates the
result; a line with `page` adds a page, so whatever was read before a crash or a kill still counts.
Startup is paid on every document, so import only what the kind needs."""

import json
import os
import resource
import sys
import time
from itertools import islice

MAX_CHARS = 8_000_000
OCR_WORKERS = 3
OCR_PIXELS = 6e6  # 200 dpi on a letter page is 3.7 million


def emit(**fields):
    sys.stdout.write(json.dumps(fields) + "\n")
    sys.stdout.flush()


def pdf_text(body: bytes, max_pages: int, _seconds: float):
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(body)
    meta = pdf.get_metadata_dict() or {}
    emit(title=(meta.get("Title") or "").strip() or None, author=(meta.get("Author") or "").strip() or None,
         published_at=None, pages=len(pdf))
    if outline := pdf_outline(pdf):
        emit(outline=outline)
    chars = 0
    for i in range(min(len(pdf), max_pages)):
        page = pdf[i]
        textpage = page.get_textpage()
        text = textpage.get_text_bounded().replace("\r\n", "\n").replace("\r", "\n").strip()
        textpage.close()
        page.close()
        emit(page=i + 1, text=text)
        chars += len(text)
        if chars > MAX_CHARS:
            raise MemoryError(f"it has more than {MAX_CHARS:,} characters")


def pdf_outline(pdf) -> list[tuple[int, str, int]]:
    """The file's own table of contents as (level, title, page)."""
    out = []
    try:
        for mark in islice(pdf.get_toc(max_depth=6), 2000):
            title, dest = " ".join(mark.get_title().split())[:120], mark.get_dest()
            page = dest.get_index() if dest else None
            if title and page is not None and 0 <= page < len(pdf):
                out.append((mark.level + 1, title, page + 1))
    except Exception:  # damaged bookmarks don't spoil the text
        pass
    return out


def pdf_ocr(body: bytes, max_pages: int, seconds: float):
    """The first pages of a scanned PDF, drawn by pdfium and read by the local tesseract binary."""
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    import pypdfium2 as pdfium

    deadline = time.monotonic() + seconds
    pdf = pdfium.PdfDocument(body)
    emit(pages=len(pdf))

    def image(i: int) -> bytes:
        page = pdf[i]
        w, h = page.get_size()
        bitmap = page.render(scale=min(200 / 72, (OCR_PIXELS / max(w * h, 1)) ** 0.5), grayscale=True)
        raw, width, height, stride = bytes(bitmap.buffer), bitmap.width, bitmap.height, bitmap.stride
        bitmap.close()
        page.close()
        rows = raw if stride == width else b"".join(raw[y * stride:y * stride + width] for y in range(height))
        return b"P5 %d %d 255\n" % (width, height) + rows

    def read(pgm: bytes) -> str:
        if (left := deadline - time.monotonic()) <= 0:
            return ""
        try:
            out = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "--dpi", "200"], input=pgm,
                                 capture_output=True, timeout=min(20.0, left))
        except (subprocess.TimeoutExpired, OSError):
            return ""
        return out.stdout.decode("utf-8", "replace").replace("\f", "").strip() if out.returncode == 0 else ""

    count = min(len(pdf), max_pages)
    with ThreadPoolExecutor(OCR_WORKERS) as pool:
        for start in range(0, count, OCR_WORKERS):  # pdfium is not thread-safe: draw here, read in parallel
            if time.monotonic() >= deadline:
                break
            batch = range(start, min(count, start + OCR_WORKERS))
            for i, text in zip(batch, pool.map(read, [image(i) for i in batch])):
                emit(page=i + 1, text=text)


def main(kind: str, pages: int, seconds: float):
    body = sys.stdin.buffer.read()
    if kind in ("pdf", "ocr"):
        (pdf_text if kind == "pdf" else pdf_ocr)(body, pages, seconds)
    else:
        from .content_documents import notebook_doc, office_doc
        emit(**(notebook_doc(body) if kind == "notebook" else office_doc(body, kind)))


if __name__ == "__main__":
    kind, pages, seconds, memory = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    # The parent kills this process on time; the CPU limit covers a parent that died first.
    resource.setrlimit(resource.RLIMIT_CPU, (int(seconds) + 5, int(seconds) + 5))
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass
    try:
        main(kind, pages, seconds)
    except MemoryError as e:
        emit(error="too_large", message=str(e) or "it needs too much memory")
    except Exception as e:  # a parser error is one failed URL
        emit(error="malformed_content", message=f"{type(e).__name__}: {str(e)[:160]}")
    else:
        emit(done=True)
    sys.stdout.flush()
    os._exit(0)  # skip interpreter teardown
