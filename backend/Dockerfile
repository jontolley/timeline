FROM python:3.12-slim

WORKDIR /app

# glibc gives each thread (focus worker, FastAPI's threadpool) its own malloc
# arena, inflating RSS on the 512 MB Fly machine. Two is plenty here.
ENV MALLOC_ARENA_MAX=2

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
