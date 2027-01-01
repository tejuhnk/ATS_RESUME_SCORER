import logging
import threading
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.core.config import(
    ALLOWED_ORIGINS, 
    APP_DESCRIPTION, 
    APP_TITLE, 
    APP_VERSION, 
    SPACY_MODEL_PRIMARY, 
    SPACY_MODEL_SECONDARY, SENTENCE_TRANSFORMER_MODEL
)
from backend.api.routes import router

logger=logging.getLogger('ats_resume_scorer')


class _LazySpacy:
    """Loads the spaCy pipeline on first use; auth/history/PDF requests skip it.

    Keeps a single shared instance behind a lock, so concurrent requests never
    load duplicate models. Attribute access (e.g. `.pipe_names`) and calls
    (`nlp(text)`) both trigger the one-time load.
    """

    def __init__(self, model_names):
        self._names = tuple(model_names)
        self._model = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    import spacy
                    last_error = None
                    for name in self._names:
                        try:
                            self._model = spacy.load(name)
                            logger.info(f'Loaded spaCy model {name} (lazy)')
                            break
                        except OSError as exc:
                            last_error = exc
                            logger.warning(f'spaCy model {name} unavailable: {exc}')
                    if self._model is None:
                        raise last_error
        return self._model

    def __call__(self, text):
        return self._load()(text)

    def __getattr__(self, item):
        return getattr(self._load(), item)


class _LazyEmbedder:
    """Loads the Sentence Transformer (and PyTorch) only when encoding is needed.

    Requests that never embed text — health checks, authentication, history,
    PDF generation — therefore run without paying torch's memory footprint.
    """

    def __init__(self, model_name: str):
        self._model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from sentence_transformers import SentenceTransformer
                    self._model = SentenceTransformer(self._model_name)
                    logger.info(f'Loaded SentenceTransformer {self._model_name} (lazy)')
        return self._model

    def __getattr__(self, item):
        return getattr(self._load(), item)


@asynccontextmanager
async def lifespan(app:FastAPI):
    logger.info('Starting ATS Resume Analyzer API...')

    # Models load lazily on first analysis request. Keeping them out of the
    # startup path keeps cold-start RSS low on memory-constrained CPU hosts
    # (Render 512 MiB) and leaves auth/history/PDF requests model-free.
    app.state.nlp = _LazySpacy((SPACY_MODEL_PRIMARY, SPACY_MODEL_SECONDARY))
    app.state.embedder = _LazyEmbedder(SENTENCE_TRANSFORMER_MODEL)
    logger.info(f'Lazy spaCy models configured: {SPACY_MODEL_PRIMARY} / {SPACY_MODEL_SECONDARY}')
    logger.info(f'Lazy SentenceTransformer configured: {SENTENCE_TRANSFORMER_MODEL}')

    logger.info('API is ready to serve requests.')

    yield

    logger.info('shutting down the api!!')

app=FastAPI(
    title=APP_TITLE, 
    description=APP_DESCRIPTION, 
    version=APP_VERSION, 
    lifespan=lifespan,
    docs_url='/docs',
    redoc_url='/redoc'
)

app.add_middleware(
    CORSMiddleware, 
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True, 
    allow_methods     = ['*'],
    allow_headers     = ['*'],

)

app.include_router(router)

@app.get('/')
async def root():
    return {
        'name':      'ATS Resume Analyzer API',
        'version':   '2.0.0',
        'endpoints': {
            'POST   /api/v1/analyze-resume': 'Analyze a resume',
            'GET    /api/v1/history':        'Get user history',
            'DELETE /api/v1/history/:id':    'Delete a history entry',
            'GET    /api/v1/health':         'Health check',
            'POST   /api/v1/generate-pdf':   'Generate PDF report from data',
        },
    }

if __name__=='__main__':
    import uvicorn
    uvicorn.run(
        'backend.main:app',
        host    = '0.0.0.0',
        port    = 8000,
        reload  = True,    # Auto-restart on code changes (dev only)
    )
