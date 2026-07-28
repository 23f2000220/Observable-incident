from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse

import logic
from store import store

app = FastAPI()


@app.post("/v2/incidents")
async def post_incident(request: Request):
    body = await request.json()
    status_code, response = await logic.create_incident(
        store, body,
        incoming_traceparent=request.headers.get("traceparent"),
        incoming_tracestate=request.headers.get("tracestate"),
    )
    return JSONResponse(status_code=status_code, content=response)


@app.post("/v2/incidents/{run_id}/receipts")
async def post_receipt(run_id: str, request: Request):
    body = await request.json()
    status_code, response = await logic.handle_receipt(store, run_id, body)
    return JSONResponse(status_code=status_code, content=response)


@app.get("/v2/incidents/{run_id}")
async def get_incident(run_id: str):
    response = await logic.get_incident(store, run_id)
    return JSONResponse(status_code=200, content=response)


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    # Never echo back request bodies / sensitive fields in errors.
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
