"""Rota Avance fora do Claude: painel, banco de dados e sincronização automática com o SISGR.

- Guarda frota, ops, rotas e config num banco Postgres (DATABASE_URL) ou, sem ele, num arquivo JSON local.
- Autoriza o acesso ao SISGR da Avance e da Waste uma única vez (OAuth com renovação automática).
- Sincroniza as rotas do dia das duas bases a cada SYNC_MINUTOS, sem depender do Claude nem de nenhum computador.

Rotas (todas exigem a chave secreta, menos o retorno do SISGR, protegido pelo "state"):
  /app/<chave>/                     painel
  /app/<chave>/api/col/<colecao>    lista documentos (?campo=&valor= para filtrar)
  /app/<chave>/api/doc/<col>/<id>   lê (GET), grava (PUT), mescla (PATCH), apaga (DELETE)
  /app/<chave>/api/sync             sincroniza agora (POST, ?dia=AAAA-MM-DD)
  /app/<chave>/api/sisgr            situação da autorização de cada base
  /app/<chave>/api/importar         importa documentos (POST {colecao: {id: dados}})
  /app/<chave>/api/presenca         sinal de vida do painel aberto, 1 por minuto (POST {visita})
  /app/<chave>/api/acessos          quem acessou, quando e por quanto tempo (?dias=7)
  /app/<chave>/api/trajeto          caminho de GPS de um veículo no dia (?id=<vehicle_id>&desde=ISO)
  /app/<chave>/sisgr/<a|w>/conectar inicia a autorização no SISGR
  /sisgr/retorno                    volta do SISGR depois da autorização
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

BR = timezone(timedelta(hours=-3))
_AQUI = os.path.dirname(os.path.abspath(__file__))
SYNC_MINUTOS = int(os.environ.get("SYNC_MINUTOS", "3"))
# horário da sincronização automática (Brasília); padrão: 24 horas por dia
HORA_INI = int(os.environ.get("SYNC_HORA_INI", "0"))
HORA_FIM = int(os.environ.get("SYNC_HORA_FIM", "24"))

BASES = {
    "a": {"nome": "Avance", "host": os.environ.get("SISGR_AVANCE", "https://avance.sisgr.com"), "dest": "Aterro Orizon – João Pessoa"},
    "w": {"nome": "Waste", "host": os.environ.get("SISGR_WASTE", "https://wasteconde.sisgr.com"), "dest": "Waste – Conde"},
}
COLECOES = {"frota", "ops", "rotas", "config", "diag", "geo"}
# Registro de acessos: cada abertura do painel manda um sinal por minuto; sem sinal por mais
# de PRESENCA_FOLGA segundos, a visita é considerada encerrada no último sinal recebido.
PRESENCA_SEG = 60
PRESENCA_FOLGA = 150
ACESSOS_DIAS = 90  # histórico guardado
# cookie só por HTTPS; para testar no computador (http://localhost) use COOKIE_INSEGURO=1
SEGURO = os.environ.get("COOKIE_INSEGURO", "") != "1"


def _normaliza_nome(n: str) -> str:
    import unicodedata
    n = unicodedata.normalize("NFKD", str(n or "")).encode("ascii", "ignore").decode()
    return " ".join(n.lower().split())


# quem vê o histórico de acessos (aba Acessos): nomes separados por vírgula na variável ADMIN_NOMES
ADMINS = {_normaliza_nome(x) for x in os.environ.get("ADMIN_NOMES", "João Neto").split(",") if x.strip()}


def agora() -> str:
    return datetime.now(BR).isoformat(timespec="seconds")


def hoje() -> str:
    return datetime.now(BR).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- banco
class Banco:
    """Tudo fica em memória (instância única) e é gravado no Postgres ou num arquivo a cada alteração."""

    def __init__(self) -> None:
        self.url = os.environ.get("DATABASE_URL", "").strip()
        self.arquivo = os.environ.get("ROTAFACIL_FILE", "/tmp/rotafacil.json")
        self.lock = threading.RLock()
        self.dados: dict[str, dict[str, Any]] = {}
        self.conn = None
        self.tipo = "postgres" if self.url else "arquivo"
        self._carregar()

    def _pg(self):
        import psycopg
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.url, autocommit=True, connect_timeout=20)
        return self.conn

    def _pg_exec(self, sql: str, args: tuple = (), buscar: bool = False):
        for tentativa in range(2):
            try:
                with self._pg().cursor() as cur:
                    cur.execute(sql, args)
                    return cur.fetchall() if buscar else None
            except Exception:
                self.conn = None
                if tentativa:
                    raise

    def _carregar(self) -> None:
        with self.lock:
            if self.url:
                self._pg_exec("""create table if not exists rf_docs(
                    col text not null, id text not null, data jsonb not null,
                    atualizado timestamptz not null default now(), primary key(col, id))""")
                for col, id_, data in self._pg_exec("select col, id, data from rf_docs", buscar=True) or []:
                    self.dados.setdefault(col, {})[id_] = data if isinstance(data, dict) else json.loads(data)
            elif os.path.exists(self.arquivo):
                with open(self.arquivo, encoding="utf-8") as f:
                    self.dados = json.load(f)
        print(f"Rota Avance: banco {self.tipo} com", sum(len(v) for v in self.dados.values()), "documentos", flush=True)

    def _persistir(self, col: str, id_: str, data: dict | None) -> None:
        if self.url:
            if data is None:
                self._pg_exec("delete from rf_docs where col=%s and id=%s", (col, id_))
            else:
                self._pg_exec("""insert into rf_docs(col, id, data, atualizado) values(%s, %s, %s::jsonb, now())
                    on conflict(col, id) do update set data=excluded.data, atualizado=now()""",
                              (col, id_, json.dumps(data, ensure_ascii=False)))
        else:
            tmp = self.arquivo + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.dados, f, ensure_ascii=False)
            os.replace(tmp, self.arquivo)

    def get(self, col: str, id_: str) -> dict | None:
        with self.lock:
            d = self.dados.get(col, {}).get(id_)
            return json.loads(json.dumps(d)) if d is not None else None

    def lista(self, col: str, campo: str | None = None, valor: str | None = None) -> list[dict]:
        with self.lock:
            itens = self.dados.get(col, {})
            out = [{"id": k, "data": v} for k, v in itens.items()
                   if campo is None or str(v.get(campo)) == str(valor)]
            return json.loads(json.dumps(out))

    def set(self, col: str, id_: str, data: dict) -> None:
        with self.lock:
            self.dados.setdefault(col, {})[id_] = data
            self._persistir(col, id_, data)

    def update(self, col: str, id_: str, patch: dict) -> None:
        with self.lock:
            atual = dict(self.dados.get(col, {}).get(id_) or {})
            atual.update(patch)
            self.set(col, id_, atual)

    def delete(self, col: str, id_: str) -> None:
        with self.lock:
            self.dados.get(col, {}).pop(id_, None)
            self._persistir(col, id_, None)


banco: Banco | None = None


# ---------------------------------------------------------------- SISGR: autorização
CALLBACK = ""
_pendentes: dict[str, dict] = {}


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _nome_de_b64(n: str) -> str:
    try:
        return base64.urlsafe_b64decode(n + "=" * (-len(n) % 4)).decode("utf-8")
    except Exception:
        return ""


def _cred(p: str) -> dict:
    return banco.get("_sisgr", p) or {}


def _salvar_cred(p: str, **campos) -> None:
    c = _cred(p)
    c.update(campos)
    banco.set("_sisgr", p, c)


def _registrar_cliente(p: str) -> str:
    c = _cred(p)
    if c.get("client_id") and c.get("redirect") == CALLBACK:
        return c["client_id"]
    host = BASES[p]["host"]
    r = httpx.post(host + "/oauth/register", timeout=30, json={
        "client_name": "Rota Avance (servidor)",
        "redirect_uris": [CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": "mcp:use",
    })
    r.raise_for_status()
    j = r.json()
    _salvar_cred(p, client_id=j["client_id"], client_secret=j.get("client_secret"), redirect=CALLBACK)
    return j["client_id"]


def _token_req(p: str, dados: dict) -> dict:
    c = _cred(p)
    host = BASES[p]["host"]
    dados = dict(dados, client_id=c["client_id"], resource=host + "/mcp/sisgr")
    if c.get("client_secret"):
        dados["client_secret"] = c["client_secret"]
    r = httpx.post(host + "/oauth/token", data=dados, timeout=30, headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise RuntimeError(f"SISGR {BASES[p]['nome']} recusou o token ({r.status_code}): {r.text[:200]}")
    j = r.json()
    _salvar_cred(p, access_token=j["access_token"],
                 refresh_token=j.get("refresh_token") or c.get("refresh_token"),
                 expira=time.time() + int(j.get("expires_in") or 3600), erro=None)
    return j


def _token(p: str, forcar: bool = False) -> str:
    c = _cred(p)
    if not c.get("refresh_token") and not c.get("access_token"):
        raise RuntimeError(f"SISGR {BASES[p]['nome']} ainda não foi autorizado (botão Conectar no painel)")
    if forcar or not c.get("access_token") or c.get("expira", 0) < time.time() + 120:
        if not c.get("refresh_token"):
            raise RuntimeError(f"a autorização do SISGR {BASES[p]['nome']} venceu; conecte de novo")
        try:
            _token_req(p, {"grant_type": "refresh_token", "refresh_token": c["refresh_token"]})
        except Exception as e:
            _salvar_cred(p, erro=str(e)[:300])
            raise
    return _cred(p)["access_token"]


# ---------------------------------------------------------------- SISGR: chamadas MCP
class Sessao:
    def __init__(self, p: str):
        self.p = p
        self.url = BASES[p]["host"] + "/mcp/sisgr"

    async def __aenter__(self):
        from contextlib import AsyncExitStack
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        for tentativa in range(2):
            self.pilha = AsyncExitStack()
            try:
                tok = await asyncio.to_thread(_token, self.p, tentativa > 0)
                r, w, _ = await self.pilha.enter_async_context(
                    streamablehttp_client(self.url, headers={"Authorization": "Bearer " + tok}, timeout=60))
                self.s = await self.pilha.enter_async_context(ClientSession(r, w))
                await self.s.initialize()
                return self
            except BaseException as e:
                await self.pilha.aclose()
                if tentativa or "401" not in repr(e):
                    raise
        raise RuntimeError("falha ao conectar")

    async def __aexit__(self, *a):
        await self.pilha.aclose()

    async def tool(self, nome: str, args: dict) -> Any:
        res = await self.s.call_tool(nome, args)
        texto = res.content[0].text if res.content and hasattr(res.content[0], "text") else ""
        if res.isError:
            raise RuntimeError(f"{nome}: {texto[:200]}")
        if texto:
            try:
                return json.loads(texto)
            except ValueError:
                pass
        sc = res.structuredContent
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc


def _sisgr_iso(s: Any) -> str | None:
    return (str(s).replace(" ", "T") + "-03:00") if s else None


async def _sync_base(p: str, dia: str) -> dict:
    B = BASES[p]
    async with Sessao(p) as s:
        ids: list = []
        for off in range(0, 400, 100):
            arr = await s.tool("list-rotas-tool", {"limit": 100, "offset": off})
            if not isinstance(arr, list):
                break
            ids += [x["id"] for x in arr if x.get("dia") == dia]
            if len(arr) < 100 or any((x.get("dia") or "9999") < dia for x in arr):
                break
        n = novas = 0
        for id_ in ids:
            rt = await s.tool("get-rota-tool", {"id": id_}) or {}
            doc_id = f"{p}-{id_}"
            o = banco.get("rotas", doc_id)
            if o is None:
                novas += 1
                o = {}
            ps = []
            for it in rt.get("items") or []:
                op = next((x for x in o.get("paradas") or [] if str(x.get("ag")) == str(it.get("agendamento_id"))), None)
                if op and op.get("ini") and op.get("fim") and op.get("cliente"):
                    ps.append(dict(op, seq=it.get("ordem")))
                    continue
                a = await s.tool("get-agendamento-tool", {"id": it.get("agendamento_id")}) or {}
                q = op or {}
                ps.append({"ag": it.get("agendamento_id"), "seq": it.get("ordem"),
                           "gid": ((a.get("geradora") or {}).get("id")) or q.get("gid"),
                           "cliente": ((a.get("geradora") or {}).get("nome")) or q.get("cliente") or "Gerador",
                           "ini": _sisgr_iso(a.get("inicioAtendimento")) or q.get("ini"),
                           "fim": _sisgr_iso(a.get("fimAtendimento")) or q.get("fim"),
                           "pulada": bool(q.get("pulada"))})
            corpo = dict(o, data=dia, base=B["nome"], rotaId=id_,
                         placa=((rt.get("vehicle") or {}).get("placa")) or "SEM-PLACA",
                         motorista=((rt.get("driver") or {}).get("nome")) or "",
                         destino=o.get("destino") or B["dest"], paradas=ps, sync=agora())
            corpo.pop("id", None)
            banco.set("rotas", doc_id, corpo)
            n += 1
        await _sync_equip(s, p)
        gids = [x.get("gid") for d in banco.lista("rotas", "data", dia) if d["id"].startswith(p + "-")
                for x in d["data"].get("paradas") or []]
        await _geo_paradas(s, p, gids)
        if p == "a":
            await _sync_veiculos(s)
    return {"base": B["nome"], "ok": True, "rotas": n, "novas": novas}


EQUIP_HORAS = 6
EQUIP_DIAS = 180


GEO_POR_SYNC = 12  # clientes novos localizados por sincronização (o OpenStreetMap aceita 1 consulta por segundo)


def _geocodifica(tentativas: list[tuple[str, str]]) -> dict | None:
    """Endereço → coordenada pelo OpenStreetMap (Nominatim). Tenta endereço completo, depois bairro, depois cidade."""
    for q, precisao in tentativas:
        if not q:
            continue
        try:
            r = httpx.get("https://nominatim.openstreetmap.org/search", timeout=20,
                          params={"format": "json", "limit": 1, "countrycodes": "br", "q": q},
                          headers={"User-Agent": "rota-avance/1.0"})
            j = r.json() if r.status_code == 200 else []
        except Exception:  # noqa: BLE001
            j = []
        time.sleep(1.1)
        if j:
            return {"lat": float(j[0]["lat"]), "lng": float(j[0]["lon"]), "precisao": precisao}
    return None


async def _geo_paradas(s: "Sessao", p: str, gids: list) -> None:
    """Posição de cada cliente (geradora) das rotas do dia, pelo endereço do SISGR. Guardada uma vez por cliente."""
    novos = 0
    for gid in dict.fromkeys(g for g in gids if g):
        if banco.get("geo", f"{p}-{gid}") is not None:
            continue
        if novos >= GEO_POR_SYNC:
            break
        try:
            g = await s.tool("get-geradora-tool", {"id": int(gid)}) or {}
        except Exception as e:  # noqa: BLE001
            print(f"geradora {gid}: {e}", flush=True)
            continue
        a = g.get("address") or {}
        c = a.get("cidade") or {}
        junta = lambda *xs: ", ".join(str(x) for x in xs if x and str(x).upper() not in ("S/N", "SN"))  # noqa: E731
        tentativas = [(junta(a.get("logradouro"), a.get("numero"), a.get("bairro"), c.get("nome"), c.get("estado")), "endereço"),
                      (junta(a.get("bairro"), c.get("nome"), c.get("estado")), "bairro"),
                      (junta(c.get("nome"), c.get("estado")), "cidade")]
        pos = await asyncio.to_thread(_geocodifica, tentativas)
        banco.set("geo", f"{p}-{gid}", dict(pos or {"lat": None, "lng": None, "precisao": "não encontrado"},
                                           nome=g.get("nome"), endereco=tentativas[0][0], quando=agora()))
        novos += 1


async def _sync_veiculos(s: "Sessao") -> None:
    """Placas dos veículos cadastrados no SISGR da Avance (o painel mostra só estas, e só as ativas no
    Painel de Frota). Atualiza a cada EQUIP_HORAS horas."""
    atual = banco.get("config", "veiculos-a") or {}
    if atual.get("quando") and (datetime.now(BR) - datetime.fromisoformat(atual["quando"])).total_seconds() < EQUIP_HORAS * 3600:
        return
    try:
        arr = await s.tool("list-veiculos-tool", {"limit": 200})
    except Exception as e:  # noqa: BLE001 - sem a lista o painel mostra todos os veículos, como antes
        print(f"veiculos Avance: {e}", flush=True)
        return
    placas = sorted({str(x.get("placa") or "").strip().upper() for x in (arr if isinstance(arr, list) else [])}
                    - {"", "ESC-0000", "OOO-0000"})
    if placas:
        banco.set("config", "veiculos-a", {"quando": agora(), "placas": placas})


async def _sync_equip(s: "Sessao", p: str) -> None:
    """Que equipamento cada cliente usa (compactadora, caçamba, roll-on, bombona...), pelas visitas dos
    últimos EQUIP_DIAS dias com entrega/troca de equipamento no SISGR. Atualiza a cada EQUIP_HORAS horas."""
    atual = banco.get("config", f"equip-{p}") or {}
    if atual.get("quando") and (datetime.now(BR) - datetime.fromisoformat(atual["quando"])).total_seconds() < EQUIP_HORAS * 3600:
        return
    try:
        ini = (datetime.now(BR) - timedelta(days=EQUIP_DIAS)).strftime("%Y-%m-%d")
        arr = await s.tool("report-equipamentos-geradoras-tool", {"limit": 100, "dataInicio": ini})
    except Exception as e:  # noqa: BLE001 - sem a lista de equipamentos a sincronização das rotas segue normal
        print(f"equipamentos {BASES[p]['nome']}: {e}", flush=True)
        return
    pares = [{"gid": x.get("geradoraId"), "cliente": x.get("geradoraNome"), "tipoId": x.get("tipoEquipamentoId"),
              "tipo": x.get("tipoEquipamentoNome"), "eventos": x.get("totalEventos") or 0}
             for x in (arr if isinstance(arr, list) else []) if x.get("geradoraId") and x.get("tipoEquipamentoNome")]
    banco.set("config", f"equip-{p}", {"quando": agora(), "base": BASES[p]["nome"], "desde": ini, "pares": pares})


_lock_sync = threading.Lock()


async def _sync_tudo(dia: str) -> list[dict]:
    res = []
    for p in BASES:
        try:
            res.append(await _sync_base(p, dia))
        except BaseException as e:  # noqa: BLE001 - registra e segue para a outra base
            msg = str(e) or e.__class__.__name__
            if hasattr(e, "exceptions"):
                msg = "; ".join(str(x) for x in e.exceptions)[:300] or msg
            print(f"sync {BASES[p]['nome']}: {msg}", flush=True)
            res.append({"base": BASES[p]["nome"], "ok": False, "code": "erro", "msg": msg[:300]})
    return res


def sincronizar(dia: str | None = None, origem: str = "automática") -> list[dict]:
    dia = dia or hoje()
    with _lock_sync:
        res = asyncio.run(_sync_tudo(dia))
        banco.set("config", "sync", {"quando": agora(), "dia": dia, "resultado": res, "origem": origem})
        print(f"sync {origem} {dia}:", json.dumps(res, ensure_ascii=False), flush=True)
        return res


def _laco() -> None:
    time.sleep(15)
    while True:
        try:
            h = datetime.now(BR).hour
            ult = (banco.get("config", "sync") or {}).get("quando")
            idade = (datetime.now(BR) - datetime.fromisoformat(ult)).total_seconds() / 60 if ult else 1e9
            autorizado = any(_cred(p).get("refresh_token") for p in BASES)
            if autorizado and HORA_INI <= h < HORA_FIM and idade >= SYNC_MINUTOS - 0.5:
                sincronizar()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# ---------------------------------------------------------------- rotas HTTP
def registrar(mcp, secret: str, base_url: str, posicoes: Callable[[], Any],
              trajeto: Callable[..., Any] | None = None) -> None:
    global banco, CALLBACK
    banco = Banco()
    CALLBACK = (base_url or "http://localhost:8000") + "/sisgr/retorno"

    # Entrada só com o nome (pedido do João em 21/12/2026): a senha da equipe (APP_SENHA) não é mais
    # pedida. O acesso continua protegido pela chave secreta do link (/app/<chave>/).
    senha_app = ""
    COOKIE = "gr_sessao"
    COOKIE_NOME = "gr_nome"  # nome do colaborador, assinado, para o registro de acessos

    def _sessao_valida() -> str:
        # "sessao2": quem entrou antes do registro de acessos precisa entrar de novo e informar o nome
        return hmac.new(secret.encode(), ("sessao2:" + senha_app).encode(), hashlib.sha256).hexdigest()

    def _assina_nome(nome: str) -> str:
        n = _b64(nome.encode("utf-8"))
        return n + "." + hmac.new(secret.encode(), ("nome:" + n).encode(), hashlib.sha256).hexdigest()[:32]

    def nome_de(req: Request) -> str:
        bruto = req.cookies.get(COOKIE_NOME, "")
        n = bruto.partition(".")[0]
        if not n or not hmac.compare_digest(bruto, _assina_nome(_nome_de_b64(n))):
            return ""
        return _nome_de_b64(n)

    def eh_admin(req: Request) -> bool:
        return _normaliza_nome(nome_de(req)) in ADMINS

    def chave_ok(req: Request) -> bool:
        return hmac.compare_digest(req.path_params.get("secret", ""), secret)

    def logado(req: Request) -> bool:
        senha_ok = not senha_app or hmac.compare_digest(req.cookies.get(COOKIE, ""), _sessao_valida())
        return senha_ok and bool(nome_de(req))

    def ok(req: Request) -> bool:
        return chave_ok(req) and logado(req)

    def nf():
        return JSONResponse({"erro": "não encontrado"}, status_code=404)

    sem_cache = {"Cache-Control": "no-store"}

    def tela_login(aviso: str = "", status: int = 200, nome: str = "") -> HTMLResponse:
        return HTMLResponse(f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Entrar · Rota Avance</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(900px 520px at 15% -10%,rgba(34,197,94,.22),transparent 60%),radial-gradient(700px 480px at 100% 110%,rgba(16,185,129,.14),transparent 60%),#04120c;color:#e8f4ee;font:16px/1.5 system-ui,sans-serif;padding:20px}}
form{{width:min(380px,100%);background:linear-gradient(180deg,rgba(18,52,37,.85),rgba(9,30,21,.85));border:1px solid rgba(74,222,128,.18);border-radius:14px;padding:28px;box-shadow:0 20px 50px -24px rgba(0,0,0,.9),0 0 40px -18px rgba(34,197,94,.45);backdrop-filter:blur(8px)}}
h1{{font-size:24px;margin:0 0 6px}}p{{color:#8fb5a4;margin:0 0 18px;font-size:14px}}
input{{width:100%;box-sizing:border-box;font:16px system-ui;padding:12px;border-radius:9px;border:1px solid #1d4433;background:#081b13;color:#e8f4ee}}
button{{margin-top:14px;width:100%;min-height:46px;border:0;border-radius:9px;background:linear-gradient(135deg,#22c55e,#15803d);color:#fff;font:600 16px system-ui;cursor:pointer;box-shadow:0 8px 22px -10px rgba(34,197,94,.8)}}
label{{display:block;font-size:14px;color:#c9e4d6;margin:12px 0 6px}}.obs{{font-size:13px;margin:14px 0 0}}
.av{{background:#3a1418;border:1px solid #7f1d1d;color:#fecaca;border-radius:9px;padding:10px 12px;margin-bottom:14px;font-size:14px}}</style></head>
<body><form method="post" action="/app/{secret}/entrar"><h1>Rota Avance</h1>
<p>{'Informe seu nome e a senha de acesso da equipe.' if senha_app else 'Informe seu nome para entrar.'}</p>{f'<div class="av">{aviso}</div>' if aviso else ''}
<label for="nome">Seu nome</label>
<input id="nome" name="nome" autocomplete="name" maxlength="60" value="{html.escape(nome)}" autofocus required>
{'<label for="senha">Senha da equipe</label><input id="senha" type="password" name="senha" autocomplete="current-password" required>' if senha_app else ''}
<p class="obs">O painel registra a hora em que você entrou e quanto tempo ficou conectado.</p>
<button type="submit">Entrar</button></form></body></html>""", status_code=status,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @mcp.custom_route("/app/{secret}/entrar", methods=["POST"])
    async def app_entrar(req: Request):
        if not chave_ok(req):
            return HTMLResponse("Não encontrado", 404)
        form = urllib.parse.parse_qs((await req.body()).decode("utf-8", "replace"))
        nome = " ".join((form.get("nome") or [""])[0].split())[:60]
        if len(nome) < 2:
            return tela_login("Informe seu nome.", 400, nome)
        digitada = (form.get("senha") or [""])[0]
        if senha_app and not hmac.compare_digest(digitada.encode(), senha_app.encode()):
            await asyncio.sleep(1.5)  # freia tentativas repetidas
            return tela_login("Senha incorreta.", 401, nome)
        r = RedirectResponse(f"/app/{secret}/", 303)
        opc = dict(max_age=30 * 24 * 3600, path=f"/app/{secret}", httponly=True, secure=SEGURO, samesite="lax")
        r.set_cookie(COOKIE, _sessao_valida(), **opc)
        r.set_cookie(COOKIE_NOME, _assina_nome(nome), **opc)
        return r

    @mcp.custom_route("/app/{secret}/sair", methods=["GET"])
    async def app_sair(req: Request):
        if not chave_ok(req):
            return HTMLResponse("Não encontrado", 404)
        r = RedirectResponse(f"/app/{secret}/", 303)
        r.delete_cookie(COOKIE, path=f"/app/{secret}")
        r.delete_cookie(COOKIE_NOME, path=f"/app/{secret}")
        return r

    @mcp.custom_route("/app/{secret}", methods=["GET"])
    async def app_redir(req: Request):
        return RedirectResponse(f"/app/{secret}/", 307) if chave_ok(req) else HTMLResponse("Não encontrado", 404)

    @mcp.custom_route("/app/{secret}/", methods=["GET"])
    async def app_pagina(req: Request):
        if not chave_ok(req):
            return HTMLResponse("Não encontrado", 404)
        if not logado(req):
            return tela_login()
        return FileResponse(os.path.join(_AQUI, "painel.html"), media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-cache", "Referrer-Policy": "no-referrer"})

    @mcp.custom_route("/app/{secret}/api/col/{col}", methods=["GET"])
    async def api_col(req: Request):
        col = req.path_params["col"]
        if not ok(req) or col not in COLECOES:
            return nf()
        campo = req.query_params.get("campo")
        docs = banco.lista(col, campo, req.query_params.get("valor")) if campo else banco.lista(col)
        return JSONResponse({"docs": docs}, headers=sem_cache)

    @mcp.custom_route("/app/{secret}/api/doc/{col}/{id}", methods=["GET", "PUT", "PATCH", "DELETE"])
    async def api_doc(req: Request):
        col, id_ = req.path_params["col"], req.path_params["id"]
        if not ok(req):
            return nf()
        if col == "gps" and id_ == "atual" and req.method == "GET":
            try:
                return JSONResponse({"exists": True, "data": await posicoes()}, headers=sem_cache)
            except Exception as e:
                return JSONResponse({"exists": False, "erro": str(e)}, headers=sem_cache)
        if col not in COLECOES or not id_ or len(id_) > 200:
            return nf()
        if req.method == "GET":
            d = banco.get(col, id_)
            return JSONResponse({"exists": d is not None, "data": d}, headers=sem_cache)
        if req.method == "DELETE":
            await asyncio.to_thread(banco.delete, col, id_)
            return JSONResponse({"ok": True})
        corpo = await req.body()
        if len(corpo) > 500_000:
            return JSONResponse({"erro": "documento grande demais"}, status_code=413)
        try:
            data = json.loads(corpo or b"{}")
            assert isinstance(data, dict)
        except Exception:
            return JSONResponse({"erro": "JSON inválido"}, status_code=400)
        fn = banco.set if req.method == "PUT" else banco.update
        await asyncio.to_thread(fn, col, id_, data)
        return JSONResponse({"ok": True})

    @mcp.custom_route("/app/{secret}/api/sync", methods=["POST"])
    async def api_sync(req: Request):
        if not ok(req):
            return nf()
        dia = req.query_params.get("dia") or hoje()
        if len(dia) != 10:
            return JSONResponse({"erro": "dia inválido"}, status_code=400)
        res = await asyncio.to_thread(sincronizar, dia, "manual")
        return JSONResponse({"quando": agora(), "resultado": res}, headers=sem_cache)

    @mcp.custom_route("/app/{secret}/api/sisgr", methods=["GET"])
    async def api_sisgr(req: Request):
        if not ok(req):
            return nf()
        out = {}
        for p, B in BASES.items():
            c = _cred(p)
            out[p] = {"nome": B["nome"], "conectado": bool(c.get("refresh_token")), "desde": c.get("conectado_em"),
                      "erro": c.get("erro"), "conectar": f"/app/{secret}/sisgr/{p}/conectar"}
        return JSONResponse({"bases": out, "banco": banco.tipo, "ultima": banco.get("config", "sync")}, headers=sem_cache)

    @mcp.custom_route("/app/{secret}/api/importar", methods=["POST"])
    async def api_importar(req: Request):
        if not ok(req):
            return nf()
        dados = json.loads(await req.body())
        n = 0
        for col, docs in dados.items():
            if col not in COLECOES or not isinstance(docs, dict):
                continue
            for id_, d in docs.items():
                if isinstance(d, dict) and banco.get(col, id_) is None:
                    await asyncio.to_thread(banco.set, col, id_, d)
                    n += 1
        return JSONResponse({"importados": n})

    _limpeza = {"t": 0.0}

    def _aparelho(ua: str) -> str:
        ua = ua or ""
        tipo = "Celular" if any(x in ua for x in ("Mobile", "Android", "iPhone")) else (
            "Tablet" if "iPad" in ua else "Computador")
        nav = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung"),
                                   ("Chrome/", "Chrome"), ("Firefox/", "Firefox"), ("Safari/", "Safari"))
                    if k in ua), "")
        return f"{tipo} · {nav}" if nav else tipo

    def _limpar_acessos() -> None:
        if time.time() - _limpeza["t"] < 3600:
            return
        _limpeza["t"] = time.time()
        corte = (datetime.now(BR) - timedelta(days=ACESSOS_DIAS)).isoformat(timespec="seconds")
        for d in banco.lista("acessos"):
            # guarda só o último acesso de cada pessoa (ids "u-..."); apaga o formato antigo, um registro por visita
            if not d["id"].startswith("u-") or (d["data"].get("ultimo") or "") < corte:
                banco.delete("acessos", d["id"])

    @mcp.custom_route("/app/{secret}/api/presenca", methods=["POST"])
    async def api_presenca(req: Request):
        """Sinal de vida do painel aberto, um por minuto. Guarda só o ÚLTIMO acesso de cada colaborador:
        entrada, último sinal e aparelho. Uma conexão nova (depois de PRESENCA_FOLGA sem sinal) substitui a anterior."""
        if not ok(req):
            return nf()
        try:
            corpo = json.loads(await req.body() or b"{}")
            visita = str(corpo.get("visita") or "")
        except Exception:
            visita = ""
        if not (8 <= len(visita) <= 40) or not all(c.isalnum() or c == "-" for c in visita):
            return JSONResponse({"erro": "visita inválida"}, status_code=400)
        nome, quando = nome_de(req), agora()
        chave = "u-" + "-".join(_normaliza_nome(nome).split())[:80]
        doc = banco.get("acessos", chave)
        if doc and (datetime.now(BR) - datetime.fromisoformat(doc["ultimo"])).total_seconds() <= PRESENCA_FOLGA:
            doc["ultimo"] = quando
            doc["nome"] = nome
        else:
            doc = {"nome": nome, "entrada": quando, "ultimo": quando,
                   "aparelho": _aparelho(req.headers.get("user-agent", ""))}
        await asyncio.to_thread(banco.set, "acessos", chave, doc)
        await asyncio.to_thread(_limpar_acessos)
        return JSONResponse({"nome": nome, "visita": visita, "intervalo": PRESENCA_SEG, "admin": eh_admin(req)},
                            headers=sem_cache)

    @mcp.custom_route("/app/{secret}/api/acessos", methods=["GET"])
    async def api_acessos(req: Request):
        """Histórico de acessos (somente leitura) dos últimos N dias. Só para os nomes em ADMIN_NOMES."""
        if not ok(req):
            return nf()
        if not eh_admin(req):
            return JSONResponse({"erro": "restrito"}, status_code=403, headers=sem_cache)
        try:
            dias = max(1, min(ACESSOS_DIAS, int(req.query_params.get("dias") or 7)))
        except ValueError:
            dias = 7
        ini = (datetime.now(BR) - timedelta(days=dias - 1)).strftime("%Y-%m-%d")
        docs = [dict(d["data"], id=d["id"]) for d in banco.lista("acessos") if (d["data"].get("ultimo") or "") >= ini]
        docs.sort(key=lambda d: d.get("entrada") or "", reverse=True)
        return JSONResponse({"agora": agora(), "folga": PRESENCA_FOLGA, "voce": nome_de(req), "acessos": docs},
                            headers=sem_cache)

    _cache_trajeto: dict[tuple, tuple[float, dict]] = {}

    @mcp.custom_route("/app/{secret}/api/trajeto", methods=["GET"])
    async def api_trajeto(req: Request):
        """Caminho de GPS de um veículo desde `desde` (ISO) até agora, para o mapa "Rotas agora".
        Guarda cada resposta por 90 s para não gastar o limite de chamadas da Fulltrack."""
        if not ok(req) or trajeto is None:
            return nf()
        vid = req.query_params.get("id", "")
        if not vid.isdigit() or len(vid) > 12:
            return JSONResponse({"erro": "id inválido"}, status_code=400)
        inicio_dia = datetime.now(BR).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            desde = datetime.fromisoformat(req.query_params.get("desde", "")).astimezone(BR)
        except ValueError:
            desde = inicio_dia
        desde = max(desde, inicio_dia).replace(second=0, microsecond=0)
        chave = (vid, desde.isoformat())
        guardado = _cache_trajeto.get(chave)
        if guardado and time.time() - guardado[0] < 90:
            return JSONResponse(guardado[1], headers=sem_cache)
        try:
            dados = await trajeto(vid, desde.strftime("%Y-%m-%d %H:%M"),
                                  datetime.now(BR).strftime("%Y-%m-%d %H:%M"), 300)
        except Exception as e:  # noqa: BLE001 - devolve o erro ao painel, que segue sem a linha
            if guardado:
                return JSONResponse(guardado[1], headers=sem_cache)
            return JSONResponse({"erro": str(e)[:200]}, status_code=502)
        corpo = {"id": vid, "desde": desde.isoformat(), "pontos": [
            [p["lat"], p["lng"]] for p in dados.get("pontos", []) if p.get("lat") is not None]}
        if len(_cache_trajeto) > 200:
            _cache_trajeto.clear()
        _cache_trajeto[chave] = (time.time(), corpo)
        return JSONResponse(corpo, headers=sem_cache)

    @mcp.custom_route("/app/{secret}/sisgr/{p}/conectar", methods=["GET"])
    async def sisgr_conectar(req: Request):
        p = req.path_params.get("p")
        if not ok(req) or p not in BASES:
            return HTMLResponse("Não encontrado", 404)
        try:
            client_id = await asyncio.to_thread(_registrar_cliente, p)
        except Exception as e:
            return HTMLResponse(f"Não foi possível registrar o Rota Avance no SISGR {BASES[p]['nome']}: {e}", 502)
        verif = _b64(secrets.token_bytes(32))
        state = secrets.token_urlsafe(24)
        _pendentes[state] = {"p": p, "verif": verif, "t": time.time()}
        host = BASES[p]["host"]
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "scope": "mcp:use",
            "state": state, "code_challenge": _b64(hashlib.sha256(verif.encode()).digest()),
            "code_challenge_method": "S256", "resource": host + "/mcp/sisgr"})
        return RedirectResponse(f"{host}/oauth/authorize?{q}", 302)

    @mcp.custom_route("/sisgr/retorno", methods=["GET"])
    async def sisgr_retorno(req: Request):
        st = _pendentes.pop(req.query_params.get("state", ""), None)
        if not st or time.time() - st["t"] > 900:
            return HTMLResponse("Autorização expirada. Volte ao painel e clique em Conectar de novo.", 400)
        p = st["p"]
        if req.query_params.get("error"):
            return HTMLResponse(f"O SISGR {BASES[p]['nome']} não autorizou: {req.query_params.get('error')}", 400)
        try:
            await asyncio.to_thread(_token_req, p, {"grant_type": "authorization_code", "code": req.query_params.get("code", ""),
                                                   "redirect_uri": CALLBACK, "code_verifier": st["verif"]})
            _salvar_cred(p, conectado_em=agora())
        except Exception as e:
            return HTMLResponse(f"Falha ao concluir a autorização: {e}", 502)
        threading.Thread(target=lambda: sincronizar(origem="após autorizar"), daemon=True).start()
        return RedirectResponse(f"/app/{secret}/?sisgr={p}", 302)

    threading.Thread(target=_laco, daemon=True).start()
