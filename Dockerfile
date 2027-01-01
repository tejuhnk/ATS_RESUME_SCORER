# Hugging Face Docker Space — ATS Resume Scorer (FastAPI backend only).
#
# HF Spaces run this image as-is and expect the app to listen on 0.0.0.0:7860.
# Secrets configured in the Space (SUPABASE_*, GROQ_API_KEY) are injected as
# environment variables at runtime; nothing secret is baked into the image.

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/home/user/.cache/huggingface \
    SENTENCE_TRANSFORMERS_HOME=/home/user/.cache/huggingface

# System libraries required by WeasyPrint (pango/cairo/gdk-pixbuf/ffi),
# python-magic (libmagic), font rendering, and file-type detection.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        libffi-dev \
        libmagic1 \
        file \
        shared-mime-info \
        fontconfig \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# HF Spaces recommends running as a non-root user with UID 1000.
RUN useradd -m -u 1000 user

WORKDIR /app

# Python dependencies first so Docker layer caching works on code-only changes.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# spaCy models: small model is the memory-lean default; md stays available for
# hosts that opt in via SPACY_MODEL=en_core_web_md.
RUN python -m spacy download en_core_web_md && python -m spacy download en_core_web_sm

# Pre-download the Sentence Transformer model so the Space does not need to
# fetch it on first boot; cache lives under the UID-1000 user's home.
RUN HOME=/home/user python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')" \
    && chown -R user:user /home/user

# Application code (backend package only — frontend/notebooks are excluded).
COPY backend ./backend
RUN mkdir -p /app/backend/logs && chown -R user:user /app

USER user

EXPOSE 7860

# Health endpoint: GET /api/v1/health (public, no auth required).
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "7860"]
