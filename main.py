"""
Office-to-PDF conversion microservice.

A single FastAPI app that accepts an office document via multipart upload,
converts it to PDF using LibreOffice headless, and returns the PDF.

Key robustness measures:
  * Extension allow-list validation (HTTP 400 on unsupported types).
  * Per-request UUID temp dir, cleaned up after the response is sent.
  * Per-request LibreOffice user profile (-env:UserInstallation) so concurrent
    conversions don't corrupt a shared profile.
  * A process-wide lock to serialize conversions as a second safety net.
  * 120s subprocess timeout; HTTP 500 with stderr on failure.
  * Optional X-API-Key check, enabled only when API_KEY env var is set.
"""

import asyncio
import base64
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("converter")

# --- Configuration -----------------------------------------------------------

# Extensions we accept. Everything else gets a 400.
ALLOWED_EXTENSIONS = {
    ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
    ".csv", ".odt", ".ods", ".odp",
}

# Conversion timeout in seconds.
CONVERT_TIMEOUT = int(os.environ.get("CONVERT_TIMEOUT", "120"))

# Optional API key. If unset/empty, the X-API-Key check is skipped entirely.
API_KEY = os.environ.get("API_KEY") or None

# The libreoffice binary. `soffice` is the canonical name on Debian.
SOFFICE_BIN = os.environ.get("SOFFICE_BIN", "soffice")

# Serialize conversions. LibreOffice headless is historically flaky under
# concurrency; per-request profiles help, but the lock is a cheap guarantee.
_convert_lock = asyncio.Lock()

app = FastAPI(title="Office to PDF Converter", version="1.0.0")


# --- Auth --------------------------------------------------------------------

def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Reject the request when an API key is configured and the header
    doesn't match. No-op when API_KEY is unset."""
    if API_KEY is None:
        return
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


# --- Core conversion ---------------------------------------------------------

def _run_libreoffice(src: Path, out_dir: Path, profile_dir: Path) -> None:
    """Run a single headless conversion. Raises HTTPException on failure."""
    cmd = [
        SOFFICE_BIN,
        "--headless",
        "--norestore",
        "--nolockcheck",
        # Unique profile per call avoids shared-profile corruption.
        f"-env:UserInstallation=file://{profile_dir.as_posix()}",
        "--convert-to", "pdf",
        "--outdir", str(out_dir),
        str(src),
    ]
    logger.info("Running: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=CONVERT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=500,
            detail=f"Conversion timed out after {CONVERT_TIMEOUT}s",
        )

    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"LibreOffice conversion failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )


def _convert_to_pdf(upload_path: Path, work_dir: Path) -> Path:
    """Convert the uploaded file to PDF, returning the path to the PDF.

    LibreOffice names the output after the input stem, in --outdir.
    """
    out_dir = work_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = work_dir / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    _run_libreoffice(upload_path, out_dir, profile_dir)

    pdfs = list(out_dir.glob("*.pdf"))
    if not pdfs:
        raise HTTPException(
            status_code=500,
            detail="Conversion reported success but no PDF was produced",
        )
    return pdfs[0]


def _validate_and_prepare(file: UploadFile) -> str:
    """Validate the extension and return the PDF output filename."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported file type '{ext}'. "
                f"Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
            ),
        )
    # Preserve original name, swap extension for .pdf.
    return Path(file.filename).with_suffix(".pdf").name


async def _save_upload(file: UploadFile, work_dir: Path) -> Path:
    """Stream the upload to disk inside work_dir, returning its path."""
    dest = work_dir / Path(file.filename).name
    with dest.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
    return dest


# --- Routes ------------------------------------------------------------------

@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/convert", dependencies=[Depends(require_api_key)])
async def convert(
    file: UploadFile = File(...),
    response_mode: str = "file",
):
    """Convert an uploaded office file to PDF.

    response_mode:
      * "file"   (default) -> binary PDF download.
      * "base64"           -> JSON {filename, content_type, data} with the
                              PDF base64-encoded. Easier to consume in some
                              n8n workflows.
    """
    pdf_name = _validate_and_prepare(file)

    # Isolated temp dir per request; removed when we're done with it.
    work_dir = Path(tempfile.mkdtemp(prefix=f"conv-{uuid.uuid4().hex}-"))

    try:
        upload_path = await _save_upload(file, work_dir)

        async with _convert_lock:
            pdf_path = await asyncio.to_thread(_convert_to_pdf, upload_path, work_dir)

        if response_mode == "base64":
            data = base64.b64encode(pdf_path.read_bytes()).decode("ascii")
            # Safe to clean up immediately: we've read the bytes into memory.
            shutil.rmtree(work_dir, ignore_errors=True)
            return JSONResponse(
                {
                    "filename": pdf_name,
                    "content_type": "application/pdf",
                    "data": data,
                }
            )

        # Binary download. Defer cleanup until after the response is sent.
        return FileResponse(
            path=pdf_path,
            media_type="application/pdf",
            filename=pdf_name,
            background=BackgroundTask(shutil.rmtree, work_dir, ignore_errors=True),
        )
    except Exception:
        # On any failure, clean up now (the success path handles its own).
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


@app.on_event("startup")
async def prewarm() -> None:
    """Run one throwaway conversion so the first real request isn't slow.

    LibreOffice's first invocation builds caches and a user profile; doing it
    here keeps cold-start latency off the critical path.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="prewarm-") as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "prewarm.txt"
            sample.write_text("prewarm\n")
            out_dir = tmp_path / "out"
            out_dir.mkdir()
            profile_dir = tmp_path / "profile"
            profile_dir.mkdir()
            await asyncio.to_thread(_run_libreoffice, sample, out_dir, profile_dir)
        logger.info("LibreOffice pre-warm complete")
    except Exception as exc:  # never block startup on a prewarm failure
        logger.warning("LibreOffice pre-warm failed (continuing): %s", exc)
