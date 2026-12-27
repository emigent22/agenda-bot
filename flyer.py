"""Arma el flyer: fondo del torneo + escudos + canales."""
import io
import os
import re
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont, ImageOps

from canales import archivo_propio, separar, url_wikipedia

CARPETA = os.path.dirname(os.path.abspath(__file__))
FONDOS = [  # (palabra que identifica al torneo, archivo). El orden importa.
    ("primera nacional", "primera_nacional"), ("primera b", "primera_b"),
    ("libertadores", "libertadores"), ("sudamericana", "sudamericana"),
    ("copa argentina", "copa_argentina"), ("la liga ea", "laliga"),
    ("premier league", "premier"), ("ligue 1", "ligue1"),
    ("champions league", "champions"), ("mundial de clubes", "mundial_clubes"),
    ("nba", "nba"), ("ufc", "ufc"), ("mls", "mls"), ("boxeo", "boxeo"),
]


def fuente(tam):
    return ImageFont.truetype(os.path.join(CARPETA, "fuente.ttf"), tam)


def escribir(d, x, y, texto, tam, ancho):
    while tam > 22 and fuente(tam).getlength(texto) > ancho:
        tam -= 2
    d.text((x, y), texto, font=fuente(tam), fill="white", anchor="mm")


def bajar(url, base):
    try:
        url = urllib.parse.urljoin(base, url)
        if not url.startswith("https://"):
            return None
        pedido = urllib.request.Request(url, headers={"User-Agent": "agenda-bot/1.0 (bot personal de Telegram)"})
        with urllib.request.urlopen(pedido, timeout=15) as r:
            return Image.open(io.BytesIO(r.read())).convert("RGBA")
    except Exception as error:
        print("No pude bajar una imagen:", url, type(error).__name__, flush=True)
        return None


def pegar(flyer, imagen, x, y, ancho, alto):
    escala = min(ancho / imagen.width, alto / imagen.height)
    imagen = imagen.resize((max(1, round(imagen.width * escala)), max(1, round(imagen.height * escala))))
    flyer.alpha_composite(imagen, (x - imagen.width // 2, y - imagen.height // 2))


def buscar_logo(nombre, logos, base):
    propio = archivo_propio(nombre)
    if propio:
        return Image.open(propio).convert("RGBA")
    for url in (url_wikipedia(nombre), logos.get(nombre.lower())):
        imagen = bajar(url, base) if url else None
        if imagen:
            return imagen
    return None


def crear(fila_normalizada, celdas, logos, fecha, base):
    """celdas: lista de (texto, [imagenes]) en orden: hora, torneo, local, visitante, canales."""
    archivo = next(
        (a for palabra, a in FONDOS if re.search(rf"\b{palabra}\b", fila_normalizada)),
        "primera_nacional",
    )
    flyer = Image.open(os.path.join(CARPETA, "fondos", archivo + ".png")).convert("RGBA")
    flyer = ImageOps.fit(flyer, (1080, 1920))
    d = ImageDraw.Draw(flyer)
    escribir(d, 540, 470, f"{fecha}  -  {celdas[0][0]} hs", 56, 960)

    if len(celdas) >= 5:
        for (nombre, imagenes), x in ((celdas[2], 270), (celdas[3], 810)):
            escudo = bajar(imagenes[-1], base) if imagenes else None
            if escudo:
                pegar(flyer, escudo, x, 850, 340, 340)
            escribir(d, x, 1100, nombre, 46, 440)
        escribir(d, 540, 850, "VS", 80, 160)
        canales = celdas[4:]
    else:
        for i, (texto, _) in enumerate(celdas[2:]):
            escribir(d, 540, 850 + i * 90, texto, 60, 960)
        canales = []

    if canales:
        nombres = separar(" ".join(t for t, _ in canales))[:8]
        escribir(d, 540, 1360, "DÓNDE VERLO", 40, 960)
        filas = [nombres[i:i + 3] for i in range(0, len(nombres), 3)]
        for f, grupo in enumerate(filas):
            y = 1470 + f * 140
            for i, nombre in enumerate(grupo):
                x = 540 + round((i - (len(grupo) - 1) / 2) * 330)
                if i:
                    d.text((x - 165, y), "|", font=fuente(70), fill="white", anchor="mm")
                logo = buscar_logo(nombre, logos, base)
                if logo:
                    d.rounded_rectangle((x - 135, y - 60, x + 135, y + 60), 20, fill="white")
                    pegar(flyer, logo, x, y, 240, 90)
                else:
                    escribir(d, x, y, nombre, 40, 270)

    salida = io.BytesIO()
    flyer.convert("RGB").save(salida, "PNG")
    return salida.getvalue()
```[cite: 2]

### 5. `bot.py`
```python
"""Bot de Telegram: responde /agenda (hoy) y /manana con la agenda deportiva."""
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import flyer
from canales import separar
from chatgpt_login_playwright import generar_imagen_chatgpt

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDOS = {"/agenda": 0, "/manana": 1}
ARGENTINA = timezone(timedelta(hours=-3))

COMPETENCIAS = [
    "primera nacional", "primera b", "copa libertadores", "copa sudamericana",
    "copa argentina", "la liga ea sports", "premier league", "ligue 1",
    "champions league", "mundial de clubes", "nba", "ufc", "mls", "boxeo",
]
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


ultimas = {}


class LectorTablas(HTMLParser):
    """Convierte cada fila de las tablas de la pagina en una linea de texto."""

    def __init__(self):
        super().__init__()
        self.filas, self.celdas, self.texto = [], [], []
        self.en_fila = False
        self.ignorar = 0
        self.fecha = None
        self.imagenes = []
        self.detalle = {}
        self.actual = []
        self.logos = {}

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
            if not partes or partes[-1] != palabra:
                partes.append(palabra)
        mitad = len(partes) // 2
        if mitad and partes[:mitad] == partes[mitad:]:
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
    for intento in range(1, 4):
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
    for linea in lineas[1:-1]:
        texto = linea.split(". ", 1)[1]
        detalle = lector.detalle.get((dia, texto), [])
        eventos.append((linea, texto, detalle, lector.logos, dia))
    ultimas[chat_id] = eventos
    return armar_mensajes([mostrar(l) for l in lineas])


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
    try:
        prompt = (
            f"Crea un flyer deportivo vertical 1080x1920 para {sin_acentos(texto)} "
            f"el {dia:%d/%m} con fondo oscuro y texto limpio."
        )
        try:
            png = generar_imagen_chatgpt(prompt, headless=True)
        except Exception as err_cgpt:
            print("ChatGPT web falló, uso flyer local:", type(err_cgpt).__name__, err_cgpt, flush=True)
            png = flyer.crear(sin_acentos(texto), celdas, logos, f"{dia:%d/%m}", PAGINA)
        enviar_imagen(chat_id, png)
    except Exception as error:
        print("Error al armar el flyer:", type(error).__name__, error, flush=True)
        telegram("sendMessage", chat_id=chat_id, text="No pude armar el flyer. Revisá los registros de Render.")


def enviar_imagen(chat_id, png):
    corte = "----flyer" + clave()[:16]
    cuerpo = (
        f'--{corte}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
        f'--{corte}\r\nContent-Disposition: form-data; name="document"; filename="flyer.png"\r\n'
        'Content-Type: image/png\r\n\r\n'
    ).encode() + png + f"\r\n--{corte}--\r\n".encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendDocument"
    pedido = urllib.request.Request(
        url, cuerpo, {"Content-Type": f"multipart/form-data; boundary={corte}"})
    urllib.request.urlopen(pedido, timeout=60).close()


def telegram(metodo, **datos):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{metodo}"
    pedido = urllib.request.Request(
        url, json.dumps(datos).encode(), {"Content-Type": "application/json"})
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
            threading.Thread(target=responder,
                             args=(mensaje["chat"]["id"], mensaje["text"])).start()

    def _ok(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


if __name__ == "__main__":
    servidor = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Servidor)
    telegram("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"], secret_token=clave())
    print("Bot funcionando", flush=True)
    servidor.serve_forever()
