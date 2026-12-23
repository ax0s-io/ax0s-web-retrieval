"""PDF, Office, EPUB and notebook parsing in capped child processes (see document_worker.py).

A small file can cost gigabytes or minutes to parse, and nothing inside a process can interrupt a
parser that is stuck on one page. Each child has a hard memory limit and a deadline, dies with the
request that wanted it, and is the first thing the kernel kills if the container runs short."""

import asyncio
import json
import os
import resource
import shutil
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from . import content

KINDS = ("docx", "xlsx", "pptx", "epub", "notebook")
# Two children at most, one per lane, so the worst case is 1 GB beside the gateway in its 2 GB container.
MEMORY = 512 * 1024 * 1024
WAIT = 60.0
SECONDS = 10.0
LARGE_PDF_SECONDS = 30.0
OCR_PAGES = 20
OCR_SECONDS = 45.0


class DocumentFailure(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def has_ocr() -> bool:
    return shutil.which("tesseract") is not None


class Documents:
    def __init__(self):
        self.lanes = {False: asyncio.Semaphore(1), True: asyncio.Semaphore(1)}

    @asynccontextmanager
    async def lane(self, *, slow: bool = False):
        """Ordinary documents queue in one lane; large PDFs and OCR in the other. Hold it from before
        a large download until the parse ends, so two large bodies are never in memory together."""
        try:
            async with asyncio.timeout(WAIT):
                await self.lanes[slow].acquire()
        except TimeoutError:
            raise DocumentFailure("busy", "too many documents are being read; try again shortly") from None
        try:
            yield
        finally:
            self.lanes[slow].release()

    async def parse(self, kind: str, body: bytes, *, pages: int = 0, seconds: float = SECONDS) -> dict:
        """Call inside `lane()`. With `stopped` set, the content is only the pages read before that."""
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "retrieval.document_worker", kind, str(pages), str(seconds), str(MEMORY),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True, cwd=Path(__file__).parents[1],
            env={**os.environ, "MALLOC_ARENA_MAX": "2", "OMP_THREAD_LIMIT": "1"})
        out, stopped = bytearray(), None

        async def feed():
            try:
                child.stdin.write(body)
                await child.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # it died first; the missing `done` line says so
            finally:
                child.stdin.close()

        feeding = asyncio.create_task(feed())
        try:
            async with asyncio.timeout(seconds + 1):
                while chunk := await child.stdout.read(1 << 16):
                    out += chunk
        except TimeoutError:
            stopped = "timeout", f"it took longer than {seconds:.0f} s"
        finally:  # also on cancellation
            feeding.cancel()
            try:
                os.killpg(child.pid, signal.SIGKILL)  # with any tesseract it started
            except ProcessLookupError:
                pass
            await child.wait()
        return await asyncio.to_thread(self._collect, bytes(out), stopped)

    @staticmethod
    def _collect(out: bytes, stopped: tuple[str, str] | None) -> dict:
        doc, texts, done = {}, [], False
        for line in out.split(b"\n")[:-1]:  # a line without its newline was cut short
            item = json.loads(line)
            if "page" in item:
                texts.append((item["page"], item["text"]))
            elif "error" in item:
                stopped = item["error"], item["message"]
            else:
                done = done or item.pop("done", False)
                doc.update(item)
        if not done and not stopped:
            stopped = "too_large", "the parser hit its memory limit or crashed"
        if stopped and not any(t for _, t in texts):
            raise DocumentFailure(*stopped)
        if texts:
            doc["content"] = "\n\n".join(f"[page {n}]\n{t}" for n, t in texts if t)
        doc.setdefault("content", "")
        if marks := doc.pop("outline", None):
            doc["outline"] = content.pdf_outline(doc["content"], marks)
        return {**doc, "read": len(texts), "stopped": stopped[1] if stopped else None}
