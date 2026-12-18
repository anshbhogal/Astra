FROM python:3.11-slim

WORKDIR /app

RUN python -m pip install --no-cache-dir --upgrade "pip>=26.3.1" "setuptools>=84.2.1" && \
    pip install --no-cache-dir "fastapi>=0.168.3,<1.0.0" "uvicorn>=0.34.0,<1.0.0" docker==7.1.0 httpx==0.28.1 "pydantic>=2.9.0,<3.0.0" pytest==8.3.5 coverage==7.6.10

COPY . /app

EXPOSE 8001

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
