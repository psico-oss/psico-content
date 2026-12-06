#!/usr/bin/env python3
"""
Genera inicio.json para el Inicio de Psico: tendencias de TMDB (semana)
cruzadas con el catálogo de canales_psico_v4.txt.

- Lo corre la GitHub Action .github/workflows/inicio.yml.
- El token de TMDB llega por la variable de entorno TMDB_TOKEN (secret del repo).
  Sirve tanto el "API Read Access Token" (v4, empieza con eyJ) como la "API Key" (v3).
- Solo usa la librería estándar de Python.

Salida (claves "t" y "y" iguales a las que arma la app al parsear el txt):
inicio.json:
{"version": 2, "generado": "...", "peliculas": [{"t": "...", "y": "2026", "tmdb": 123}], "series": [...],
 "arte": [{"t": "...", "y": "...", "tmdb": 123, "bd": "/backdrop.jpg", "lg": "/logo.png", "ov": "sinopsis", "ps": "/poster.jpg"}]}
portadas.json (pósters de TMDB para títulos cuya portada no es de TMDB; se completa de a poco):
{"version": 1, "m": {"clave": "/poster.jpg"}, "s": {...}, "nf": ["m|clave", ...]}
episodios.json (solo series en tendencia y agregadas recientemente):
{"version": 1, "series": [{"t": "...", "y": "...", "tmdb": 1, "temps": {"1": [{"n": 1, "t": "...", "st": "/still.jpg", "min": 42, "ov": "..."}]}}]}

El arte de títulos ya resueltos se reutiliza de la corrida anterior para no repetir llamadas a TMDB.

Filas del Inicio repartidas por plataforma (pedido de Joel, 5/12), también en inicio.json:
 "top_peliculas"/"top_series": 10 títulos en tendencia, el mejor de cada plataforma por ronda
   (1 por plataforma, después 2, después 3... hasta llegar a 10). Nexa (sin plataforma) no entra.
 "recientes_peliculas"/"recientes_series": los primeros 10 son la fila (mismo reparto), el resto
   (hasta MAX_VER_MAS) es el "Ver más", ordenado por fecha. Solo títulos con fecha real de TMDB:
   series = estreno de la serie o de una temporada que tenemos, en los últimos DIAS_SERIES días;
   películas = estreno digital (release_dates tipo 4, MX > AR > US) en los últimos DIAS_PELIS días.
   Si no alcanza para 10, la ventana se agranda (x2, x4) antes que inventar.
 Cada entrada: {"t", "y", "tmdb", "p": plataforma, "f": "AAAA-MM-DD" (solo recientes)}.
fechas.json: caché de fechas de estreno digital de películas (las series se consultan siempre).
"""
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request
import urllib.error
import time
from datetime import date, datetime, timedelta, timezone

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
SALIDA = os.environ.get("PSICO_SALIDA", "inicio.json")
SALIDA_EPISODIOS = os.environ.get("PSICO_SALIDA_EPISODIOS", "episodios.json")
MAX_RECIENTES = 20  # igual que HOME_ROW_SIZE en la app
SALIDA_PORTADAS = os.environ.get("PSICO_SALIDA_PORTADAS", "portadas.json")
MAX_BUSQUEDAS = int(os.environ.get("TMDB_MAX_BUSQUEDAS", "20000"))  # por corrida; el resto en las siguientes
HILOS = int(os.environ.get("TMDB_HILOS", "8"))  # TMDB tolera ~40 consultas/s
MAX_OV = 300        # recorte de sinopsis para que el JSON quede chico
STREAM_ID = re.compile(r"/(\d+)\.[A-Za-z0-9]+(?:\?.*)?$")  # igual que StreamIds en la app
PAGINAS = int(os.environ.get("TMDB_PAGINAS", "10"))  # 20 resultados por página
MAX_FILA = 40
FICHAS = os.environ.get("PSICO_FICHAS", "fichas.json")
SALIDA_FECHAS = os.environ.get("PSICO_SALIDA_FECHAS", "fechas.json")
# Plataformas con sección en la app (Platforms.kt). "" = Nexa, no entra en el reparto.
PLATAFORMAS_APP = ("netflix", "hbo", "prime", "disney", "paramount", "apple",
                   "crunchyroll", "lionsgate", "vix", "universal")
FILA = 10
MAX_VER_MAS = 100
DIAS_SERIES = 45
DIAS_PELIS = 90
REGIONES_DIGITAL = ("MX", "AR", "US")
IDIOMA = "es-MX"

# Mismo patrón que SeriesParser.SERIES_PATTERN en la app
SERIES_PATTERN = re.compile(r"^(.+?)\s*\((\d{4})\)\s*S\d{2}\s*.+\s*-\s*(S(\d{2})E(\d{2,3}))\s*-?\s*(.*)$")


def clave(titulo: str, anio: str) -> str:
    """Igual que TrendingRepository.key en la app."""
    t = unicodedata.normalize("NFD", titulo.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return f"{t}|{anio.strip()}"


def stream_id(url: str) -> int:
    m = STREAM_ID.search(url.strip())
    return int(m.group(1)) if m else 0


def gc_servidores_caidos():
    try:
        with open(os.environ.get("PSICO_CAIDOS", "servidores_caidos.txt"), encoding="utf-8") as f:
            return {l.split("#", 1)[0].strip().lower() for l in f} - {""}
    except FileNotFoundError:
        return set()


def gc_host(url: str) -> str:
    m = re.match(r"^[a-z]+://([^/:?#]+)", url.strip(), re.I)
    return m.group(1).lower() if m else ""


def leer_catalogo(path: str):
    """Devuelve dos índices clave -> (titulo, anio) con los títulos tal como los ve la app,
    más el ID de stream más alto por título (orden de "agregadas recientemente")
    y las temporadas de cada serie."""
    peliculas, series = {}, {}
    ids, temporadas = {}, {}
    sin_tmdb = set()  # ("m"|"s", clave) cuya portada no viene de TMDB (vacía o del proveedor)
    seccion = ""
    caidos = gc_servidores_caidos()
    with open(path, encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if not linea:
                continue
            if linea.startswith("#S "):
                seccion = linea[3:].strip()
                continue
            partes = linea.split("|")
            if len(partes) < 3 or not partes[0].strip() or not partes[2].strip():
                continue
            nombre = partes[0].strip()
            if caidos and gc_host(partes[2]) in caidos:  # mismo filtro que generar_catalogo.py
                continue
            if seccion.startswith("🎬"):  # MoviesParser.parseMovies
                m = re.search(r"\((\d{4})\)", nombre)
                anio = m.group(1) if m else ""
                titulo = re.sub(r"\(\d{4}\).*", "", nombre).strip() or nombre
                if anio:
                    k = clave(titulo, anio)
                    peliculas.setdefault(k, (titulo, anio))
                    ids[("m", k)] = max(ids.get(("m", k), 0), stream_id(partes[2]))
                    if "image.tmdb.org" not in partes[1]:
                        sin_tmdb.add(("m", k))
            elif seccion.startswith("📺"):  # SeriesParser.groupIntoSeries
                m = SERIES_PATTERN.match(nombre)
                if m:
                    titulo, anio = m.group(1).strip(), m.group(2)
                    k = clave(titulo, anio)
                    series.setdefault(k, (titulo, anio))
                    ids[("s", k)] = max(ids.get(("s", k), 0), stream_id(partes[2]))
                    temporadas.setdefault(k, set()).add(int(m.group(4)))
                    if "image.tmdb.org" not in partes[1]:
                        sin_tmdb.add(("s", k))
    return peliculas, series, ids, temporadas, sin_tmdb


def tmdb_get(ruta: str, token: str, **params):
    params["language"] = IDIOMA
    headers = {"Accept": "application/json", "User-Agent": "psico-inicio/1.0"}
    if token.startswith("eyJ"):  # v4 read access token
        headers["Authorization"] = f"Bearer {token}"
    else:  # v3 api key
        params["api_key"] = token
    url = f"https://api.themoviedb.org/3{ruta}?{urllib.parse.urlencode(params)}"
    for intento in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or intento == 3:  # 429 = demasiadas consultas: esperar y reintentar
                raise
            time.sleep(2 * (intento + 1))


def trending(tipo: str, token: str):
    resultados = []
    for pagina in range(1, PAGINAS + 1):
        resultados += tmdb_get(f"/trending/{tipo}/week", token, page=pagina).get("results", [])
    return resultados


def cruzar(resultados, indice, campo_titulo, campo_original, campo_fecha, tope=MAX_FILA):
    fila, vistos = [], set()
    for r in resultados:
        anio = (r.get(campo_fecha) or "")[:4]
        if not anio.isdigit():
            continue
        titulos = [r.get(campo_titulo) or "", r.get(campo_original) or ""]
        # El año del txt a veces difiere en uno del de TMDB (estreno en otro país)
        candidatos = [clave(t, str(int(anio) + d)) for d in (0, -1, 1) for t in titulos if t]
        encontrado = next((indice[k] for k in candidatos if k in indice), None)
        if encontrado and encontrado not in vistos:
            vistos.add(encontrado)
            fila.append({"t": encontrado[0], "y": encontrado[1], "tmdb": r.get("id")})
        if len(fila) >= tope:
            break
    return fila


# ─── Reparto por plataforma ──────────────────────────────────────────────────

def repartir(items, n=FILA):
    """items ya ordenados por prioridad (ranking o fecha), cada uno con "p".
    Ronda 1: el mejor de cada plataforma; ronda 2: el segundo; ... hasta n.
    Así queda 1-2 por plataforma y solo sube a 3+ si no hay de otras (siempre n si alcanzan)."""
    grupos = {}
    for it in items:
        grupos.setdefault(it["p"], []).append(it)
    elegidos, ronda = [], 0
    while len(elegidos) < n and any(len(g) > ronda for g in grupos.values()):
        for g in grupos.values():  # orden de plataformas = la de su mejor título
            if len(g) > ronda and len(elegidos) < n:
                elegidos.append(g[ronda])
        ronda += 1
    return elegidos


def catalogo_final_peliculas(fichas_m):
    """Películas que de verdad quedan en catalogo/pelis.tsv: generar_catalogo.py junta las que
    comparten id de TMDB y se queda con una sola (p.ej. "Spider-Man: Un nuevo día" y
    "Spider-Man: Brand New Day"). Devuelve {tmdb_id: (titulo, anio)} de las que sobreviven,
    para que el Inicio pida siempre el título que la app tiene. None si no se pudo calcular."""
    try:
        import importlib.util
        ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "generar_catalogo.py")
        spec = importlib.util.spec_from_file_location("generar_catalogo", ruta)
        gc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gc)
        with open(gc.CLASIF, encoding="utf-8") as f:
            clasif = json.load(f)
        pelis = gc.Pelis(clasif["pelis"]).armar(gc.leer_canales(TXT))
        lista = {gc.clave(t, "") for t in clasif.get("ADULTOS") or []}
        pelis = [x for x in pelis if gc.clave(x["t"], "") not in lista]
        ad = {x[2:] for x in (leer_json(FICHAS).get("ad") or []) if x.startswith("m|")}
        pelis = gc.aplicar_tmdb(pelis, fichas_m, {}, dedup=True, adultos=ad)
        return {x["tmdb"]: (x["t"], x["y"]) for x in pelis if x.get("tmdb")}
    except Exception as e:  # noqa: BLE001
        print(f"  no se pudo replicar el catálogo final: {e}")
        return None


def con_plataforma(fila, fichas_tipo, canon=None):
    """Agrega la plataforma y, si hay canon, reemplaza el título por el que conserva el catálogo
    (y descarta los que no están). Sin repetidos."""
    salida, vistos = [], set()
    for f in fila:
        ficha = fichas_tipo.get(clave(f["t"], f["y"])) or [0, 0, ""]
        p = ficha[2]
        if p not in PLATAFORMAS_APP:
            continue
        if canon is not None:
            ty = canon.get(ficha[0])
            if not ty:
                continue
            f = {**f, "t": ty[0], "y": ty[1]}
        if (f["t"], f["y"]) in vistos:
            continue
        vistos.add((f["t"], f["y"]))
        salida.append({**f, "p": p})
    return salida


def top_repartido(fila, fichas_tipo, canon=None):
    candidatos = con_plataforma(fila, fichas_tipo, canon)
    elegidos = {id(x) for x in repartir(candidatos)}
    return [{k: x[k] for k in ("t", "y", "tmdb", "p")} for x in candidatos if id(x) in elegidos]  # orden del ranking


# ─── Fechas reales de TMDB ───────────────────────────────────────────────────

def fecha_digital(tmdb_id, token):
    """Estreno digital (tipo 4) más temprano en la primera región que lo tenga; "" si no hay."""
    d = tmdb_get(f"/movie/{tmdb_id}/release_dates", token)
    por_region = {r.get("iso_3166_1"): r.get("release_dates") or [] for r in d.get("results") or []}
    for reg in REGIONES_DIGITAL:
        fechas = sorted((x.get("release_date") or "")[:10] for x in por_region.get(reg, []) if x.get("type") == 4)
        fechas = [f for f in fechas if f]
        if fechas:
            return fechas[0]
    return ""


def fecha_temporada(tmdb_id, temporadas_nuestras, hoy, token):
    """Estreno más reciente (ya emitido) de la serie o de una temporada que tenemos en el catálogo."""
    d = tmdb_get(f"/tv/{tmdb_id}", token)
    mejor = ""
    for t in d.get("seasons") or []:
        n, f = t.get("season_number") or 0, (t.get("air_date") or "")[:10]
        if n >= 1 and f and f <= hoy and n in temporadas_nuestras and f > mejor:
            mejor = f
    return mejor


def recientes_peliculas(peliculas, fichas_m, cache, hoy, token, canon=None):
    """[(fecha, clave, plataforma, tmdb)] de películas con estreno digital conocido.
    cache: {tmdb_id: "AAAA-MM-DD" | ""}; las que no tienen fecha se vuelven a consultar."""
    anio_min = int(hoy[:4]) - 2
    cand = [(k, v) for k, v in fichas_m.items()
            if k in peliculas and v[2] in PLATAFORMAS_APP and v[0] and int(k.rsplit("|", 1)[1] or 0) >= anio_min
            and (canon is None or clave(*canon.get(v[0], ("", ""))) == k)]
    pendientes = sorted({v[0] for _, v in cand if not cache.get(str(v[0]))})

    def consultar(tid):
        try:
            return tid, fecha_digital(tid, token)
        except Exception:  # noqa: BLE001
            return tid, None
    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for tid, f in ex.map(consultar, pendientes):
            if f is not None:
                cache[str(tid)] = f
    print(f"Fechas de películas: {len(cand)} candidatas, {len(pendientes)} consultadas")
    return [(cache.get(str(v[0])) or "", k, v[2], v[0]) for k, v in cand if cache.get(str(v[0]))]


def recientes_series(series, fichas_s, temporadas, hoy, token):
    cand = [(k, v) for k, v in fichas_s.items() if k in series and v[2] in PLATAFORMAS_APP and v[0]]

    def consultar(kv):
        k, v = kv
        try:
            return kv, fecha_temporada(v[0], temporadas.get(k, set()), hoy, token)
        except Exception:  # noqa: BLE001
            return kv, ""
    salida = []
    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (k, v), f in ex.map(consultar, cand):
            if f:
                salida.append((f, k, v[2], v[0]))
    print(f"Fechas de series: {len(cand)} consultadas, {len(salida)} con estreno conocido")
    return salida


def recientes_repartido(con_fecha, indice, dias, hoy):
    """Fila de 10 repartida + resto para "Ver más". Si no llega a 10, agranda la ventana."""
    con_fecha = sorted(con_fecha, reverse=True)  # más nuevo primero
    for mult in (1, 2, 4, 8):
        desde = (date.fromisoformat(hoy) - timedelta(days=dias * mult)).isoformat()
        pool = [{"t": indice[k][0], "y": indice[k][1], "tmdb": tid, "p": p, "f": f}
                for f, k, p, tid in con_fecha if desde <= f <= hoy]
        if len(pool) >= FILA or mult == 8:
            break
    fila = sorted(repartir(pool), key=lambda x: x["f"], reverse=True)
    en_fila = {id(x) for x in fila}
    print(f"  ventana {dias * mult} días: {len(pool)} títulos, fila {[x['p'] for x in fila]}")
    return fila + [x for x in pool if id(x) not in en_fila][:MAX_VER_MAS - len(fila)]


def recientes(indice, ids, tipo):
    """Las mismas que muestra la app en "agregadas recientemente": ID de stream más alto."""
    con_id = [(ids.get((tipo, k), 0), k) for k in indice if ids.get((tipo, k), 0) > 0]
    return [k for _, k in sorted(con_id, reverse=True)[:MAX_RECIENTES]]


def buscar_id(tipo: str, titulo: str, anio: str, token: str):
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in (anio, ""):  # primero con año, después sin
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        try:
            res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        except Exception as e:  # noqa: BLE001
            print(f"  búsqueda falló para {titulo}: {e}")
            return None
        if res:
            return res[0].get("id")
    return None


def arte_de(tipo: str, tmdb_id: int, token: str):
    """Backdrop sin texto, logo (es > en > cualquiera) y sinopsis en una sola llamada."""
    d = tmdb_get(f"/{tipo}/{tmdb_id}", token, append_to_response="images",
                 include_image_language="es,en,null")
    imgs = d.get("images") or {}
    backdrops = imgs.get("backdrops") or []
    sin_texto = [b for b in backdrops if not b.get("iso_639_1")]
    bd = (sin_texto[0]["file_path"] if sin_texto else d.get("backdrop_path")) or ""
    logos = imgs.get("logos") or []
    orden = {"es": 0, "en": 1}
    logos.sort(key=lambda l: (orden.get(l.get("iso_639_1"), 2), -(l.get("vote_average") or 0)))
    lg = logos[0]["file_path"] if logos else ""
    ov = (d.get("overview") or "").strip()
    if len(ov) > MAX_OV:
        ov = ov[:MAX_OV].rsplit(" ", 1)[0] + "…"
    return {"tmdb": tmdb_id, "bd": bd, "lg": lg, "ov": ov, "ps": d.get("poster_path") or ""}


def generar_arte(pedidos, anterior, token):
    """pedidos: lista de (tipo, titulo, anio, tmdb_id o None). Reutiliza lo de la corrida anterior."""
    previo = {(a.get("t"), a.get("y")): a for a in anterior}
    salida, vistos = [], set()
    for tipo, titulo, anio, tmdb_id in pedidos:
        if (titulo, anio) in vistos:
            continue
        vistos.add((titulo, anio))
        viejo = previo.get((titulo, anio))
        if viejo and "ps" in viejo and (tmdb_id is None or viejo.get("tmdb") == tmdb_id):
            salida.append(viejo)
            continue
        tmdb_id = tmdb_id or buscar_id(tipo, titulo, anio, token)
        if not tmdb_id:
            continue
        try:
            salida.append({"t": titulo, "y": anio, **arte_de(tipo, tmdb_id, token)})
        except Exception as e:  # noqa: BLE001
            print(f"  arte falló para {titulo}: {e}")
    return salida


def generar_episodios(series_pedidas, arte, temporadas, anterior, refrescar, token):
    """series_pedidas: claves de series. Las de `refrescar` (tendencias) se vuelven a pedir
    porque pueden tener episodios nuevos; el resto se reutiliza si ya estaba."""
    por_titulo = {(a["t"], a["y"]): a for a in arte}
    previo = {(s.get("t"), s.get("y")): s for s in anterior}
    salida = []
    for k, (titulo, anio) in series_pedidas:
        a = por_titulo.get((titulo, anio))
        if not a:
            continue
        viejo = previo.get((titulo, anio))
        if viejo and viejo.get("tmdb") == a["tmdb"] and k not in refrescar:
            salida.append(viejo)
            continue
        temps = {}
        for n in sorted(temporadas.get(k, [])):
            try:
                d = tmdb_get(f"/tv/{a['tmdb']}/season/{n}", token)
            except Exception:  # noqa: BLE001  (temporada que TMDB numera distinto)
                continue
            eps = []
            for e in d.get("episodes") or []:
                ov = (e.get("overview") or "").strip()
                if len(ov) > 160:
                    ov = ov[:160].rsplit(" ", 1)[0] + "…"
                eps.append({"n": e.get("episode_number"), "t": e.get("name") or "",
                            "st": e.get("still_path") or "", "min": e.get("runtime") or 0, "ov": ov})
            if eps:
                temps[str(n)] = eps
        if temps:
            salida.append({"t": titulo, "y": anio, "tmdb": a["tmdb"], "temps": temps})
    return salida


def buscar_poster(tipo: str, titulo: str, anio: str, token: str):
    """Ruta del póster de TMDB, "" si no se encontró, None si la consulta falló (reintentar después)."""
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in (anio, ""):
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        try:
            res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        except Exception:  # noqa: BLE001
            return None
        con_poster = [r for r in res if r.get("poster_path")]
        if con_poster:
            return con_poster[0]["poster_path"]
    return ""


def generar_portadas(peliculas, series, sin_tmdb, ids, anterior, token):
    """Completa portadas.json guardando lo ya resuelto y lo no encontrado.
    Primero los títulos agregados más recientemente (los que más se ven en la app)."""
    m = dict(anterior.get("m") or {})
    s = dict(anterior.get("s") or {})
    nf = set(anterior.get("nf") or [])
    pendientes = [(t, k) for t, k in sin_tmdb
                  if k not in (m if t == "m" else s) and f"{t}|{k}" not in nf
                  and k in (peliculas if t == "m" else series)]
    pendientes.sort(key=lambda tk: ids.get(tk, 0), reverse=True)
    lote = pendientes[:MAX_BUSQUEDAS]

    def resolver(tk):
        t, k = tk
        titulo, anio = (peliculas if t == "m" else series)[k]
        return tk, buscar_poster("movie" if t == "m" else "tv", titulo, anio, token)

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (t, k), ruta in ex.map(resolver, lote):
            if ruta is None:      # falló la consulta: se reintenta en la próxima corrida
                continue
            if ruta:
                (m if t == "m" else s)[k] = ruta
            else:
                nf.add(f"{t}|{k}")
    print(f"Portadas: {len(lote)} búsquedas, {len(m)} películas y {len(s)} series con póster de TMDB, "
          f"{len(pendientes) - len(lote)} pendientes")
    return {"version": 1, "m": m, "s": s, "nf": sorted(nf)}


def leer_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def escribir_si_cambio(path, nuevo, claves):
    anterior = leer_json(path)
    if anterior and {k: anterior.get(k) for k in claves} == {k: nuevo.get(k) for k in claves}:
        print(f"{path}: sin cambios.")
        return
    nuevo["generado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(nuevo, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Escrito {path}")


def main():
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        sys.exit("Falta TMDB_TOKEN (configurarlo como secret del repo).")

    peliculas, series, ids, temporadas, sin_tmdb = leer_catalogo(TXT)
    print(f"Catálogo: {len(peliculas)} películas, {len(series)} series")

    tr_movie, tr_tv = trending("movie", token), trending("tv", token)
    fila_peliculas = cruzar(tr_movie, peliculas, "title", "original_title", "release_date")
    fila_series = cruzar(tr_tv, series, "name", "original_name", "first_air_date")
    print(f"Tendencias en catálogo: {len(fila_peliculas)} películas, {len(fila_series)} series")

    # Filas repartidas por plataforma (Top 10 y agregadas recientemente)
    fichas = leer_json(FICHAS)
    fichas_m, fichas_s = fichas.get("m") or {}, fichas.get("s") or {}
    canon_m = catalogo_final_peliculas(fichas_m)
    top_peliculas = top_repartido(
        cruzar(tr_movie, peliculas, "title", "original_title", "release_date", tope=10**6), fichas_m, canon_m)
    top_series = top_repartido(
        cruzar(tr_tv, series, "name", "original_name", "first_air_date", tope=10**6), fichas_s)
    print(f"Top 10 películas: {[x['p'] for x in top_peliculas]}")
    print(f"Top 10 series: {[x['p'] for x in top_series]}")

    hoy = datetime.now(timezone.utc).date().isoformat()
    fechas = leer_json(SALIDA_FECHAS)
    cache_m = dict(fechas.get("m") or {})
    print("Recientes películas:")
    rec_p = recientes_repartido(recientes_peliculas(peliculas, fichas_m, cache_m, hoy, token, canon_m),
                                peliculas, DIAS_PELIS, hoy)
    print("Recientes series:")
    rec_s = recientes_repartido(recientes_series(series, fichas_s, temporadas, hoy, token),
                                series, DIAS_SERIES, hoy)
    escribir_si_cambio(SALIDA_FECHAS, {"version": 1, "m": cache_m}, ["version", "m"])

    # Arte (backdrop, logo, sinopsis) para tendencias y agregadas recientemente
    anterior = leer_json(SALIDA)
    rec_series = [clave(x["t"], x["y"]) for x in rec_s[:MAX_RECIENTES]]
    pedidos = (
        [("movie", f["t"], f["y"], f.get("tmdb")) for f in top_peliculas + fila_peliculas]
        + [("tv", f["t"], f["y"], f.get("tmdb")) for f in top_series + fila_series]
        + [("movie", f["t"], f["y"], f.get("tmdb")) for f in rec_p[:MAX_RECIENTES]]
        + [("tv", f["t"], f["y"], f.get("tmdb")) for f in rec_s[:MAX_RECIENTES]]
    )
    arte = generar_arte(pedidos, anterior.get("arte") or [], token)
    print(f"Arte: {len(arte)} títulos")

    nuevo = {"version": 3, "peliculas": fila_peliculas, "series": fila_series,
             "top_peliculas": top_peliculas, "top_series": top_series,
             "recientes_peliculas": rec_p, "recientes_series": rec_s, "arte": arte}
    escribir_si_cambio(SALIDA, nuevo, [k for k in nuevo])

    # Episodios con miniatura: solo series en tendencia y recientes
    claves_tendencia = [clave(f["t"], f["y"]) for f in top_series + fila_series]
    pedidas, vistas = [], set()
    for k in claves_tendencia + rec_series:
        if k in series and k not in vistas:
            vistas.add(k)
            pedidas.append((k, series[k]))
    episodios = generar_episodios(pedidas, arte, temporadas,
                                  leer_json(SALIDA_EPISODIOS).get("series") or [],
                                  set(claves_tendencia), token)
    print(f"Episodios: {len(episodios)} series")
    escribir_si_cambio(SALIDA_EPISODIOS, {"version": 1, "series": episodios}, ["version", "series"])

    # Pósters de TMDB para el resto del catálogo (respaldo de las portadas del proveedor)
    portadas = generar_portadas(peliculas, series, sin_tmdb, ids, leer_json(SALIDA_PORTADAS), token)
    escribir_si_cambio(SALIDA_PORTADAS, portadas, ["version", "m", "s", "nf"])


if __name__ == "__main__":
    main()

    main()

