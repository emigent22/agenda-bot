"""Automatización experimental con Playwright para entrar a ChatGPT y pedir una imagen."""
import base64
import json
import os
import re
import time
from pathlib import Path
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

CHATGPT_URL = os.environ.get("CHATGPT_URL", "https://chatgpt.com/")
EMAIL = os.environ.get("CHATGPT_EMAIL", "").strip()
PASSWORD = os.environ.get("CHATGPT_PASSWORD", "").strip()
STATE_JSON = os.environ.get("CHATGPT_STATE_JSON", "").strip()
STATE_PATH = Path(os.environ.get("CHATGPT_STATE_PATH", "/tmp/chatgpt_state.json"))
OUT_PATH = Path(os.environ.get("CHATGPT_OUT_PATH", "/tmp/flyer_chatgpt.png"))
DEBUG_DIR = Path(os.environ.get("CHATGPT_DEBUG_DIR", "/tmp/chatgpt_debug"))
DEBUG_SHOTS = os.environ.get("CHATGPT_DEBUG_SHOTS", "1") != "0"
IMAGE_TIMEOUT_MS = int(os.environ.get("CHATGPT_IMAGE_TIMEOUT_MS", "240000"))


def _sacar_captura(page, etiqueta: str) -> None:
    if not DEBUG_SHOTS or page is None:
        return
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        limpio = re.sub(r"[^a-zA-Z0-9_-]+", "_", etiqueta)
        ruta = DEBUG_DIR / f"{ts}_{limpio}.png"
        page.screenshot(path=str(ruta), full_page=True)
        print(f"[debug] captura guardada: {ruta} | url={page.url}", flush=True)
    except Exception as exc:
        print(f"[debug] no pude guardar captura ({etiqueta}): {exc}", flush=True)


def _cargar_estado_si_existe(context_kwargs: dict) -> None:
    if STATE_JSON:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(STATE_JSON, encoding="utf-8")
    if STATE_PATH.exists():
        context_kwargs["storage_state"] = str(STATE_PATH)


def _hacer_login(page) -> None:
    """Intenta iniciar sesión con usuario y contraseña si la web lo pide."""
    if not EMAIL or not PASSWORD:
        print("[debug] sin CHATGPT_EMAIL o CHATGPT_PASSWORD para login", flush=True)
        return

    _sacar_captura(page, "antes_login")

    for patron in (
        r"log in|iniciar sesion|iniciar sesión",
        r"sign in|entrar",
    ):
        btn = page.get_by_role("button", name=re.compile(patron, re.I))
        if btn.count() > 0:
            try:
                btn.first.click(timeout=5000)
                break
            except PlaywrightTimeoutError:
                pass

    email_input = page.locator(
        'input[type="email"], input[name="username"], input[name="email"], input[autocomplete="username"]'
    ).first
    try:
        email_input.wait_for(state="visible", timeout=15000)
        email_input.fill(EMAIL)
        continuar = page.locator(
            'button[type="submit"], button:has-text("Continue"), button:has-text("Continuar")'
        ).first
        if continuar.count() > 0:
            continuar.click(timeout=5000)
        else:
            page.keyboard.press("Enter")
    except PlaywrightTimeoutError:
        _sacar_captura(page, "sin_campo_email")
        return

    pass_input = page.locator(
        'input[type="password"], input[name="password"], input[autocomplete="current-password"]'
    ).first
    try:
        pass_input.wait_for(state="visible", timeout=15000)
        pass_input.fill(PASSWORD)
        entrar = page.locator(
            'button[type="submit"], button:has-text("Continue"), button:has-text("Continuar"), button:has-text("Log in")'
        ).first
        if entrar.count() > 0:
            entrar.click(timeout=5000)
        else:
            page.keyboard.press("Enter")
    except PlaywrightTimeoutError:
        _sacar_captura(page, "sin_campo_password")
        return

    page.wait_for_timeout(5000)
    _sacar_captura(page, "despues_login")


def _contar_imagenes_validas(page) -> int:
    return page.evaluate(
        """() => {
            const imgs = Array.from(document.querySelectorAll('main img, [role="main"] img'));
            return imgs.filter((img) => {
                const src = img.getAttribute('src') || '';
                const w = img.naturalWidth || img.width || 0;
                return img.complete && w >= 256 && !src.startsWith('data:image/svg');
            }).length;
        }"""
    )


def _esperar_nueva_imagen(page, imgs_antes: int, timeout_ms: int) -> None:
    """Espera a que aparezca una imagen nueva en el hilo, con reintentos suaves."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    ultimo_log = 0.0
    while time.monotonic() < deadline:
        try:
            actual = _contar_imagenes_validas(page)
            if actual > imgs_antes:
                # Pequeña pausa para que termine el render/decodificado
                page.wait_for_timeout(2500)
                if _contar_imagenes_validas(page) > imgs_antes:
                    return
        except Exception:
            pass

        ahora = time.monotonic()
        if ahora - ultimo_log >= 20:
            ultimo_log = ahora
            print(f"[debug] esperando imagen en ChatGPT... url={page.url}", flush=True)
            _sacar_captura(page, "esperando_imagen")

        page.wait_for_timeout(2000)

    _sacar_captura(page, "timeout_imagen")
    raise PlaywrightTimeoutError(f"No apareció una imagen nueva en {timeout_ms} ms")


def generar_imagen_chatgpt(prompt: str, headless: bool = True) -> bytes:
    """Abre ChatGPT, intenta login con credenciales, envía el prompt y devuelve PNG."""
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context_kwargs = {
            "viewport": {"width": 1366, "height": 900},
            "user_agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        _cargar_estado_si_existe(context_kwargs)

        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.set_default_timeout(60000)

        try:
            page.goto(CHATGPT_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            _sacar_captura(page, "inicio")

            caja = page.locator(
                '#prompt-textarea, div[contenteditable="true"][data-id], textarea[data-id="root"], textarea'
            ).first

            try:
                caja.wait_for(state="visible", timeout=12000)
            except PlaywrightTimeoutError:
                _hacer_login(page)
                try:
                    caja.wait_for(state="visible", timeout=45000)
                except PlaywrightTimeoutError:
                    _sacar_captura(page, "sin_caja_prompt")
                    raise

            imgs_antes = _contar_imagenes_validas(page)

            caja.click()
            caja.fill(prompt)
            _sacar_captura(page, "prompt_enviado_antes")
            page.keyboard.press("Enter")

            _esperar_nueva_imagen(page, imgs_antes, IMAGE_TIMEOUT_MS)

            candidatas = page.locator('main img, [role="main"] img')
            total = candidatas.count()
            ultima = candidatas.nth(total - 1) if total > 0 else page.locator("img").last
            src = ultima.get_attribute("src") or ""

            try:
                STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
                context.storage_state(path=str(STATE_PATH))
            except Exception:
                pass

            if src.startswith("data:image/"):
                _, b64 = src.split(",", 1)
                data = base64.b64decode(b64)
            elif src.startswith("http"):
                resp = context.request.get(src)
                data = resp.body() if resp.ok else ultima.screenshot(type="png")
            else:
                data = ultima.screenshot(type="png")

            OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
            OUT_PATH.write_bytes(data)
            _sacar_captura(page, "imagen_lista")
            return data
        except Exception as exc:
            _sacar_captura(page, f"error_{type(exc).__name__}")
            raise
        finally:
            context.close()
            browser.close()


def main() -> None:
    prompt = os.environ.get(
        "CHATGPT_PROMPT",
        "Genera un flyer deportivo vertical 1080x1920 con fondo oscuro y texto limpio.",
    )
    headless = os.environ.get("HEADLESS", "1") != "0"
    data = generar_imagen_chatgpt(prompt, headless=headless)
    print(json.dumps({"ok": True, "bytes": len(data), "out": str(OUT_PATH)}), flush=True)


if __name__ == "__main__":
    main()
