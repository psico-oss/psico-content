#!/usr/bin/env python3
"""
Segunda vuelta para lo que sigue sin sinopsis o sin póster después de generar_fichas.py.

- Sinopsis: junta el texto en inglés (TMDB en-US; si TMDB no tiene el título, Wikipedia en inglés)
  en ingles.json. Las traducciones al español viven en traducciones.json (las hace Claude a mano,
  en tandas, a partir de ingles.json) y generar_catalogo.py las usa cuando falta la sinopsis.
- Pósters: el póster de TMDB en cualquier idioma (/images) o la imagen del artículo de Wikipedia en
  inglés; se escribe directo en fichas.json (campo 3; URL completa si viene de Wikipedia).

ingles.json: {"version": 1, "m": {clave: "texto en inglés" | ""}, "s": {...}}
  "" = ya se buscó y no hay texto. Las claves ya presentes no se vuelven a consultar.
Solo usa la librería estándar. Lo corre la Action después de generar_fichas.py.
"""
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import generar_fichas as gf  # noqa: E402

INGLES = os.environ.get("PSICO_INGLES", "ingles.json")
TRADUCCIONES = os.environ.get("PSICO_TRADUCCIONES", "traducciones.json")
MAX = int(os.environ.get("TMDB_MAX_INGLES", "6000"))


def wiki_en(tipo, titulo, anio):
    """(texto, póster) del artículo de en.wikipedia que coincide con el título y menciona el año."""
    tipo_en = "film" if tipo == "movie" else "TV series"
    for t in gf.variantes_titulo(titulo):
        d = gf.wiki_get("en.wikipedia.org", action="query", list="search", srsearch=f"{t} {anio} {tipo_en}",
                        srlimit="5", srprop="")
        for r in (d.get("query") or {}).get("search") or []:
            base = re.sub(r"\s*\(.*\)\s*$", "", r.get("title") or "")
            if gf.norm(base) != gf.norm(t):
                continue
            p = gf.wiki_get("en.wikipedia.org", action="query", prop="extracts|pageimages", titles=r["title"],
                            explaintext="1", exsectionformat="wiki", redirects="1", piprop="thumbnail",
                            pithumbsize="342")
            pags = (p.get("query") or {}).get("pages") or []
            if not pags or pags[0].get("missing"):
                continue
            texto = pags[0].get("extract") or ""
            if anio and anio not in texto[:600] + r["title"]:
                continue  # mismo nombre, otra obra
            m = re.search(r"^==\s*(plot|synopsis|premise|summary)\s*==\s*$", texto, re.IGNORECASE | re.MULTILINE)
            cuerpo = texto[m.end():] if m else texto
            cuerpo = re.split(r"^==", cuerpo, maxsplit=1, flags=re.MULTILINE)[0]
            return gf.recortar(cuerpo), ((pags[0].get("thumbnail") or {}).get("source") or "")
    return "", ""


def poster_tmdb(tipo, tmdb_id, token):
    d = gf.tmdb_get(f"/{tipo}/{tmdb_id}/images", token, language=None)
    ps = sorted(d.get("posters") or [], key=lambda p: (-(p.get("vote_average") or 0), -(p.get("width") or 0)))
    return ps[0]["file_path"] if ps else ""


def main():
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        sys.exit("Falta TMDB_TOKEN (configurarlo como secret del repo).")
    with open(gf.TXT, encoding="utf-8") as f:
        peliculas, series = gf.leer_catalogo(f.read().split("\n"))
    fichas = gf.leer_json(gf.SALIDA)
    ingles = gf.leer_json(INGLES)
    trad = gf.leer_json(TRADUCCIONES)
    cache = {"m": dict(ingles.get("m") or {}), "s": dict(ingles.get("s") or {})}
    adultos = set(fichas.get("ad") or [])

    trabajo = []  # (t, clave, necesita_texto, necesita_poster)
    for t, cat in (("m", peliculas), ("s", series)):
        fs = fichas.get(t) or {}
        for k in cat:
            if f"{t}|{k}" in adultos:
                continue
            v = fs.get(k)
            texto = bool(v and len(v) > 4 and v[4]) or bool((trad.get(t) or {}).get(k))
            poster = bool(v and len(v) > 3 and v[3])
            if k in cache[t]:
                continue  # ya consultado
            if not texto or not poster:
                trabajo.append((t, k, not texto, not poster))
    trabajo = trabajo[:MAX]

    def resolver(item):
        t, k, falta_texto, falta_poster = item
        tipo = "movie" if t == "m" else "tv"
        titulo, anio = (peliculas if t == "m" else series)[k]
        v = (fichas.get(t) or {}).get(k)
        tmdb_id = int(v[0] or 0) if v else 0
        texto, poster = "", ""
        try:
            if tmdb_id > 0:
                if falta_texto:
                    texto = gf.recortar(gf.tmdb_get(f"/{tipo}/{tmdb_id}", token, language="en-US").get("overview") or "")
                if falta_poster:
                    poster = poster_tmdb(tipo, tmdb_id, token)
            if (falta_texto and not texto) or (falta_poster and not poster):
                wt, wp = wiki_en(tipo, titulo, anio)
                texto = texto or (wt if falta_texto else "")
                poster = poster or (wp if falta_poster else "")
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return item, None
        return item, (texto, poster)

    textos = posters = 0
    with ThreadPoolExecutor(max_workers=gf.WIKI_HILOS) as ex:
        for (t, k, falta_texto, _fp), res in ex.map(resolver, trabajo):
            if res is None:
                continue
            texto, poster = res
            cache[t][k] = texto
            textos += bool(texto)
            if poster:
                fs = fichas.setdefault(t, {})
                v = fs.get(k) or [0, 0, "", "", "", "", "", "wiki"]
                v = (list(v) + [0, 0, "", "", "", "", "", ""])[:8]
                v[3] = poster
                fs[k] = v
                posters += 1
    # Lo traducido ya no hace falta guardarlo en inglés
    for t in ("m", "s"):
        for k in list(cache[t]):
            if k in (trad.get(t) or {}):
                del cache[t][k]
    pend = sum(1 for t in ("m", "s") for x in cache[t].values() if x)
    print(f"Inglés: {len(trabajo)} consultas, {textos} textos nuevos, {posters} pósters nuevos, "
          f"{pend} textos esperando traducción")
    gf.escribir_json(INGLES, {"version": 1, "m": cache["m"], "s": cache["s"]})
    if posters:
        gf.escribir_json(gf.SALIDA, fichas)


if __name__ == "__main__":
    main()
