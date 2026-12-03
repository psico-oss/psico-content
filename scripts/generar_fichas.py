#!/usr/bin/env python3
"""
Fichas de TMDB para todo el catálogo de Psico: calificación (estrellas), plataforma y póster.
También recupera títulos que el proveedor publica sin año (sin_anio.txt) buscando el año en TMDB.

- Lo corre la GitHub Action antes que generar_inicio.py.
- El token de TMDB llega por TMDB_TOKEN (secret del repo). Solo usa la librería estándar.

Pasos:
1. sin_anio.txt (mismo formato que el catálogo, nombres sin "(año)") -> busca el año de cada título
   (caché en anios.json) y reescribe el bloque final de canales_psico_v4.txt que empieza en
   la línea MARCA. Solo entran títulos con año >= ANIO_MIN y que no estén ya en el catálogo.
2. fichas.json: {"version": 1, "m": {clave: [tmdb_id, nota_x10, "plataforma", "/poster.jpg", "sinopsis",
   "/backdrop.jpg"]}, "s": {...},
   "nf": ["m|clave", ...]}. Clave = TrendingRepository.key(título, año).
   plataforma: netflix | hbo | prime | disney | paramount | apple | crunchyroll | "" (ninguna).
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
SIN_ANIO = os.environ.get("PSICO_SIN_ANIO", "sin_anio.txt")
ANIOS = os.environ.get("PSICO_ANIOS", "anios.json")
SALIDA = os.environ.get("PSICO_SALIDA_FICHAS", "fichas.json")
MAX_CONSULTAS = int(os.environ.get("TMDB_MAX_FICHAS", "15000"))  # títulos por corrida; el resto sigue en la próxima
HILOS = int(os.environ.get("TMDB_HILOS", "8"))
ANIO_MIN = 2000
MAX_OV = 220            # sinopsis recortada para que el JSON no pese de más
MIN_VOTOS = 5            # menos votos que esto: sin estrellas
REGIONES = ("MX", "AR", "US")
IDIOMA = "es-MX"
MARCA = "#RECUPERADOS CON TMDB (lo escribe la Action: no editar debajo)"

SERIES_PATTERN = re.compile(r"^(.+?)\s*\((\d{4})\)\s*S\d{2}\s*.+\s*-\s*(S(\d{2})E(\d{2,3}))\s*-?\s*(.*)$")
EP_SIN_ANIO = re.compile(r"^(.+?)\s+S(\d{2})\s+.+?\s-\s(S\d{2}E\d{2,3})(.*)$")

# Nombre del proveedor en TMDB -> id de Platforms en la app (orden = prioridad si hay varios)
PLATAFORMAS = [
    ("netflix", ("netflix",)),
    ("disney", ("disney plus", "disney+")),
    ("hbo", ("hbo max", "max")),
    ("prime", ("amazon prime video", "prime video")),
    ("paramount", ("paramount plus", "paramount+")),
    ("apple", ("apple tv plus", "apple tv+")),
    ("crunchyroll", ("crunchyroll",)),
    ("star", ("star plus", "star+")),          # Star+ (hoy dentro de Disney+ en LatAm)
    ("dazn", ("dazn",)),
    ("vix", ("vix", "vix premium")),
    ("universal", ("universal plus", "universal+")),
    ("peacock", ("peacock", "peacock premium")),
    ("hulu", ("hulu",)),
    ("mgm", ("mgm plus", "mgm+")),  # "MGM+ Amazon Channel" cae en Prime Video
    ("lionsgate", ("lionsgate plus", "lionsgate+", "starz", "starzplay")),
    ("pluto", ("pluto tv",)),
    ("claro", ("claro video",)),
    ("movistar", ("movistar plus", "movistar+", "movistar tv")),
    ("amc", ("amc plus", "amc+")),
    ("mubi", ("mubi",)),
    ("flow", ("flow",)),
    ("tubi", ("tubi tv", "tubi")),
]
# Cualquier otro servicio de suscripción se guarda igual, con un id armado de su nombre
# (p.ej. "filmin"), para poder sumarle una sección después sin volver a consultar TMDB.


def norm(t: str) -> str:
    t = unicodedata.normalize("NFD", t.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def clave(titulo: str, anio: str) -> str:
    return f"{norm(titulo)}|{anio.strip()}"


def tmdb_get(ruta: str, token: str, **params):
    params.setdefault("language", IDIOMA)
    params = {k: v for k, v in params.items() if v is not None}
    headers = {"Accept": "application/json", "User-Agent": "psico-fichas/1.0"}
    if token.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {token}"
    else:
        params["api_key"] = token
    url = f"https://api.themoviedb.org/3{ruta}?{urllib.parse.urlencode(params)}"
    for intento in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or intento == 3:
                raise
            time.sleep(2 * (intento + 1))


def leer_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def escribir_json(path, obj):
    obj["generado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


# ─── catálogo ────────────────────────────────────────────────────────────────

def leer_catalogo(lineas):
    """Títulos como los arma la app: {clave: (titulo, anio)} para películas y series."""
    peliculas, series, seccion = {}, {}, ""
    for linea in lineas:
        linea = linea.strip()
        if linea.startswith("#S "):
            seccion = linea[3:].strip()
            continue
        partes = linea.split("|")
        if linea.startswith("#") or len(partes) < 3:
            continue
        nombre = partes[0].strip()
        if seccion.startswith("🎬"):
            m = re.search(r"\((\d{4})\)", nombre)
            if m:
                titulo = re.sub(r"\(\d{4}\).*", "", nombre).strip() or nombre
                peliculas.setdefault(clave(titulo, m.group(1)), (titulo, m.group(1)))
        elif seccion.startswith("📺"):
            m = SERIES_PATTERN.match(nombre)
            if m:
                series.setdefault(clave(m.group(1).strip(), m.group(2)), (m.group(1).strip(), m.group(2)))
    return peliculas, series


def elegir(resultados, titulo, anio, campo_t, campo_o, campo_f, estricto):
    """Mejor resultado de una búsqueda: título igual (normalizado) y año a ±1; si no, el primero."""
    objetivo = norm(titulo)
    iguales = [r for r in resultados if objetivo in (norm(r.get(campo_t) or ""), norm(r.get(campo_o) or ""))]
    if anio:
        cerca = [r for r in iguales if (r.get(campo_f) or "")[:4].isdigit()
                 and abs(int(r[campo_f][:4]) - int(anio)) <= 1]
        if cerca:
            return cerca[0]
    if iguales:
        return max(iguales, key=lambda r: r.get("popularity") or 0)
    return None if estricto else (resultados[0] if resultados else None)


def buscar(tipo, titulo, anio, token, estricto=False):
    campos = ("title", "original_title", "release_date") if tipo == "movie" else \
             ("name", "original_name", "first_air_date")
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in ((anio, "") if anio else ("",)):
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        r = elegir(res, titulo, anio, *campos, estricto=estricto or not a)
        if r:
            return r
    return None


# ─── 1. títulos sin año ──────────────────────────────────────────────────────

def recuperar_sin_anio(token):
    """Reescribe el bloque MARCA del txt con los títulos de sin_anio.txt que tienen año en TMDB."""
    if not os.path.exists(SIN_ANIO):
        return
    with open(TXT, encoding="utf-8") as f:
        lineas = f.read().split("\n")
    if MARCA in lineas:
        lineas = lineas[: lineas.index(MARCA)]
    peliculas, series = leer_catalogo(lineas)

    # Agrupar sin_anio.txt por título
    bloques, seccion = [], ""
    pedidos = {}  # ("m"|"s", norm) -> titulo
    with open(SIN_ANIO, encoding="utf-8") as f:
        for linea in f:
            linea = linea.rstrip("\n")
            if linea.startswith("#S "):
                seccion = linea[3:].strip()
                continue
            partes = linea.split("|")
            if len(partes) < 3:
                continue
            nombre = partes[0].strip()
            if seccion.startswith("📺"):
                m = EP_SIN_ANIO.match(nombre)
                if not m:
                    continue
                pedidos[("s", norm(m.group(1)))] = m.group(1).strip()
                bloques.append((seccion, "s", m.group(1).strip(), m, partes))
            elif seccion.startswith("🎬"):
                pedidos[("m", norm(nombre))] = nombre
                bloques.append((seccion, "m", nombre, None, partes))

    cache = leer_json(ANIOS)
    cache.pop("generado", None)
    previo = dict(cache)
    faltan = [k for k in pedidos if f"{k[0]}|{k[1]}" not in cache][:MAX_CONSULTAS]

    def resolver(k):
        try:
            r = buscar("movie" if k[0] == "m" else "tv", pedidos[k], "", token, estricto=True)
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return k, None
        f = (r or {}).get("release_date" if k[0] == "m" else "first_air_date") or ""
        return k, f[:4] if f[:4].isdigit() else ""

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for k, anio in ex.map(resolver, faltan):
            if anio is not None:
                cache[f"{k[0]}|{k[1]}"] = anio
    if cache != previo:
        escribir_json(ANIOS, cache)

    salida, actual, agregados = [MARCA], None, set()
    for seccion, tipo, titulo, m, partes in bloques:
        anio = cache.get(f"{tipo}|{norm(titulo)}") or ""
        if not anio or int(anio) < ANIO_MIN:
            continue
        k = clave(titulo, anio)
        if k in (peliculas if tipo == "m" else series) and (tipo, k) not in agregados:
            continue  # ya está en el catálogo con año
        agregados.add((tipo, k))
        if seccion != actual:
            salida.append(f"#S {seccion}")
            actual = seccion
        base = f"{titulo} ({anio})"
        if tipo == "m":
            nombre = base
        else:
            nombre = f"{base} S{m.group(2)} {base} - {m.group(3)}{m.group(4)}"
        salida.append("|".join([nombre] + partes[1:]))
    with open(TXT, "w", encoding="utf-8") as f:
        f.write("\n".join(lineas).rstrip("\n") + "\n" + "\n".join(salida) + "\n")
    print(f"Sin año: {len(pedidos)} títulos, {len(faltan)} consultados, "
          f"{len({a for a in agregados})} recuperados")


# ─── 2. fichas ───────────────────────────────────────────────────────────────

def normalizar_plataforma(pid: str) -> str:
    """Los canales de Amazon (Looke, Sony One, Diamond Films...) son películas y series
    dentro de Prime Video: se agrupan ahí, como pidió Joel."""
    return "prime" if pid.endswith("amazonchannel") else pid


def plataforma(tipo, tmdb_id, token):
    d = tmdb_get(f"/{tipo}/{tmdb_id}/watch/providers", token, language=None).get("results", {})
    otro = ""
    for region in REGIONES:
        flat = (d.get(region) or {}).get("flatrate") or []
        nombres = [norm(p.get("provider_name") or "") for p in sorted(flat, key=lambda p: p.get("display_priority", 99))]
        for nombre in nombres:
            if nombre.endswith("amazon channel"):
                return "prime"  # canales de Amazon (MGM+, Looke, Sony One...): dentro de Prime Video
            for pid, alias in PLATAFORMAS:
                if any(nombre == norm(a) or nombre.startswith(norm(a) + " ") for a in alias):
                    return pid
            if not otro and nombre:
                otro = nombre.replace(" ", "")
    return normalizar_plataforma(otro)


def generar_fichas(token):
    with open(TXT, encoding="utf-8") as f:
        peliculas, series = leer_catalogo(f.read().split("\n"))
    anterior = leer_json(SALIDA)
    m, s = dict(anterior.get("m") or {}), dict(anterior.get("s") or {})
    nf = set(anterior.get("nf") or [])
    pendientes = [("m", k) for k in peliculas if k not in m and f"m|{k}" not in nf] + \
                 [("s", k) for k in series if k not in s and f"s|{k}" not in nf]
    # Primero lo más nuevo (más visto en la app)
    pendientes.sort(key=lambda tk: (peliculas if tk[0] == "m" else series)[tk[1]][1], reverse=True)
    lote = pendientes[:MAX_CONSULTAS]

    def resolver(tk):
        t, k = tk
        titulo, anio = (peliculas if t == "m" else series)[k]
        tipo = "movie" if t == "m" else "tv"
        try:
            r = buscar(tipo, titulo, anio, token)
            if not r:
                return tk, ""
            votos = r.get("vote_count") or 0
            nota = round((r.get("vote_average") or 0) * 10) if votos >= MIN_VOTOS else 0
            ov = (r.get("overview") or "").strip()
            if len(ov) > MAX_OV:
                ov = ov[:MAX_OV].rsplit(" ", 1)[0] + "…"
            return tk, [r["id"], nota, plataforma(tipo, r["id"], token), r.get("poster_path") or "",
                        ov, r.get("backdrop_path") or ""]
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return tk, None

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (t, k), ficha in ex.map(resolver, lote):
            if ficha is None:
                continue
            if ficha:
                (m if t == "m" else s)[k] = ficha
            else:
                nf.add(f"{t}|{k}")
    # Reaplicar el agrupamiento de plataformas a las fichas guardadas
    for d in (m, s):
        for v in d.values():
            if len(v) > 2:
                v[2] = normalizar_plataforma(v[2])
    # Quitar fichas de títulos que ya no están en el catálogo
    m = {k: v for k, v in m.items() if k in peliculas}
    s = {k: v for k, v in s.items() if k in series}
    print(f"Fichas: {len(lote)} consultas, {len(m)} películas y {len(s)} series, "
          f"{len(pendientes) - len(lote)} pendientes")
    conteo = {}
    for f in list(m.values()) + list(s.values()):
        conteo[f[2] or "(ninguna)"] = conteo.get(f[2] or "(ninguna)", 0) + 1
    print("Plataformas:", dict(sorted(conteo.items(), key=lambda kv: -kv[1])))
    nuevo = {"version": 1, "m": m, "s": s, "nf": sorted(nf)}
    if {k: anterior.get(k) for k in ("m", "s", "nf")} != {k: nuevo[k] for k in ("m", "s", "nf")}:
        escribir_json(SALIDA, nuevo)


def main():
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        sys.exit("Falta TMDB_TOKEN (configurarlo como secret del repo).")
    recuperar_sin_anio(token)
    generar_fichas(token)


if __name__ == "__main__":
    main()
