"""Minimal budget service for the hello pilot: the grant route and the opt-in gateway only.

Run with ``uvicorn src.pilot_app:app --host 127.0.0.1``. It opens no treasury
database and touches no financial account.
"""

from fastapi import FastAPI

from src.api.pilot_gateway import install
from src.api.resource_budget_routes import router

app = FastAPI(title="Matrix Treasury budget pilot")
app.include_router(router)
PILOT_ENABLED = install(app)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "pilot": PILOT_ENABLED}
