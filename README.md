---
title: ATS Resume Scorer Backend
emoji: 🎯
colorFrom: indigo
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
---

# ATS Resume Scorer

A web app that scores how well a resume matches a job description and returns actionable feedback. Built with FastAPI + Streamlit, using spaCy and Sentence Transformers for NLP and the Groq API for LLM-generated suggestions.

## What it does

1. Upload a resume (PDF / DOC / DOCX) and paste a job description.
2. The backend parses the resume, extracts skills and experience, and compares them to the JD using semantic similarity.
3. You get an ATS score, a breakdown by category (formatting, keywords, content, skill validation, ATS compatibility), and LLM-written suggestions for what to improve.
4. Past analyses are saved to your account so you can revisit them.

## Tech stack

- **Frontend:** Streamlit
- **Backend:** FastAPI (Python)
- **NLP:** spaCy (`en_core_web_md`), Sentence Transformers (`all-MiniLM-L6-v2`)
- **LLM:** Groq API (Llama 3)
- **Auth + Database:** Supabase (email/password authentication)
- **PDF report export:** WeasyPrint + Jinja2

## Project structure

```
ATS_SCORER/
├── backend/              FastAPI app, NLP services, API routes
├── frontend/             Streamlit app, views, components
├── jupyter notebooks/    Research and dataset prep (not used at runtime)
├── ml model/             Exported ML artifacts
├── requirements.txt      Combined backend + frontend dependencies
└── .env.example          Template for environment variables
```

## Setup

### 1. Clone and create a virtual environment

```bash
git clone <repo-url>
cd ATS_SCORER
python -m venv venv
source venv/bin/activate         # Windows: venv\Scripts\activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
python -m spacy download en_core_web_sm    # default; use en_core_web_md for higher accuracy
```

WeasyPrint needs system libraries on Linux:

```bash
# Fedora
sudo dnf install -y cairo pango gdk-pixbuf2 libffi

# Debian / Ubuntu
sudo apt install -y libcairo2 libpango-1.0-0 libpangoft2-1.0-0 libffi-dev
```

### 3. Configure environment variables

Copy the template and fill in your keys:

```bash
cp .env.example .env
```

You need:

- A **Supabase** project — grab `SUPABASE_URL`, `SUPABASE_KEY` (service role), and `SUPABASE_ANON_KEY` from Project Settings → API. Authentication is email/password: users register and sign in with those credentials against Supabase Auth.
- A **Groq** API key from [console.groq.com](https://console.groq.com).

The Streamlit frontend also reads Supabase config from `frontend/.streamlit/secrets.toml`. Copy `secrets.toml.example` to `secrets.toml` and fill it in.

### 4. Run the backend

From the project root:

```bash
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```

The API is now at `http://localhost:8000`.

### 5. Run the frontend

In a new terminal (with the venv activated):

```bash
streamlit run frontend/streamlit_app.py
```

The app opens at `http://localhost:8501`.

## Notes for students

- **Never commit `.env` or `secrets.toml`** — they hold API keys. Both are in `.gitignore`; check before you push.
- The first run downloads the Sentence Transformer model (~80 MB). It's cached afterwards.
- If you don't have a Groq key yet, the scoring still works — only the LLM suggestions section will be empty.
- `jupyter notebooks/` and `ml model/` are for experimentation and aren't required to run the app.

## Deployment — Hugging Face Docker Space (backend only)

The FastAPI backend ships as a Docker Space. The `Dockerfile` at the repo root builds an image based on `python:3.11-slim` that installs the WeasyPrint system libraries (pango, cairo, gdk-pixbuf, ffi), libmagic, fonts, the `en_core_web_md` spaCy model, and pre-downloads the `all-MiniLM-L6-v2` Sentence Transformer. The app listens on `0.0.0.0:7860`, which matches `app_port` in this README's Space metadata.

**Space Secrets (set in Settings → Variables and secrets):**

| Variable | Required | Purpose |
|---|---|---|
| `SUPABASE_URL` | yes | Supabase project URL — JWT JWKS verification, Auth introspection, DB REST |
| `SUPABASE_ANON_KEY` | yes | Supabase publishable key — Auth calls |
| `SUPABASE_KEY` | yes | Supabase service key — history table writes/reads |
| `GROQ_API_KEY` | yes | Groq LLM suggestions |
| `SUPABASE_JWT_SECRET` | optional | Only needed if Supabase issues legacy HS256 tokens |
| `SENTENCE_TRANSFORMER_MODEL` | optional | Override the embedding model (defaults to `all-MiniLM-L6-v2`) |
| `SPACY_MODEL` | optional | Override the spaCy model (defaults to memory-lean `en_core_web_sm`; `en_core_web_md` needs the larger model installed) |

No `.env` file, key, or token is copied into the image (see `.dockerignore`); everything sensitive arrives as runtime environment variables from the Space. A public liveness probe is available at `GET /api/v1/health`.

**Local Docker commands:**

```bash
docker build -t resume-scorer-backend .
docker run --rm -p 7860:7860 resume-scorer-backend          # health check only
docker run --rm -p 7860:7860 \
  -e SUPABASE_URL=... -e SUPABASE_ANON_KEY=... -e SUPABASE_KEY=... -e GROQ_API_KEY=... \
  resume-scorer-backend                                       # full functionality
# then: curl http://localhost:7860/api/v1/health
```

Note for browser-based frontends: the backend's CORS allowlist (`backend/core/config.py`) currently lists the Streamlit Cloud app URL; server-side calls (like the Streamlit frontend's `requests` calls) are unaffected by CORS.
