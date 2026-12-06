#!/usr/bin/env python3
"""
Control diario de servidores (pedido de Joel, 6/12): prueba 2 títulos al azar de cada servidor del
catálogo (una película y un episodio cuando el servidor tiene los dos) y avisa con un issue de GitHub
si un servidor dejó de responder. Lo corre .github/workflows/servidores.yml.

- Un servidor está caído cuando fallan todas sus pruebas. "Responde" = 200/206 con bytes de video
  (MKV, MP4 o MPEG-TS), o 429 (límite de conexiones: el servidor está vivo).
- Si fallan todos los servidores a la vez, lo más probable es que bloqueen a GitHub y no que estén
  todos caídos: el aviso lo dice.
- Issue abierto por servidor caído, con título "[servidores] <host> no responde". Cuando vuelve,
  se comenta y se cierra. GitHub manda mail por cada issue nuevo.
- También prueba los hosts de servidores_caidos.txt, para avisar si alguno volvió (reactivarlo es
  borrar su línea).
- El repo es público: el log y los issues muestran solo host y código, nunca URLs (llevan usuario/clave).
Solo usa la librería estándar. Sin GITHUB_TOKEN imprime el resultado y no toca issues.
"""
import json
import os
import random
import re
import sys
import urllib.error
import urllib.request

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
CAIDOS = os.environ.get("PSICO_CAIDOS", "servidores_caidos.txt")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
PREFIJO = "[servidores] "
UA = "Mozilla/5.0 (Linux; Android 11) ExoPlayerLib/2.19.1"


def host(url):
    m = re.match(r"^[a-z]+://([^/:?#]+)", url.strip(), re.I)
    return m.group(1).lower() if m else ""


def servidores_caidos():
    try:
        with open(CAIDOS, encoding="utf-8") as f:
            return {l.split("#", 1)[0].strip().lower() for l in f} - {""}
    except FileNotFoundError:
        return set()


def muestras():
    """host -> {"peli": [urls], "serie": [urls]} desde el txt del catálogo."""
    por_host = {}
    seccion = ""
    with open(TXT, encoding="utf-8") as f:
        for linea in f:
            t = linea.strip()
            if t.startswith("#S "):
                seccion = t[3:].strip()
                continue
            partes = t.split("|")
            if len(partes) < 3 or not partes[2].strip():
                continue
            tipo = "peli" if seccion.startswith("🎬") else "serie" if seccion.startswith("📺") else ""
            h = host(partes[2])
            if tipo and h:
                por_host.setdefault(h, {"peli": [], "serie": []})[tipo].append(partes[2].strip())
    return por_host


def es_video(b):
    return b[:4] == b"\x1a\x45\xdf\xa3" or b[4:8] == b"ftyp" or (len(b) > 0 and b[0] == 0x47)


def probar(url):
    """Devuelve (ok, detalle) sin incluir la URL."""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-1023", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            b = r.read(1024)
            if r.status in (200, 206) and es_video(b):
                return True, f"{r.status} video"
            return False, f"{r.status} no es video"
    except urllib.error.HTTPError as e:
        return e.code == 429, f"HTTP {e.code}"
    except Exception as e:  # timeout, DNS, conexión rechazada, TLS
        return False, type(e).__name__


def gh(metodo, ruta, datos=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}{ruta}", method=metodo,
        data=json.dumps(datos).encode() if datos is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                 "User-Agent": "psico-vigilar-servidores"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def main():
    caidos = servidores_caidos()
    resultados = {}  # host -> (vivo, [detalles])
    for h, urls in sorted(muestras().items()):
        elegidas = [random.choice(urls[t]) for t in ("peli", "serie") if urls[t]]
        if len(elegidas) < 2:  # servidor con un solo tipo: dos del mismo
            todas = urls["peli"] + urls["serie"]
            elegidas = random.sample(todas, min(2, len(todas)))
        pruebas = [probar(u) for u in elegidas]
        vivo = any(ok for ok, _ in pruebas)
        resultados[h] = (vivo, [d for _, d in pruebas])
        marca = " (en servidores_caidos.txt)" if h in caidos else ""
        print(f"{'OK   ' if vivo else 'CAÍDO'} {h}{marca}: {', '.join(d for _, d in pruebas)}")

    todos_caidos = resultados and not any(v for v, _ in resultados.values())
    if not TOKEN or not REPO:
        print("Sin GITHUB_TOKEN: no se tocan issues.")
        return

    abiertos = {}
    for i in gh("GET", "/issues?state=open&per_page=100") or []:
        if i.get("pull_request") is None and i["title"].startswith(PREFIJO):
            abiertos[i["title"][len(PREFIJO):].split(" ", 1)[0]] = i["number"]

    for h, (vivo, detalles) in resultados.items():
        en_lista = h in caidos
        if not vivo and h not in abiertos and not en_lista:
            cuerpo = (f"El control diario no pudo reproducir ninguno de los títulos de prueba de **{h}** "
                      f"({', '.join(detalles)}).\n\nPara sacar sus títulos del catálogo, agregá `{h}` a "
                      "`servidores_caidos.txt`. Este aviso se cierra solo cuando el servidor vuelva.")
            if todos_caidos:
                cuerpo += ("\n\n**Ojo:** fallaron todos los servidores a la vez. Lo más probable es que "
                           "bloqueen las conexiones desde GitHub, no que estén todos caídos. Probalo desde la app.")
            gh("POST", "/issues", {"title": f"{PREFIJO}{h} no responde", "body": cuerpo})
            print(f"aviso abierto: {h}")
        elif vivo and en_lista and h not in abiertos:
            gh("POST", "/issues", {"title": f"{PREFIJO}{h} volvió a responder",
                                   "body": f"**{h}** está en `servidores_caidos.txt` pero hoy respondió "
                                           f"({', '.join(detalles)}). Si querés reactivarlo, borrá su línea."})
            print(f"aviso abierto: {h} volvió")
        elif h in abiertos and ((vivo and not en_lista) or (not vivo and en_lista)):
            msg = "Volvió a responder." if vivo else "Ya está en servidores_caidos.txt."
            gh("POST", f"/issues/{abiertos[h]}/comments", {"body": f"{msg} ({', '.join(detalles)}). Cierro el aviso."})
            gh("PATCH", f"/issues/{abiertos[h]}", {"state": "closed"})
            print(f"aviso cerrado: {h}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
