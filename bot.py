"""Bot de Telegram: responde /agenda (hoy) y /manana con la agenda deportiva. Solo usa Python estandar."""
import hashlib
import json
import os
import re
import threading
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDOS = {"/agenda": 0, "/manana": 1}  # dias a partir de hoy
ARGENTINA = timezone(timedelta(hours=-3))

# Competencias que se muestran (en minusculas y sin acentos)
COMPETENCIAS = [
    "primera nacional", "primera b", "copa libertadores", "copa sudamericana",
    "copa argentina", "la liga ea sports", "premier league", "ligue 1",
    "champions league", "mundial de clubes", "nba", "ufc", "mls", "boxeo",
]
# Torneos con nombre parecido que no se quieren
EXCLUIR = (r"\b(afc|caf|concacaf|ofc) champions|champions league (femenina|elite|asia)|"
           r"premier league (rusa|de |ucrania|escocia|egipto)|ligue 1 (de |argel|tunez)|nba g league")


def sin_acentos(texto):
    texto = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


def interesa(fila):
    fila = sin_acentos(fila)
    if re.search(EXCLUIR, fila):
        return False
    return any(re.search(rf"\b{re.escape(c)}\b", fila) for c in COMPETENCIAS)


class LectorTablas(HTMLParser):
    """Convierte cada fila de las tablas de la pagina en una linea de texto."""

    def __init__(self):
        super().__init__()
        self.filas, self.celdas, self.texto = [], [], []
        self.en_fila = False
        self.ignorar = 0
        self.fecha = None  # ultima fecha vista en la pagina

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.ignorar += 1
        elif tag == "tr":
            self._cerrar_fila()
            self.en_fila = True
        elif tag in ("td", "th"):
            self._cerrar_celda()
        elif tag == "img" and self.en_fila:
            nombre = (a.get("alt") or a.get("title") or "").strip()
            if nombre:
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
        if partes:
            self.celdas.append(" ".join(partes))
        self.texto = []

    def _cerrar_fila(self):
        self._cerrar_celda()
        if self.celdas:
            self.filas.append((self.fecha, " | ".join(self.celdas)))
        self.celdas, self.en_fila = [], False


def leer_filas(html):
    lector = LectorTablas()
    lector.feed(html)
    lector.close()
    lector._cerrar_fila()
    return lector.filas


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


def filtrar(filas, dia):
    del_dia = [texto for fecha, texto in filas if fecha == dia]
    if not del_dia:
        return [f"No encontré la agenda del {dia:%d/%m} en la página."]
    elegidas = [texto for texto in del_dia if interesa(texto)]
    if not elegidas:
        return [f"El {dia:%d/%m} no hay eventos de tus competencias."]
    return [f"AGENDA DEL {dia:%d/%m}"] + elegidas


def obtener_agenda(dias):
    pedido = urllib.request.Request(PAGINA, headers={"User-Agent": "agenda-bot/1.0"})
    with urllib.request.urlopen(pedido, timeout=30) as r:
        html = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
    dia = datetime.now(ARGENTINA).date() + timedelta(days=dias)
    return armar_mensajes(filtrar(leer_filas(html), dia))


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
        comando = sin_acentos(partes[0].split("@")[0]) if partes else ""
        if comando not in COMANDOS:
            telegram("sendMessage", chat_id=chat_id, text="Mandame /agenda (hoy) o /manana")
            return
        try:
            mensajes = obtener_agenda(COMANDOS[comando])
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
    # Le avisa a Telegram donde mandar los mensajes (Render define RENDER_EXTERNAL_URL)
    telegram("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"], secret_token=clave())
    print("Bot funcionando", flush=True)
    servidor.serve_forever()
