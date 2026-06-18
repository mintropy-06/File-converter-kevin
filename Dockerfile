FROM python:3.11-slim

# Install only the LibreOffice components we need to keep the image small.
# - libreoffice-calc   -> .xls .xlsx .csv .ods
# - libreoffice-writer -> .doc .docx .odt
# - libreoffice-impress-> .ppt .pptx .odp
# fonts-dejavu-core gives reasonable default fonts so output isn't blank/boxed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-calc \
        libreoffice-writer \
        libreoffice-impress \
        fonts-dejavu-core \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

# Conversion temp files live here; HOME must be writable for LibreOffice.
ENV HOME=/tmp
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# Single worker: conversions are serialized by a lock anyway, and LibreOffice
# is memory-hungry. Scale horizontally with more containers if needed.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
