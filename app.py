"""Entrada do servidor: conector FULLTRACK - GPS + mapa ao vivo (server.py) + painel Rota Avance (rotafacil.py)."""
import server
from fulltrack import lista, normaliza_posicao

import rotafacil


async def _posicoes_atuais() -> dict:
    regs = [normaliza_posicao(x) for x in lista(await server._get("/events/all", {"fence": 1}))]
    regs.sort(key=lambda r: r["placa"] or "")
    return {"consultado_em": server._agora(), "total": len(regs), "veiculos": regs}


rotafacil.registrar(server.mcp, server.SECRET, server.BASE_URL, _posicoes_atuais, server.trajeto_veiculo)

if __name__ == "__main__":
    base = server.BASE_URL or "http://SEU-DOMINIO"
    print("=" * 70, flush=True)
    print("ROTA AVANCE + FULLTRACK - GPS no ar", flush=True)
    print(f"  Painel Rota Avance: {base}/app/{server.SECRET}/", flush=True)
    print(f"  Mapa ao vivo:      {base}/mapa/{server.SECRET}/", flush=True)
    print(f"  Conector GPS:      {base}/mcp/{server.SECRET}", flush=True)
    print(f"  Senha da Fulltrack cadastrada: {'sim' if server.ft.configurado else 'NÃO'}", flush=True)
    print("=" * 70, flush=True)
    server.mcp.run(transport="streamable-http")
