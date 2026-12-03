FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gerar_mapas.py .
# Baixa o mapa de ruas (OpenStreetMap) na instalação; se falhar, o mapa ao vivo segue sem as ruas
RUN python gerar_mapas.py || true
RUN mkdir -p /app/mapas && chown -R nobody /app/mapas
COPY fulltrack.py server.py rotafacil.py app.py mapa.html painel.html ./
# /data guarda a senha digitada na página de configuração (monte um volume aqui)
RUN mkdir -p /data && chown nobody /data && chmod 700 /data
VOLUME /data
ENV PYTHONUNBUFFERED=1 CRED_FILE=/data/credenciais.json
EXPOSE 8000
USER nobody
CMD ["python", "app.py"]
