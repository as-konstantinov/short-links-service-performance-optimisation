import asyncio
import json
import os
import secrets
import string
from datetime import datetime

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, HttpUrl
from sqlalchemy import Column, DateTime, Integer, String, create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# 🔴 redis (async, pooled)
import redis.asyncio as redis

load_dotenv()

# -------------------------------------------------
# Environment & external services
# -------------------------------------------------
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://user:password@localhost:5432/shortener_db"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")  # 🔴 redis
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))  # 🔴 redis
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "300"))  # 🔴 redis
MAX_REDIS_CONNECTIONS = int(os.getenv("REDIS_POOL_SIZE", "20"))  # 🔴 redis

# DB -------------------------------------------------------------------------
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class URLModel(Base):
    __tablename__ = "urls"
    id = Column(Integer, primary_key=True, index=True)
    original_url = Column(String, nullable=False)
    short_code = Column(String, unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    clicks = Column(Integer, default=0)


Base.metadata.create_all(bind=engine)

# -------------------------------------------------
# Redis: build a reusable async connection-pool client
# -------------------------------------------------
redis_pool: redis.ConnectionPool | None = None  # set on startup
redis_client: redis.Redis | None = None  # set on startup


# -------------------------------------------------
# Pydantic
# -------------------------------------------------
class URLCreate(BaseModel):
    original_url: HttpUrl


class URLResponse(BaseModel):
    original_url: str
    short_code: str
    short_url: str
    created_at: datetime
    clicks: int

    class Config:
        from_attributes = True


# -------------------------------------------------
# FastAPI
# -------------------------------------------------
app = FastAPI(
    title="URL Shortener API",
    description="API для создания коротких ссылок",
    version="1.0.0",
)


# -------------------------------------------------
# Helpers
# -------------------------------------------------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def generate_short_code(length: int = 6) -> str:
    return "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(length)
    )


# 🔴 redis – cache keys helpers
def _clicks_key(code: str) -> str:
    return f"url:{code}:clicks"


def _url_key(code: str) -> str:
    return f"url:{code}:data"


# -------------------------------------------------
# Background sync: flush cached click counts
# -------------------------------------------------
async def _sync_clicks_async():
    assert redis_client  # mypy/IDE hint
    while True:
        print("Running background sync task")
        await asyncio.sleep(SYNC_INTERVAL)
        keys = await redis_client.keys("url:*:clicks")
        if not keys:
            continue
        with SessionLocal() as db:
            for k in keys:
                # k format: url:<code>:clicks
                code = k.split(":")[1]
                cached_clicks_raw = await redis_client.get(k)
                cached_clicks = int(cached_clicks_raw or 0)
                if cached_clicks:
                    row = db.query(URLModel).filter(URLModel.short_code == code).first()
                    if row:
                        row.clicks += cached_clicks
                        db.add(row)
                        db.commit()
                await redis_client.delete(k)


# -------------------------------------------------
# Application lifespan: create & close pool
# -------------------------------------------------
@app.on_event("startup")
async def startup_event() -> None:
    global redis_pool, redis_client

    # 1. Build a pool with a max connection limit
    redis_pool = redis.ConnectionPool.from_url(
        REDIS_URL,
        max_connections=MAX_REDIS_CONNECTIONS,
        decode_responses=True,
    )

    # 2. Build a client bound to that pool
    redis_client = redis.Redis(connection_pool=redis_pool)  # type: ignore[arg-type]

    # 3. Launch background syncing coroutine
    asyncio.create_task(_sync_clicks_async())


@app.on_event("shutdown")
async def shutdown_event() -> None:
    # Close client and pool gracefully
    if redis_client:
        await redis_client.aclose()
    if redis_pool:
        await redis_pool.aclose()


# -------------------------------------------------
# End-points
# -------------------------------------------------
@app.get("/health")
async def health_check():
    return {"status": "healthy", "timestamp": datetime.utcnow()}


@app.get("/")
async def root():
    return {
        "message": "URL Shortener API",
        "version": "1.0.0",
        "endpoints": {
            "create": "POST /shorten",
            "redirect": "GET /{short_code}",
            "stats": "GET /stats/{short_code}",
        },
    }


@app.post("/shorten", response_model=URLResponse)
async def create_short_url(url_data: URLCreate, db: Session = Depends(get_db)):
    existing_url = (
        db.query(URLModel)
        .filter(URLModel.original_url == str(url_data.original_url))
        .first()
    )
    if existing_url:
        base_url = os.getenv("BASE_URL", "https://yourdomain.com")
        return URLResponse(
            original_url=existing_url.original_url,
            short_code=existing_url.short_code,
            short_url=f"{base_url}/{existing_url.short_code}",
            created_at=existing_url.created_at,
            clicks=existing_url.clicks,
        )

    while True:
        short_code = generate_short_code()
        if not db.query(URLModel).filter(URLModel.short_code == short_code).first():
            break

    db_url = URLModel(original_url=str(url_data.original_url), short_code=short_code)
    db.add(db_url)
    db.commit()
    db.refresh(db_url)

    # 🔴 caching a key in redis
    await redis_client.setex(  # type: ignore[func-returns-value]
        _url_key(short_code),
        CACHE_TTL,
        json.dumps(
            {
                "original_url": db_url.original_url,
                "created_at": db_url.created_at.isoformat(),
            }
        ),
    )

    base_url = os.getenv("BASE_URL", "https://yourdomain.com")
    return URLResponse(
        original_url=db_url.original_url,
        short_code=db_url.short_code,
        short_url=f"{base_url}/{db_url.short_code}",
        created_at=db_url.created_at,
        clicks=db_url.clicks,
    )


@app.get("/{short_code}")
async def redirect_to_url(short_code: str, db: Session = Depends(get_db)):
    # 🔴 attempting to retrieve data from redis
    cache_key = _url_key(short_code)
    cached = await redis_client.get(cache_key)  # type: ignore[attr-defined]
    if cached:
        data = json.loads(cached)
        await redis_client.incr(_clicks_key(short_code))  # type: ignore[attr-defined]
        return RedirectResponse(url=data["original_url"], status_code=302)

    url_record = db.query(URLModel).filter(URLModel.short_code == short_code).first()
    if not url_record:
        raise HTTPException(status_code=404, detail="Ссылка не найдена")

    # 🔴 caching a data in redis
    await redis_client.setex(  # type: ignore[func-returns-value]
        cache_key,
        CACHE_TTL,
        json.dumps(
            {
                "original_url": url_record.original_url,
                "created_at": url_record.created_at.isoformat(),
            }
        ),
    )
    await redis_client.incr(_clicks_key(short_code))  # type: ignore[attr-defined]

    return RedirectResponse(url=url_record.original_url, status_code=302)


@app.get("/stats/{short_code}", response_model=URLResponse)
async def get_url_stats(short_code: str, db: Session = Depends(get_db)):
    url_record = db.query(URLModel).filter(URLModel.short_code == short_code).first()
    if not url_record:
        raise HTTPException(status_code=404, detail="Ссылка не найдена")

    # 🔴 retrieving data from redis
    pending_raw = await redis_client.get(_clicks_key(short_code))  # type: ignore[attr-defined]
    pending = int(pending_raw or 0)
    total_clicks = url_record.clicks + pending

    base_url = os.getenv("BASE_URL", "https://yourdomain.com")
    return URLResponse(
        original_url=url_record.original_url,
        short_code=url_record.short_code,
        short_url=f"{base_url}/{url_record.short_code}",
        created_at=url_record.created_at,
        clicks=total_clicks,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
