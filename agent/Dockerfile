FROM python:3.12-slim
RUN useradd --system --uid 10001 pchome && mkdir /data && chown pchome /data
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir ".[nintendo,ps4]" && rm -rf /app/src
USER pchome
ENV DB_PATH=/data/pchome.sqlite PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('LISTEN_PORT','8080')+'/api/health',timeout=4)"
CMD ["python", "-m", "pchome_agent"]
