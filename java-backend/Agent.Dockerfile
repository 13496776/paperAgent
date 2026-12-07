FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY corecoder ./corecoder
RUN pip install --no-cache-dir torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu && pip install --no-cache-dir '.[web,papers]'
RUN useradd --system --uid 10001 --create-home agent && mkdir /data && chown -R 10001:0 /data /app/corecoder
USER agent
EXPOSE 8000
CMD ["uvicorn", "corecoder.web:app", "--host", "0.0.0.0", "--port", "8000"]
