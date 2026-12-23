from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Response, Request
import redis
import hashlib
import time

from .cache import pool
from .main import Job, get_devices, get_networks, getPing, getSnmp, getSnmpPorts, devicesAdapter, networkAdapter, getSnmpPortsSql, getSnmpSql, pingAdapter, psql_engine

def get_cache():
    return redis.Redis(connection_pool=pool)

jobs = {
    "devices": Job("devices", get_devices, 6, dump_adapter=devicesAdapter),
    "ping": Job("ping", getPing, 1, dump_adapter=pingAdapter),
    "snmp": Job("snmp", getSnmpSql if psql_engine else getSnmp, 5),
    "snmp:ports": Job("snmp:ports", getSnmpPortsSql if psql_engine else getSnmpPorts, 5),
    "networks": Job("networks", get_networks, 5, dump_adapter=networkAdapter),
}

@asynccontextmanager
async def lifespan(app: FastAPI):
    for _, job in jobs.items():
        job.start()

    yield

    # stop things before we shut down
    for _, job in jobs.items():
        job.stop()

app = FastAPI(lifespan=lifespan)

# Well above the slowest job: a device sync can take a couple of minutes
STALE_AFTER = 300

@app.get('/health')
def health(cache=Depends(get_cache)):
    now = time.time()
    stale = [name for name in jobs if now - int(cache.get(f"{name}:updated") or 0) > STALE_AFTER]
    if stale:
        raise HTTPException(status_code=503, detail=f"No successful run in {STALE_AFTER}s: {', '.join(stale)}")
    return {"ok": "ok"}

@app.post('/update/device/{device}')
async def update_device(device: str, request: Request, response: Response, cache=Depends(get_cache)):
    if not request.headers.get("If-None-Match"):
        raise HTTPException(status_code=400, detail="Set 'If-None-Match' to the etag value you currently have, so we know if we have to update or not")

    updated = cache.get("devices:updated")
    etag = None
    if updated is not None:
        etag = hashlib.md5(updated.encode("utf-8")).hexdigest()
        response.headers["etag"] = etag
    if request.headers.get("If-None-Match") == etag:
        raise HTTPException(status_code=304)
    jobs["devices"].add_now()
    return {"ok": "ok", "device": device}
