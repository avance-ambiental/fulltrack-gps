"""Gera os mapas de ruas (OpenStreetMap) usados na página /mapa do conector.

Roda na instalação (Dockerfile). Se o OpenStreetMap não responder, a página
funciona do mesmo jeito, só que sem as ruas por baixo.
  mapa-ne.json  rodovias principais, divisas e cidades de BA, SE, AL, PE, PB, RN e CE
  mapa-jp.json  avenidas, ruas principais, litoral, rios e bairros da Grande João Pessoa
Dados: © OpenStreetMap contributors (ODbL).
"""
import json
import math
import os
import sys
import urllib.parse
import urllib.request

OVERPASS = "https://overpass-api.de/api/interpreter"
PASTA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mapas")


def consulta(q):
    data = urllib.parse.urlencode({"data": q}).encode()
    req = urllib.request.Request(OVERPASS, data=data, headers={"User-Agent": "rota-facil-map-builder/1.0"})
    with urllib.request.urlopen(req, timeout=400) as r:
        return json.load(r)


def rdp(pts, eps):
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    pilha = [(0, len(pts) - 1)]
    while pilha:
        s, e = pilha.pop()
        (x1, y1), (x2, y2) = pts[s], pts[e]
        dx, dy = x2 - x1, y2 - y1
        n = math.hypot(dx, dy) or 1e-12
        dmax, idx = 0, 0
        for i in range(s + 1, e):
            x, y = pts[i]
            d = abs(dy * x - dx * y + x2 * y1 - y2 * x1) / n
            if d > dmax:
                dmax, idx = d, i
        if dmax > eps:
            keep[idx] = True
            pilha += [(s, idx), (idx, e)]
    return [p for p, k in zip(pts, keep) if k]


def enc(pts, l0, a0, e):
    return [v for x, y in pts for v in (round((x - l0) * e), round((y - a0) * e))]


def mapa_jp():
    bb = "(-7.40,-35.10,-6.93,-34.78)"
    q = ('[out:json][timeout:180];(way["highway"~"^(motorway|trunk|primary|secondary|tertiary|motorway_link|trunk_link|primary_link)$"]' + bb +
         ';way["natural"="coastline"]' + bb + ';way["waterway"="river"]' + bb + ';node["place"~"^(city|town|suburb|neighbourhood)$"]' + bb + ';);out geom tags;')
    d = consulta(q)
    l0, a0, e = -35.10, -7.40, 1e5
    cls = {"motorway": "m", "trunk": "m", "motorway_link": "m", "trunk_link": "m", "primary": "p", "primary_link": "p",
           "secondary": "s", "tertiary": "t"}
    out = {"origem": [l0, a0], "escala": e, "ruas": {"m": [], "p": [], "s": [], "t": []}, "costa": [], "rios": [],
           "lugares": [], "nomes": [], "fonte": "© OpenStreetMap contributors (ODbL)"}
    nomes = {}
    for el in d["elements"]:
        t = el.get("tags", {})
        if el["type"] == "node":
            if t.get("name"):
                out["lugares"].append([t["name"], round((el["lon"] - l0) * e), round((el["lat"] - a0) * e), t["place"]])
            continue
        g = el.get("geometry")
        if not g:
            continue
        pts = rdp([(p["lon"], p["lat"]) for p in g], 0.00004)
        a = enc(pts, l0, a0, e)
        if "highway" in t:
            c = cls[t["highway"]]
            out["ruas"][c].append(a)
            if c in "mp" and t.get("name") and len(pts) > 3:
                nomes.setdefault(t["name"], []).append(a)
        elif t.get("natural") == "coastline":
            out["costa"].append(a)
        elif t.get("waterway") == "river":
            out["rios"].append(a)
    for n, lst in nomes.items():
        b = max(lst, key=len)
        k = (len(b) // 4) * 2
        out["nomes"].append([n, b[k], b[k + 1]])
    return out


def mapa_ne():
    bb = "(-13.2,-39.6,-4.7,-34.7)"
    d = consulta('[out:json][timeout:300];(way["highway"~"^(motorway|trunk|primary)$"]' + bb +
                 ';node["place"~"^(city|town)$"]' + bb + ';);out geom tags qt;')
    uf = consulta('[out:json][timeout:300];relation["boundary"="administrative"]["admin_level"="4"]' + bb + ';out geom;')
    l0, a0, e = -39.6, -13.2, 1e4
    out = {"origem": [l0, a0], "escala": e, "rod": {"m": [], "p": []}, "uf": [], "ufnome": [], "cid": [], "br": [],
           "fonte": "© OpenStreetMap contributors (ODbL)"}
    refs = {}
    for el in d["elements"]:
        t = el.get("tags", {})
        if el["type"] == "node":
            if t.get("name"):
                out["cid"].append([t["name"], round((el["lon"] - l0) * e), round((el["lat"] - a0) * e), 1 if t["place"] == "city" else 0])
            continue
        g = el.get("geometry")
        if not g:
            continue
        pts = rdp([(p["lon"], p["lat"]) for p in g], 0.0015)
        out["rod"]["m" if t["highway"] in ("motorway", "trunk") else "p"].append(enc(pts, l0, a0, e))
        r = t.get("ref", "")
        if r and len(pts) >= 2:
            refs.setdefault(r.split(";")[0], []).append(pts)
    for r, lst in refs.items():
        allp = [p for seg in lst for p in seg]
        for i in range(0, len(allp), max(1, len(allp) // 4)):
            x, y = allp[i]
            out["br"].append([r, round((x - l0) * e), round((y - a0) * e)])
    siglas = {"Rio Grande do Norte": "RN", "Paraíba": "PB", "Ceará": "CE", "Pernambuco": "PE", "Alagoas": "AL",
              "Sergipe": "SE", "Bahia": "BA"}
    for rel in uf["elements"]:
        for m in rel.get("members", []):
            if m.get("type") == "way" and m.get("role") in ("outer", "") and m.get("geometry"):
                pts = rdp([(p["lon"], p["lat"]) for p in m["geometry"]], 0.003)
                if len(pts) >= 2:
                    out["uf"].append(enc(pts, l0, a0, e))
        s, b = siglas.get(rel.get("tags", {}).get("name")), rel.get("bounds")
        if s and b:
            out["ufnome"].append([s, round(((b["minlon"] + b["maxlon"]) / 2 - l0) * e), round(((b["minlat"] + b["maxlat"]) / 2 - a0) * e)])
    return out


def main():
    os.makedirs(PASTA, exist_ok=True)
    ok = 0
    for nome, f in (("mapa-ne.json", mapa_ne), ("mapa-jp.json", mapa_jp)):
        try:
            s = json.dumps(f(), separators=(",", ":"), ensure_ascii=False)
            with open(os.path.join(PASTA, nome), "w", encoding="utf-8") as fh:
                fh.write(s)
            print(f"{nome}: {len(s) // 1024} KB")
            ok += 1
        except Exception as e:  # sem internet ou OpenStreetMap fora do ar: segue sem ruas
            print(f"{nome}: não gerado ({e})", file=sys.stderr)
    return 0 if ok else 0


if __name__ == "__main__":
    sys.exit(main())
