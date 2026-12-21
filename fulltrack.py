"""Cliente somente-leitura da API Fulltrack (web-service2.ftdata.com.br).

Usa só a biblioteca padrão do Python para não depender de nada além do SDK MCP.
- Faz login com usuário/senha lidos de variáveis de ambiente (nunca do código).
- Renova o token automaticamente (refresh-token) e refaz o login se precisar.
- Guarda cada resposta por alguns segundos para respeitar o limite de chamadas
  da Fulltrack (erro 406 "Rate limit exceeded").
- NÃO expõe comandos (bloquear/desbloquear veículo, enviar comando, salvar,
  apagar). Só GETs de leitura.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from typing import Any

BR = timezone(timedelta(hours=-3))
# A Fulltrack envia as datas sem fuso, em UTC (conferido em 02/12/2026: 18:42 = 15:42 em Brasília).
FT_TZ = timezone(timedelta(hours=float(os.environ.get("FULLTRACK_UTC_OFFSET", "0"))))


class FulltrackError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class Fulltrack:
    def __init__(self, base_url: str | None = None, username: str | None = None,
                 password: str | None = None, cache_seconds: float | None = None,
                 timeout: float = 20):
        self.base = (base_url or os.environ.get("FULLTRACK_BASE_URL")
                     or "https://web-service2.ftdata.com.br").rstrip("/")
        self.cred_file = os.environ.get("CRED_FILE", "/data/credenciais.json")
        self.username = username or os.environ.get("FULLTRACK_USER", "")
        self.password = password or os.environ.get("FULLTRACK_PASSWORD", "")
        self.cache_seconds = float(cache_seconds if cache_seconds is not None
                                   else os.environ.get("CACHE_SECONDS", "25"))
        self.timeout = timeout
        self._token: str | None = None
        self._refresh: str | None = None
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        if not (username and password):
            self._load_file()

    # ---------------- Credenciais ----------------
    def _load_file(self) -> None:
        """A senha digitada na página de configuração fica neste arquivo (permissão 600)."""
        try:
            with open(self.cred_file, encoding="utf-8") as f:
                d = json.load(f)
            self.username = d.get("username") or self.username
            self.password = d.get("password") or self.password
        except (OSError, ValueError):
            pass

    @property
    def configurado(self) -> bool:
        return bool(self.username and self.password)

    def testar_login(self, username: str, password: str) -> tuple[bool, str]:
        st, p = self._http("POST", "/auth/login", {"username": username, "password": password})
        if st != 200:
            return False, f"A Fulltrack recusou o login (HTTP {st}). Confira usuário e senha."
        acc, _ = self._pick_token(p)
        if not acc:
            return False, "A Fulltrack aceitou, mas não devolveu o token no formato esperado."
        return True, "Login aceito pela Fulltrack."

    def salvar_credenciais(self, username: str, password: str) -> None:
        os.makedirs(os.path.dirname(self.cred_file) or ".", exist_ok=True)
        tmp = self.cred_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"username": username, "password": password}, f)
        os.replace(tmp, self.cred_file)
        with self._lock:
            self.username, self.password = username, password
            self._token = self._refresh = None
            self._cache.clear()

    # ---------------- HTTP ----------------
    def _http(self, method: str, path: str, body: dict | None = None,
              token: str | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = raw.decode(errors="replace")
            return e.code, payload
        except urllib.error.URLError as e:
            raise FulltrackError(f"Fulltrack inacessível: {e.reason}") from e

    @staticmethod
    def _pick_token(payload: Any) -> tuple[str | None, str | None]:
        """A documentação não descreve a resposta do login; aceita os formatos comuns."""
        if not isinstance(payload, dict):
            return None, None
        src = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        acc = (src.get("access_token") or src.get("accessToken") or src.get("token")
               or src.get("AccessToken") or src.get("id_token"))
        ref = (src.get("refresh_token") or src.get("refreshToken") or src.get("RefreshToken"))
        return acc, ref

    def _login(self) -> None:
        if not self.configurado:
            raise FulltrackError("Senha da Fulltrack ainda não configurada. Abra a página "
                                 "“Senha da Fulltrack” no Rota Avance e cadastre o acesso.")
        st, p = self._http("POST", "/auth/login",
                           {"username": self.username, "password": self.password})
        if st != 200:
            raise FulltrackError(f"Login na Fulltrack recusado (HTTP {st}). Confira usuário e senha.", st)
        acc, ref = self._pick_token(p)
        if not acc:
            raise FulltrackError("Login aceito, mas o token não veio no formato esperado. "
                                 "Rode a ferramenta diagnostico-formato.")
        self._token, self._refresh = acc, ref

    def _renew(self) -> None:
        if self._refresh:
            st, p = self._http("POST", "/auth/refresh-token",
                               {"username": self.username, "refresh_token": self._refresh})
            acc, ref = self._pick_token(p) if st == 200 else (None, None)
            if acc:
                self._token, self._refresh = acc, ref or self._refresh
                return
        self._login()

    def get(self, path: str, params: dict | None = None, use_cache: bool = True) -> Any:
        if params:
            q = {k: v for k, v in params.items() if v is not None}
            if q:
                path += "?" + urllib.parse.urlencode(q)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(path)
            if use_cache and hit and now - hit[0] < self.cache_seconds:
                return hit[1]
            if not self._token:
                self._login()
            st, p = self._http("GET", path, token=self._token)
            if st in (401, 403):
                self._renew()
                st, p = self._http("GET", path, token=self._token)
            if st == 204:
                p = []
            elif st == 406:
                if hit:  # limite estourado: devolve a última resposta boa
                    return hit[1]
                raise FulltrackError("Limite de chamadas da Fulltrack atingido; tente em alguns segundos.", 406)
            elif st != 200:
                raise FulltrackError(f"Fulltrack respondeu HTTP {st} em {path}: {str(p)[:300]}", st)
            self._cache[path] = (time.monotonic(), p)
            return p


# ---------------- Normalização ----------------
# A documentação da Fulltrack não descreve os campos das respostas. Os nomes abaixo
# cobrem o padrão conhecido da API legada (prefixos ras_vei_/ras_eve_) e nomes
# genéricos. Se algum campo vier vazio, rode "diagnostico-formato" e acrescente o
# nome real na lista correspondente.
CAMPOS = {
    "vehicle_id": ["ras_vei_id", "vehicle_id", "id_veiculo", "veiculo_id", "vei_id", "id"],
    "placa": ["ras_vei_placa", "placa", "plate", "vehicle_plate", "license_plate"],
    "descricao": ["ras_vei_veiculo", "ras_vei_descricao", "descricao", "description", "name", "nome"],
    "lat": ["ras_eve_latitude", "latitude", "lat"],
    "lng": ["ras_eve_longitude", "longitude", "lng", "lon", "long"],
    "velocidade": ["ras_eve_velocidade", "velocidade", "speed", "vel"],
    "ignicao": ["ras_eve_ignicao", "ignicao", "ignition", "ign"],
    "data_gps": ["ras_eve_data_gps", "data_gps", "gps_date", "datetime", "data_hora", "date", "data"],
    "data_recebido": ["ras_eve_data_enviado", "ras_eve_data_recebido", "data_recebido", "received_at"],
    "endereco": ["ras_eve_endereco", "endereco", "address", "logradouro"],
    "motorista": ["ras_mot_nome", "motorista", "driver", "driver_name"],
    "odometro": ["ras_eve_hodometro", "ras_eve_odometro", "odometro", "odometer", "hodometro"],
    "cerca": ["ras_cer_nome", "cerca", "fence", "fence_name"],
    "gps_valido": ["ras_eve_gps_status", "gps_status", "gps_valido", "valid"],
}


def _first(item: dict, keys: list[str]) -> Any:
    for k in keys:
        if k in item and item[k] not in (None, ""):
            return item[k]
    low = {str(k).lower(): v for k, v in item.items()}
    for k in keys:
        v = low.get(k.lower())
        if v not in (None, ""):
            return v
    return None


def _num(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _bool(v: Any) -> bool | None:
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("1", "true", "on", "ligada", "ligado", "sim", "s"):
        return True
    if s in ("0", "false", "off", "desligada", "desligado", "nao", "não", "n"):
        return False
    return None


def _iso(v: Any, origem: timezone = FT_TZ) -> str | None:
    """Converte data (texto ou timestamp) para ISO 8601 no horário de Brasília.
    Datas sem fuso são lidas no fuso `origem` (UTC para a Fulltrack, Brasília para o que o usuário digita)."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        t = float(v)
        if t > 1e12:
            t /= 1000
        return datetime.fromtimestamp(t, BR).isoformat()
    s = str(v).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=origem).astimezone(BR).isoformat()
        except ValueError:
            pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=origem)).astimezone(BR).isoformat()
    except ValueError:
        return s


def norm_placa(p: Any) -> str | None:
    if not p:
        return None
    s = "".join(ch for ch in str(p).upper() if ch.isalnum())
    return f"{s[:3]}-{s[3:]}" if len(s) == 7 else str(p).upper()


def lista(payload: Any) -> list[dict]:
    """Extrai a lista de registros, qualquer que seja o envelope."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in ("data", "items", "results", "events", "eventos", "vehicles", "veiculos", "dados"):
            v = payload.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
            if isinstance(v, dict):
                inner = lista(v)
                if inner:
                    return inner
    return []


def normaliza_posicao(item: dict) -> dict:
    g = lambda k: _first(item, CAMPOS[k])
    lat, lng = _num(g("lat")), _num(g("lng"))
    return {
        "placa": norm_placa(g("placa")),
        "vehicle_id": str(g("vehicle_id")) if g("vehicle_id") is not None else None,
        "descricao": g("descricao"),
        "lat": lat,
        "lng": lng,
        "velocidade_kmh": _num(g("velocidade")),
        "ignicao_ligada": _bool(g("ignicao")),
        "data_gps": _iso(g("data_gps")),
        "data_recebido": _iso(g("data_recebido")),
        "endereco": g("endereco"),
        "motorista": None if str(g("motorista") or "").strip().upper() in ("", "PADRAO", "PADRÃO") else g("motorista"),
        "odometro": _num(g("odometro")),
        "cerca": g("cerca"),
        "google_maps": f"https://www.google.com/maps?q={lat},{lng}" if lat is not None and lng is not None else None,
    }


def para_timestamp(v: str) -> str:
    """Aceita '2026-12-02 06:00', ISO ou timestamp; devolve timestamp em segundos (texto)."""
    s = str(v).strip()
    if s.isdigit():
        return s
    iso = _iso(s, origem=BR)
    return str(int(datetime.fromisoformat(iso).timestamp()))
