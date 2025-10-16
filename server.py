from fastapi import FastAPI, HTTPException, Depends
from fastapi.responses import RedirectResponse
from sqlalchemy import create_engine, Column, String, DateTime, Integer
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from pydantic import BaseModel, HttpUrl
from datetime import datetime
import os
import secrets
import string
from dotenv import load_dotenv

load_dotenv()

# Конфигурация базы данных
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://user:password@localhost:5432/shortener_db"
)

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# Модель базы данных
class URLModel(Base):
    __tablename__ = "urls"

    id = Column(Integer, primary_key=True, index=True)
    original_url = Column(String, nullable=False)
    short_code = Column(String, unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    clicks = Column(Integer, default=0)


# Создание таблиц
Base.metadata.create_all(bind=engine)


# Pydantic модели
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


# FastAPI приложение
app = FastAPI(
    title="URL Shortener API",
    description="API для создания коротких ссылок",
    version="1.0.0",
)


# Dependency для получения сессии БД
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Функция для генерации короткого кода
def generate_short_code(length: int = 6) -> str:
    """Генерирует случайный короткий код из букв и цифр"""
    characters = string.ascii_letters + string.digits
    return "".join(secrets.choice(characters) for _ in range(length))


# Эндпоинты
@app.get("/health")
async def health_check():
    """Проверка здоровья приложения"""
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
    """Создание короткой ссылки"""

    # Проверяем, не существует ли уже такой URL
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

    # Генерируем уникальный короткий код
    while True:
        short_code = generate_short_code()
        if not db.query(URLModel).filter(URLModel.short_code == short_code).first():
            break

    # Создаем запись в БД
    db_url = URLModel(original_url=str(url_data.original_url), short_code=short_code)
    db.add(db_url)
    db.commit()
    db.refresh(db_url)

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
    """Перенаправление на оригинальный URL"""

    url_record = db.query(URLModel).filter(URLModel.short_code == short_code).first()
    if not url_record:
        raise HTTPException(status_code=404, detail="Ссылка не найдена")

    # Увеличиваем счетчик кликов
    url_record.clicks += 1
    db.commit()

    return RedirectResponse(url=url_record.original_url, status_code=302)


@app.get("/stats/{short_code}", response_model=URLResponse)
async def get_url_stats(short_code: str, db: Session = Depends(get_db)):
    """Получение статистики по короткой ссылке"""

    url_record = db.query(URLModel).filter(URLModel.short_code == short_code).first()
    if not url_record:
        raise HTTPException(status_code=404, detail="Ссылка не найдена")

    base_url = os.getenv("BASE_URL", "https://yourdomain.com")
    return URLResponse(
        original_url=url_record.original_url,
        short_code=url_record.short_code,
        short_url=f"{base_url}/{url_record.short_code}",
        created_at=url_record.created_at,
        clicks=url_record.clicks,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
