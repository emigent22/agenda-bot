"""Bot de Telegram: responde /agenda con la agenda deportiva. Solo usa Python estandar."""
import hashlib
import json
import os
import threading
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDO = "/agenda"


class LectorTablas(HTMLParser):
    """Convierte cada fila de las tablas de la pagina en una linea de texto."""

    def __init__(self):
        super().__init__()
        self.filas, self.celdas, self.texto = [], [], []
        self.en_fila = False
        self.ignorar = 0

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
        if self.en_fila and not self.ignorar:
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
            self.filas.append(" | ".join(self.celdas))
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


def obtener_agenda():
    pedido = urllib.request.Request(PAGINA, headers={"User-Agent": "agenda-bot/1.0"})
    with urllib.request.urlopen(pedido, timeout=30) as r:
        html = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
    return armar_mensajes(leer_filas(html))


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
        if not partes or partes[0].split("@")[0].lower() != COMANDO:
            telegram("sendMessage", chat_id=chat_id, text=f"Mandame {COMANDO}")
            return
        try:
            mensajes = obtener_agenda() or ["No encontré eventos en la página."]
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
