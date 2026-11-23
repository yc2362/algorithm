from fastapi import FastAPI

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/")
def index():
    return {"ok": True, "service": "espresso-ai", "status": "placeholder"}


@app.get("/health")
def health():
    return {"ok": True}
