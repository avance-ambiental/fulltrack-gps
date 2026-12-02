FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY fulltrack.py server.py ./
# /data guarda a senha digitada na página de configuração (monte um volume aqui)
RUN mkdir -p /data && chown nobody /data && chmod 700 /data
VOLUME /data
ENV PYTHONUNBUFFERED=1 CRED_FILE=/data/credenciais.json
EXPOSE 8000
USER nobody
CMD ["python", "server.py"]
