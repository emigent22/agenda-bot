"""Bot de Telegram: responde /agenda (hoy) y /manana con la agenda deportiva.
Usa Cloudflare Workers AI para generar el flyer completo (con respaldo local en flyer.py).
Solo usa librerias estandar de Python.
"""
import base64
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import flyer
from canales import separar

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDOS = {"/agenda": 0, "/manana": 1}  # dias a partir de hoy
ARGENTINA = timezone(timedelta(hours=-3))

CF_DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"

# Competencias que se muestran (en minusculas y sin acentos)
COMPETENCIAS = [
    "primera nacional", "primera b", "copa libertadores", "copa sudamericana",
    "copa argentina", "la liga ea sports", "premier league", "ligue 1",
    "champions league", "mundial de clubes", "nba", "ufc", "mls", "boxeo",
]
# Torneos con nombre parecido que no se quieren
EXCLUIR = (
    r"\b(afc|caf|concacaf|ofc) champions|champions league (femenina|elite|asia)|"
    r"premier league (rusa|de |ucrania|escocia|egipto)|ligue 1 (de |argel|tunez)|nba g league"
)


def sin_acentos(texto):
    texto = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


def interesa(fila):
    fila = sin_acentos(fila)
    if re.search(EXCLUIR, fila):
        return False
    return any(re.search(rf"\b{re.escape(c)}\b", fila) for c in COMPETENCIAS)


ultimas = {}  # por chat: eventos de la ultima lista enviada


class LectorTablas(HTMLParser):
    """Convierte cada fila de las tablas de la pagina en una linea de texto."""

    def __init__(self):
        super().__init__()
        self.filas, self.celdas, self.texto = [], [], []
        self.en_fila = False
        self.ignorar = 0
        self.fecha = None  # ultima fecha vista en la pagina
        self.imagenes = []  # imagenes de la celda actual
        self.detalle = {}  # (fecha, fila) -> [(texto, imagenes)]
        self.actual = []
        self.logos = {}  # nombre (texto alternativo) -> imagen

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.ignorar += 1
        elif tag == "tr":
            self._cerrar_fila()
            self.en_fila = True
        elif tag in ("td", "th"):
            self._cerrar_celda()
        elif tag == "img":
            nombre = (a.get("alt") or a.get("title") or "").strip()
            origen = a.get("data-src") or a.get("src") or ""
            if origen.startswith("data:"):
                origen = ""
            if nombre and origen:
                self.logos.setdefault(nombre.lower(), origen)
            if self.en_fila and origen:
                self.imagenes.append(origen)
            if self.en_fila and nombre:
                self.texto.append(" " + nombre + " ")
        elif tag in ("li", "br", "div", "p") and self.en_fila:
            self.texto.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.ignorar = max(0, self.ignorar - 1)
        elif tag in ("td", "th"):
            self._cerrar_celda()
        elif tag in ("tr", "table"):
            self._cerrar_fila()

    def handle_data(self, data):
        if self.ignorar:
            return
        fecha = re.search(r"\b\d{1,2}/\d{1,2}/\d{4}\b", data)
        if fecha:
            self.fecha = datetime.strptime(fecha.group(), "%d/%m/%Y").date()
        if self.en_fila:
            self.texto.append(data)

    def _cerrar_celda(self):
        partes = []
        for palabra in "".join(self.texto).split():
            if not partes or partes[-1] != palabra:  # evita "ESPN ESPN" (logo + texto)
                partes.append(palabra)
        mitad = len(partes) // 2
        if mitad and partes[:mitad] == partes[mitad:]:  # "River Plate River Plate"
            partes = partes[:mitad]
        if partes:
            self.celdas.append(" ".join(partes))
            self.actual.append((" ".join(partes), self.imagenes))
        self.texto, self.imagenes = [], []

    def _cerrar_fila(self):
        self._cerrar_celda()
        if self.celdas:
            fila = (self.fecha, " | ".join(self.celdas))
            self.filas.append(fila)
            self.detalle[fila] = self.actual
        self.celdas, self.actual, self.en_fila = [], [], False


def leer_pagina(html):
    lector = LectorTablas()
    lector.feed(html)
    lector.close()
    lector._cerrar_fila()
    return lector


def leer_filas(html):
    return leer_pagina(html).filas


def armar_mensajes(filas, limite=3800):
    """Telegram admite hasta 4096 caracteres por mensaje: se divide en partes."""
    mensajes, actual = [], ""
    for fila in filas:
        fila = fila[:limite]
        if actual and len(actual) + len(fila) + 2 > limite:
            mensajes.append(actual)
            actual = ""
        actual += fila + "\n\n"
    if actual:
        mensajes.append(actual)
    return mensajes


def mostrar(linea):
    """Pone | entre los canales."""
    partes = linea.split(" | ")
    if len(partes) >= 5 and re.match(r"\d+\. ", linea):
        partes[4:] = separar(" ".join(partes[4:]))
    return " | ".join(partes)


def filtrar(filas, dia):
    del_dia = [texto for fecha, texto in filas if fecha == dia]
    if not del_dia:
        return [f"No encontré la agenda del {dia:%d/%m} en la página."]
    elegidas = [texto for texto in del_dia if interesa(texto)]
    if not elegidas:
        return [f"El {dia:%d/%m} no hay eventos de tus competencias."]
    numeradas = [f"{n}. {texto}" for n, texto in enumerate(elegidas, 1)]
    return [f"AGENDA DEL {dia:%d/%m}"] + numeradas + ["Mandame el número del evento para el flyer."]


def obtener_agenda(chat_id, dias):
    pedido = urllib.request.Request(PAGINA, headers={"User-Agent": "agenda-bot/1.0"})
    for intento in range(1, 4):  # la pagina a veces tarda: hasta 3 intentos
        try:
            with urllib.request.urlopen(pedido, timeout=60) as r:
                html = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
            break
        except OSError as error:
            print(f"Intento {intento} fallido:", error, flush=True)
            if intento == 3 or getattr(error, "code", None) in (403, 429):
                raise
            time.sleep(5)
    dia = datetime.now(ARGENTINA).date() + timedelta(days=dias)
    lector = leer_pagina(html)
    lineas = filtrar(lector.filas, dia)
    eventos = []
    if len(lineas) > 2:
        for linea in lineas[1:-1]:  # sin el titulo ni la instruccion final
            if ". " in linea:
                texto = linea.split(". ", 1)[1]
                eventos.append((linea, texto, lector.detalle.get((dia, texto), []), lector.logos, dia))
    ultimas[chat_id] = eventos
    return armar_mensajes([mostrar(l) for l in lineas])


def generar_imagen_cloudflare(prompt, steps=8):
    """Genera una imagen con Cloudflare Workers AI y devuelve los bytes."""
    account_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CF_API_TOKEN", "").strip()
    model = os.environ.get("CF_IMAGE_MODEL", CF_DEFAULT_MODEL).strip()

    if not account_id or not api_token:
        raise RuntimeError("Faltan CF_ACCOUNT_ID o CF_API_TOKEN en las variables de entorno")

    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    payload = json.dumps({
        "prompt": prompt,
        "steps": max(1, min(int(steps), 8)),
    }).encode("utf-8")

    pedido = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(pedido, timeout=120) as r:
            content_type = (r.headers.get("Content-Type") or "").lower()
            raw = r.read()
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"Cloudflare HTTP {e.code}: {detalle[:300]}") from e

    if "application/json" in content_type:
        data = json.loads(raw.decode("utf-8", "replace"))
        if not data.get("success", True):
            raise RuntimeError(f"Cloudflare AI error: {data.get('errors')}")
        result = data.get("result") or {}
        b64_img = result.get("image")
        if not b64_img:
            raise RuntimeError("La respuesta JSON de Cloudflare no trajo 'result.image'")
        return base64.b64decode(b64_img)

    return raw


def armar_prompt_cloudflare(texto, dia):
    """Genera el prompt para que Cloudflare cree el flyer completo con texto incluido."""
    partes = [p.strip() for p in texto.split(" | ") if p.strip()]
    hora = partes[0] if len(partes) > 0 else ""
    competencia = partes[1] if len(partes) > 1 else ""
    local = partes[2] if len(partes) > 2 else texto
    visitante = partes[3] if len(partes) > 3 else ""
    canales = " | ".join(partes[4:]) if len(partes) > 4 else ""

    t = sin_acentos(texto)
    if "nba" in t:
        escena = "dramatic basketball arena at night, glowing court reflections, spotlights"
    elif "ufc" in t or "boxeo" in t:
        escena = "dramatic boxing and mma arena octagon at night, smoke and bright spotlights"
    else:
        escena = "dramatic football stadium at night, stadium floodlights, glowing pitch"

    vs_text = f'"{local.upper()}" VS "{visitante.upper()}"' if visitante else f'"{local.upper()}"'

    return (
        f"Professional vertical sports broadcast flyer poster. Background: {escena}, "
        "dark dramatic lighting, high contrast, vibrant gold and white accents. "
        "Include bold, clean, clearly legible centered typography with exact text: "
        f'Top header: "{dia:%d/%m} - {hora}". '
        f'Subtitle: "{competencia.upper()}". '
        f"Main title: {vs_text}. "
        f'Bottom badge: "{canales}". '
        "Modern graphic design layout, sharp focus, no watermarks, no random extra words."
    )


def elegir(chat_id, numero):
    eventos = ultimas.get(chat_id)
    if not eventos:
        telegram("sendMessage", chat_id=chat_id, text="Primero pedime la lista con /agenda o /manana.")
        return
    if not 1 <= numero <= len(eventos):
        telegram("sendMessage", chat_id=chat_id, text=f"Elegí un número del 1 al {len(eventos)}.")
        return

    linea, texto, celdas, logos, dia = eventos[numero - 1]
    telegram("sendMessage", chat_id=chat_id, text="Armando el flyer:\n" + mostrar(linea))

    # 1) Intento con Cloudflare Workers AI (flyer completo con texto)
    try:
        prompt = armar_prompt_cloudflare(texto, dia)
        img_cf = generar_imagen_cloudflare(prompt, steps=8)
        enviar_imagen(chat_id, img_cf, filename="flyer_cloudflare.png")
        return
    except Exception as error:
        print("Cloudflare AI falló, uso flyer local:", type(error).__name__, error, flush=True)

    # 2) Respaldo local con flyer.py
    try:
        png = flyer.crear(sin_acentos(texto), celdas, logos, f"{dia:%d/%m}", PAGINA)
        enviar_imagen(chat_id, png, filename="flyer.png")
    except Exception as error:
        print("Error al armar el flyer local:", type(error).__name__, error, flush=True)
        telegram("sendMessage", chat_id=chat_id, text="No pude armar el flyer. Revisá los registros de Render.")


def enviar_imagen(chat_id, img_bytes, filename="flyer.png"):
    """Se manda como documento para que Telegram no le baje la calidad."""
    corte = "----flyer" + clave()[:16]
    cuerpo = (
        f"--{corte}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
        f"--{corte}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\n"
        "Content-Type: image/png\r\n\r\n"
    ).encode() + img_bytes + f"\r\n--{corte}--\r\n".encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendDocument"
    pedido = urllib.request.Request(
        url, cuerpo, {"Content-Type": f"multipart/form-data; boundary={corte}"}
    )
    with urllib.request.urlopen(pedido, timeout=60) as r:
        r.read()


def telegram(metodo, **datos):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{metodo}"
    pedido = urllib.request.Request(
        url, json.dumps(datos).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(pedido, timeout=30) as r:
        return json.load(r)


def clave():
    return hashlib.sha256(os.environ["TELEGRAM_TOKEN"].encode()).hexdigest()


def responder(chat_id, texto):
    try:
        partes = texto.split()
        if len(partes) == 1 and re.fullmatch(r"[0-9]{1,4}", partes[0]):
            elegir(chat_id, int(partes[0]))
            return
        comando = sin_acentos(partes[0].split("@")[0]) if partes else ""
        if comando not in COMANDOS:
            telegram("sendMessage", chat_id=chat_id, text="Mandame /agenda (hoy) o /manana")
            return
        try:
            mensajes = obtener_agenda(chat_id, COMANDOS[comando])
        except Exception as error:
            print("Error al leer la pagina:", error, flush=True)
            mensajes = [f"No pude leer la página: {error}"]
        for mensaje in mensajes:
            telegram("sendMessage", chat_id=chat_id, text=mensaje)
    except Exception as error:
        print("Error al responder:", type(error).__name__, flush=True)


class Servidor(BaseHTTPRequestHandler):
    def do_GET(self):
        self._ok()

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != clave():
            self.send_response(403)
            self.end_headers()
            return
        cuerpo = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._ok()
        mensaje = json.loads(cuerpo).get("message") or {}
        if mensaje.get("text"):
            threading.Thread(
                target=responder, args=(mensaje["chat"]["id"], mensaje["text"])
            ).start()

    def _ok(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


if __name__ == "__main__":
    servidor = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Servidor)
    # Le avisa a Telegram donde mandar los mensajes (Render define RENDER_EXTERNAL_URL)
    telegram("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"], secret_token=clave())
    print("Bot funcionando (Cloudflare Workers AI + respaldo flyer.py)", flush=True)
    servidor.serve_forever()
