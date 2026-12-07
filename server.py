"""Conector MCP "FULLTRACK - GPS" (somente leitura) para o Rota Fácil / claude.ai.

Publica ferramentas que leem posições, trajetos e cercas da Fulltrack.
Nenhuma ferramenta envia comando, bloqueia veículo ou altera cadastro.

Variáveis de ambiente (ver .env.example):
  FULLTRACK_USER, FULLTRACK_PASSWORD   opcionais: a senha pode ser digitada na página /config/<MCP_SECRET>
  CRED_FILE                            onde a senha digitada fica guardada (padrão /data/credenciais.json)
  MCP_SECRET                           trecho secreto do endereço do conector
  FULLTRACK_BASE_URL, CACHE_SECONDS, HOST, PORT   opcionais
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from fulltrack import BR, Fulltrack, FulltrackError, lista, norm_placa, normaliza_posicao, para_timestamp

import re

# Só letras e números no endereço (o Render pode gerar a chave com / + =).
SECRET = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("MCP_SECRET", ""))[:64]
if len(SECRET) < 24:
    raise SystemExit("Defina MCP_SECRET com pelo menos 24 caracteres aleatórios (ex.: openssl rand -hex 24).")
BASE_URL = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL") or "").rstrip("/")

mcp = FastMCP(
    "FULLTRACK - GPS",
    instructions=(
        "Rastreamento da frota Avance/Waste pela Fulltrack, somente leitura. "
        "Use posicoes-atuais-tool para a última posição de cada veículo (placa, lat/lng, velocidade, "
        "ignição, data do GPS); trajeto-veiculo-tool para o caminho num período; passagens-cerca-tool "
        "para entradas e saídas de cercas (base, clientes, aterro); cercas-tool e pontos-referencia-tool "
        "para os locais cadastrados. Datas em horário de Brasília."
    ),
    host=os.environ.get("HOST", "0.0.0.0"),
    port=int(os.environ.get("PORT", "8000")),
    stateless_http=True,
)
mcp.settings.streamable_http_path = f"/mcp/{SECRET}"

ft = Fulltrack()
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


async def _get(path: str, params: dict | None = None) -> Any:
    try:
        return await anyio.to_thread.run_sync(lambda: ft.get(path, params))
    except FulltrackError as e:
        raise ValueError(str(e)) from e


def _agora() -> str:
    return datetime.now(BR).isoformat(timespec="seconds")


@mcp.tool(name="posicoes-atuais-tool", annotations=RO,
          description="Última posição de todos os veículos rastreados (ou só das placas pedidas): "
                      "placa, vehicle_id, lat, lng, velocidade_kmh, ignicao_ligada, data_gps, endereço, "
                      "motorista, cerca atual e link do Google Maps. Atualiza a cada ~25 s.")
async def posicoes_atuais(placas: list[str] | None = None) -> dict:
    regs = [normaliza_posicao(x) for x in lista(await _get("/events/all", {"fence": 1}))]
    if placas:
        want = {norm_placa(p) for p in placas}
        regs = [r for r in regs if r["placa"] in want]
    regs.sort(key=lambda r: r["placa"] or "")
    return {"consultado_em": _agora(), "total": len(regs), "veiculos": regs}


@mcp.tool(name="posicao-veiculo-tool", annotations=RO,
          description="Última posição de um veículo pelo vehicle_id da Fulltrack.")
async def posicao_veiculo(vehicle_id: str) -> dict:
    p = await _get(f"/events/single/id/{vehicle_id}", {"fence": 1})
    regs = lista(p)
    item = regs[0] if regs else (p if isinstance(p, dict) else {})
    return {"consultado_em": _agora(), "veiculo": normaliza_posicao(item)}


@mcp.tool(name="trajeto-veiculo-tool", annotations=RO,
          description="Pontos de GPS de um veículo entre inicio e fim (ex.: '2026-12-02 06:00' e "
                      "'2026-12-02 12:00', horário de Brasília). Reduz para no máximo max_pontos pontos.")
async def trajeto_veiculo(vehicle_id: str, inicio: str, fim: str, max_pontos: int = 400) -> dict:
    b, e = para_timestamp(inicio), para_timestamp(fim)
    pts = [normaliza_posicao(x) for x in lista(await _get(f"/events/interval/id/{vehicle_id}/begin/{b}/end/{e}"))]
    pts = [p for p in pts if p["lat"] is not None and p["lng"] is not None]
    pts.sort(key=lambda p: p["data_gps"] or "")
    total = len(pts)
    if max_pontos and total > max_pontos:
        passo = total / max_pontos
        pts = [pts[int(i * passo)] for i in range(max_pontos - 1)] + [pts[-1]]
    campos = ("data_gps", "lat", "lng", "velocidade_kmh", "ignicao_ligada", "cerca")
    return {"vehicle_id": vehicle_id, "inicio": inicio, "fim": fim, "total_pontos": total,
            "pontos": [{k: p[k] for k in campos} for p in pts]}


@mcp.tool(name="passagens-cerca-tool", annotations=RO,
          description="Entradas e saídas do veículo nas cercas (base, clientes, aterro, Waste Conde) "
                      "entre inicio e fim. É a fonte para medir saída da base, chegada/saída do cliente "
                      "e chegada ao destino sem o motorista marcar.")
async def passagens_cerca(vehicle_id: str, inicio: str, fim: str) -> dict:
    b, e = para_timestamp(inicio), para_timestamp(fim)
    regs = lista(await _get(f"/fence/vehicle/id/{vehicle_id}/initial/{b}/final/{e}"))
    return {"vehicle_id": vehicle_id, "inicio": inicio, "fim": fim, "total": len(regs), "passagens": regs}


@mcp.tool(name="veiculos-rastreador-tool", annotations=RO,
          description="Veículos cadastrados na Fulltrack (vehicle_id, placa, descrição), para casar com o SISGR.")
async def veiculos_rastreador() -> dict:
    regs = [normaliza_posicao(x) for x in lista(await _get("/vehicles/all"))]
    return {"total": len(regs), "veiculos": [{k: r[k] for k in ("vehicle_id", "placa", "descricao")} for r in regs]}


@mcp.tool(name="cercas-tool", annotations=RO,
          description="Cercas eletrônicas cadastradas na Fulltrack (como vieram da API).")
async def cercas() -> dict:
    regs = lista(await _get("/fence/all"))
    return {"total": len(regs), "cercas": regs}


@mcp.tool(name="pontos-referencia-tool", annotations=RO,
          description="Pontos de referência cadastrados na Fulltrack (clientes, base, aterro), paginados.")
async def pontos_referencia(limit: int = 200, offset: int = 0) -> dict:
    regs = lista(await _get("/referencepoints/all", {"limit": min(max(limit, 1), 500), "offset": max(offset, 0)}))
    return {"total": len(regs), "pontos": regs}


@mcp.tool(name="diagnostico-formato-tool", annotations=RO,
          description="Para a instalação: mostra os nomes de campos que a Fulltrack devolve em /events/all "
                      "e como o conector os interpretou. Use se placa, lat/lng ou velocidade vierem vazios.")
async def diagnostico_formato() -> dict:
    raw = await _get("/events/all", {"fence": 1})
    regs = lista(raw)
    amostra = regs[0] if regs else None
    return {
        "envelope": type(raw).__name__ if not isinstance(raw, dict) else sorted(raw.keys()),
        "total_registros": len(regs),
        "campos_do_primeiro_registro": sorted(amostra.keys()) if amostra else [],
        "primeiro_registro": amostra,
        "interpretado": normaliza_posicao(amostra) if amostra else None,
    }


# ---------------- Página de configuração da senha ----------------
# Endereço: https://SEU-DOMINIO/config/<MCP_SECRET>
# A senha vai do navegador direto para este servidor (HTTPS) e fica só no CRED_FILE.
import hmac
import html
import urllib.parse

from starlette.requests import Request
from starlette.responses import HTMLResponse

_PAGE = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Senha da Fulltrack · Gestão de Rota Avance</title>
<meta name="robots" content="noindex">
<style>body{{margin:0;background:#0a1120;color:#e7edf7;font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px}}
main{{background:#111b30;border:1px solid #22304d;border-radius:14px;padding:24px;max-width:440px;width:100%}}
h1{{font-size:22px;margin:0 0 6px}}p{{color:#8b9ab6;margin:0 0 16px;font-size:14px}}
label{{display:block;font-size:13px;color:#8b9ab6;margin:12px 0 4px}}
input{{width:100%;box-sizing:border-box;font:16px system-ui;padding:10px;border-radius:8px;border:1px solid #22304d;background:#0d1628;color:#e7edf7}}
button{{margin-top:18px;width:100%;font:600 16px system-ui;padding:12px;border:0;border-radius:10px;background:#3b82f6;color:#fff;cursor:pointer}}
.ok{{background:#0f3a2a;color:#4ade80;padding:10px 12px;border-radius:8px;margin-bottom:12px}}
.err{{background:#451a1a;color:#fca5a5;padding:10px 12px;border-radius:8px;margin-bottom:12px}}
.st{{font-size:13px;color:#8b9ab6;margin-top:14px}}</style></head><body><main>
<h1>Senha da Fulltrack</h1><p>Acesso usado pelo Gestão de Rota Avance para ler o GPS dos caminhões. A senha fica guardada só neste servidor e é testada na Fulltrack antes de salvar.</p>
{aviso}
<form method="post" autocomplete="off">
<label for="u">Usuário da Fulltrack</label><input id="u" name="username" type="email" required value="{user}">
<label for="p">Senha</label><input id="p" name="password" type="password" required autocomplete="new-password">
<button type="submit">Testar e salvar</button></form>
<div class="st">Situação: {situacao}</div></main></body></html>"""


def _page(aviso: str = "") -> HTMLResponse:
    sit = ("configurado para " + html.escape(ft.username)) if ft.configurado else "senha ainda não cadastrada"
    return HTMLResponse(_PAGE.format(aviso=aviso, user=html.escape(ft.username or ""), situacao=sit),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Referrer-Policy": "no-referrer"})


@mcp.custom_route("/config/{secret}", methods=["GET", "POST"])
async def config_page(request: Request):
    if not hmac.compare_digest(request.path_params.get("secret", ""), SECRET):
        return HTMLResponse("Não encontrado", status_code=404)
    if request.method == "GET":
        return _page()
    form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
    user = (form.get("username") or [""])[0].strip()
    pw = (form.get("password") or [""])[0]
    if not user or not pw:
        return _page('<div class="err">Preencha usuário e senha.</div>')
    try:
        ok, msg = await anyio.to_thread.run_sync(lambda: ft.testar_login(user, pw))
    except FulltrackError as e:
        ok, msg = False, str(e)
    if not ok:
        return _page(f'<div class="err">{html.escape(msg)} Nada foi salvo.</div>')
    await anyio.to_thread.run_sync(lambda: ft.salvar_credenciais(user, pw))
    return _page('<div class="ok">Senha salva e testada. O GPS do Gestão de Rota Avance já pode ser ligado.</div>')


# ---------------- Mapa ao vivo (não depende do claude.ai) ----------------
# https://SEU-DOMINIO/mapa/<MCP_SECRET>/  — página com o mapa e os veículos, atualiza a cada 30 s.
from starlette.responses import FileResponse, JSONResponse, RedirectResponse

_AQUI = os.path.dirname(os.path.abspath(__file__))
_ARQ_MAPA = {"mapa-ne.json", "mapa-jp.json"}


def _garantir_mapas() -> None:
    """Se a instalação não conseguiu baixar o mapa de ruas, tenta de novo em segundo plano."""
    import threading
    import time as _t

    def tarefa():
        import gerar_mapas
        for tentativa in range(6):
            faltam = [n for n in _ARQ_MAPA if not os.path.exists(os.path.join(_AQUI, "mapas", n))]
            if not faltam:
                return
            try:
                gerar_mapas.PASTA = os.path.join(_AQUI, "mapas")
                if not os.access(_AQUI, os.W_OK):
                    gerar_mapas.PASTA = "/tmp/mapas"
                gerar_mapas.main()
                if gerar_mapas.PASTA != os.path.join(_AQUI, "mapas"):
                    globals()["_PASTA_MAPAS"] = gerar_mapas.PASTA
            except Exception as e:  # noqa: BLE001
                print("mapa de ruas: tentativa", tentativa + 1, "falhou:", e, flush=True)
            if all(os.path.exists(os.path.join(_pasta_mapas(), n)) for n in _ARQ_MAPA):
                return
            _t.sleep(120)

    threading.Thread(target=tarefa, daemon=True).start()


_PASTA_MAPAS = os.path.join(_AQUI, "mapas")


def _pasta_mapas() -> str:
    p = _PASTA_MAPAS
    if not all(os.path.exists(os.path.join(p, n)) for n in _ARQ_MAPA) and os.path.isdir("/tmp/mapas"):
        return "/tmp/mapas"
    return p


def _chave_ok(request: Request) -> bool:
    return hmac.compare_digest(request.path_params.get("secret", ""), SECRET)


@mcp.custom_route("/mapa/{secret}", methods=["GET"])
async def mapa_redir(request: Request):
    if not _chave_ok(request):
        return HTMLResponse("Não encontrado", status_code=404)
    return RedirectResponse(f"/mapa/{SECRET}/", status_code=307)


@mcp.custom_route("/mapa/{secret}/", methods=["GET"])
async def mapa_pagina(request: Request):
    if not _chave_ok(request):
        return HTMLResponse("Não encontrado", status_code=404)
    return FileResponse(os.path.join(_AQUI, "mapa.html"), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache", "Referrer-Policy": "no-referrer"})


@mcp.custom_route("/mapa/{secret}/dados", methods=["GET"])
async def mapa_dados(request: Request):
    if not _chave_ok(request):
        return JSONResponse({"erro": "não encontrado"}, status_code=404)
    try:
        regs = [normaliza_posicao(x) for x in lista(await _get("/events/all", {"fence": 1}))]
    except ValueError as e:
        return JSONResponse({"erro": str(e)}, status_code=503, headers={"Cache-Control": "no-store"})
    regs.sort(key=lambda r: r["placa"] or "")
    return JSONResponse({"consultado_em": _agora(), "total": len(regs), "veiculos": regs},
                        headers={"Cache-Control": "no-store"})


@mcp.custom_route("/mapa/{secret}/{arquivo}", methods=["GET"])
async def mapa_arquivo(request: Request):
    nome = request.path_params.get("arquivo", "")
    caminho = os.path.join(_pasta_mapas(), nome)
    if not _chave_ok(request) or nome not in _ARQ_MAPA or not os.path.exists(caminho):
        return JSONResponse({"erro": "não encontrado"}, status_code=404)
    return FileResponse(caminho, media_type="application/json", headers={"Cache-Control": "public, max-age=86400"})


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):
    return HTMLResponse("ok")


if __name__ == "__main__":
    base = BASE_URL or f"http://SEU-DOMINIO"
    print("=" * 70, flush=True)
    print("CONECTOR FULLTRACK - GPS no ar", flush=True)
    print(f"  Endereço do conector (claude.ai): {base}/mcp/{SECRET}", flush=True)
    print(f"  Tela da senha (Rota Fácil):       {base}/config/{SECRET}", flush=True)
    print(f"  Mapa ao vivo:                     {base}/mapa/{SECRET}/", flush=True)
    print(f"  Senha cadastrada: {'sim' if ft.configurado else 'NÃO'}", flush=True)
    print("=" * 70, flush=True)
    _garantir_mapas()
    mcp.run(transport="streamable-http")
