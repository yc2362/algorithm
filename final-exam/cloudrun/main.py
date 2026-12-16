import hmac
import os

from fastapi import FastAPI, HTTPException, Request

app = FastAPI(title="Connection Test Server")

@app.get("/")
def read_root(request: Request):
    secret = os.environ.get("RELAY_API_KEY", "").encode()
    if len(secret) < 32:
        raise HTTPException(503, "Relay configuration unavailable")
    if not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(), secret):
        raise HTTPException(403, "Forbidden")
    return {
        "status": "ok",
        "message": "Connection successful!",
        "service": "final-exam"
    }

@app.get("/health")
def health_check():
    return {"status": "healthy"}

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
