"""Cuentas externas: Strava (API oficial con OAuth) y Garmin Connect (vía no oficial).

- Strava: el usuario crea una «API Application» en strava.com/settings/api (Authorization Callback
  Domain: localhost), pega Client ID y Client Secret en la app y autoriza una vez. Los tokens se
  guardan en el llavero de GNOME (secret-tool); si no hay llavero, en ~/.config/rodillo (0600).
- Garmin: no hay API oficial de subida para particulares. Se usa la librería garminconnect que ya
  instala el MCP de Garmin, con su sesión guardada en ~/.garminconnect, a través de
  garmin_ayudante.py (se ejecuta con el Python que tenga esa librería).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

log = logging.getLogger("cuentas")
DIR = os.path.dirname(os.path.abspath(__file__))
AGENTE = "Rodillo/1.0"


# ======================================================================================
class Llavero:
    """Secretos en el llavero de GNOME (secret-tool) o, si no se puede, en un fichero 0600."""

    def __init__(self, fichero: str | None = None, usar_secret_tool: bool = True):
        self.fichero = fichero or os.path.expanduser("~/.config/rodillo/secretos.json")
        self.st = shutil.which("secret-tool") if usar_secret_tool else None

    def _attrs(self, clave: str) -> list[str]:
        return ["app", "rodillo", "clave", clave]

    def leer(self, clave: str) -> dict | None:
        if self.st:
            try:
                r = subprocess.run([self.st, "lookup", *self._attrs(clave)], capture_output=True,
                                   text=True, timeout=10)
                if r.returncode == 0 and r.stdout.strip():
                    return json.loads(r.stdout)
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        return self._fichero().get(clave)

    def guardar(self, clave: str, datos: dict):
        texto = json.dumps(datos)
        if self.st:
            try:
                r = subprocess.run([self.st, "store", f"--label=Rodillo: {clave}", *self._attrs(clave)],
                                   input=texto, capture_output=True, text=True, timeout=10)
                if r.returncode == 0:
                    return
                log.warning("secret-tool no ha podido guardar (%s); uso fichero", r.stderr.strip())
            except (OSError, subprocess.SubprocessError) as e:
                log.warning("secret-tool falla (%s); uso fichero", e)
        todo = self._fichero()
        todo[clave] = datos
        os.makedirs(os.path.dirname(self.fichero), mode=0o700, exist_ok=True)
        fd = os.open(self.fichero, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(todo, f)

    def borrar(self, clave: str):
        if self.st:
            try:
                subprocess.run([self.st, "clear", *self._attrs(clave)], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        todo = self._fichero()
        if todo.pop(clave, None) is not None:
            fd = os.open(self.fichero, os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(todo, f)

    def _fichero(self) -> dict:
        try:
            with open(self.fichero, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}


def http(metodo: str, url: str, datos: bytes | None = None, cabeceras: dict | None = None,
         espera: float = 30) -> tuple[int, object]:
    cab = {"User-Agent": AGENTE, **(cabeceras or {})}
    req = urllib.request.Request(url, data=datos, method=metodo, headers=cab)
    try:
        with urllib.request.urlopen(req, timeout=espera, encoding="utf-8") as r:
            codigo, cuerpo = r.status, r.read()
    except urllib.error.HTTPError as e:
        codigo, cuerpo = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return 0, f"sin conexión: {e}"
    try:
        return codigo, json.loads(cuerpo)
    except ValueError:
        return codigo, cuerpo.decode("utf-8", "replace")[:500]


def multipart(campos: dict, nombre_fichero: str, datos: bytes) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    partes = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
              for k, v in campos.items()]
    partes.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{nombre_fichero}"\r\n'
                  f'Content-Type: application/octet-stream\r\n\r\n'.encode() + datos + b"\r\n")
    partes.append(f"--{b}--\r\n".encode())
    return b"".join(partes), f"multipart/form-data; boundary={b}"


# ======================================================================================
class Strava:
    AUTORIZAR = "https://www.strava.com/oauth/authorize"
    TOKEN = "https://www.strava.com/oauth/token"
    REVOCAR = "https://www.strava.com/oauth/deauthorize"
    API = "https://www.strava.com/api/v3"

    def __init__(self, llavero: Llavero, http_fn=http, dormir=time.sleep):
        self.llavero = llavero
        self.http = http_fn
        self.dormir = dormir
        self._estado_oauth: str | None = None
        self._lock = threading.Lock()

    def _datos(self) -> dict:
        return self.llavero.leer("strava") or {}

    def estado(self) -> dict:
        d = self._datos()
        return {"configurado": bool(d.get("client_id") and d.get("client_secret")),
                "conectado": bool(d.get("refresh_token")), "atleta": d.get("atleta")}

    def configurar(self, client_id: str, client_secret: str):
        client_id, client_secret = str(client_id).strip(), str(client_secret).strip()
        if not client_id.isdigit() or len(client_secret) < 20:
            raise ValueError("El Client ID es un número y el Client Secret una cadena larga: revísalos.")
        d = self._datos()
        if d.get("client_id") != client_id or d.get("client_secret") != client_secret:
            d = {}   # otras credenciales: los tokens anteriores ya no valen
        d.update(client_id=client_id, client_secret=client_secret)
        self.llavero.guardar("strava", d)

    def url_autorizar(self, redirect_uri: str) -> str:
        d = self._datos()
        if not d.get("client_id"):
            raise ValueError("Falta configurar Strava (Client ID y Client Secret).")
        self._estado_oauth = secrets.token_urlsafe(16)
        q = {"client_id": d["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
             "approval_prompt": "auto", "scope": "activity:write", "state": self._estado_oauth}
        return self.AUTORIZAR + "?" + urllib.parse.urlencode(q)

    def canjear(self, code: str, estado: str | None, scope: str | None) -> dict:
        if not self._estado_oauth or estado != self._estado_oauth:
            raise ValueError("La respuesta de Strava no corresponde a esta sesión: vuelve a pulsar «Conectar».")
        self._estado_oauth = None
        if scope is not None and "activity:write" not in scope:
            raise ValueError("Hay que dejar marcado el permiso de subir actividades.")
        d = self._datos()
        codigo, r = self.http("POST", self.TOKEN, urllib.parse.urlencode({
            "client_id": d.get("client_id"), "client_secret": d.get("client_secret"),
            "code": code, "grant_type": "authorization_code"}).encode(),
            {"Content-Type": "application/x-www-form-urlencoded"})
        if codigo != 200 or not isinstance(r, dict) or "refresh_token" not in r:
            raise ValueError(f"Strava no ha aceptado la autorización ({codigo}): {self._msg(r)}")
        a = r.get("athlete") or {}
        d.update(access_token=r["access_token"], refresh_token=r["refresh_token"],
                 expires_at=r.get("expires_at", 0),
                 atleta=" ".join(x for x in (a.get("firstname"), a.get("lastname")) if x) or str(a.get("id", "")))
        self.llavero.guardar("strava", d)
        return self.estado()

    def _token(self) -> str:
        with self._lock:
            d = self._datos()
            if not d.get("refresh_token"):
                raise ValueError("Strava no está conectado.")
            if d.get("access_token") and d.get("expires_at", 0) - 120 > time.time():
                return d["access_token"]
            codigo, r = self.http("POST", self.TOKEN, urllib.parse.urlencode({
                "client_id": d["client_id"], "client_secret": d["client_secret"],
                "grant_type": "refresh_token", "refresh_token": d["refresh_token"]}).encode(),
                {"Content-Type": "application/x-www-form-urlencoded"})
            if codigo != 200 or not isinstance(r, dict) or "access_token" not in r:
                raise ValueError(f"No se pudo renovar el acceso a Strava ({codigo}): {self._msg(r)}. "
                                 "Vuelve a conectar.")
            d.update(access_token=r["access_token"], refresh_token=r.get("refresh_token", d["refresh_token"]),
                     expires_at=r.get("expires_at", 0))
            self.llavero.guardar("strava", d)
            return d["access_token"]

    def subir(self, ruta: str, nombre: str, descripcion: str = "") -> dict:
        try:
            token = self._token()
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        with open(ruta, "rb") as f:
            cuerpo, tipo = multipart({"data_type": "fit", "name": nombre, "description": descripcion,
                                      "trainer": "1", "external_id": os.path.basename(ruta)},
                                     os.path.basename(ruta), f.read())
        codigo, r = self.http("POST", self.API + "/uploads", cuerpo,
                              {"Authorization": f"Bearer {token}", "Content-Type": tipo}, espera=60)
        if codigo not in (200, 201) or not isinstance(r, dict) or "id" not in r:
            return {"ok": False, "error": f"Strava rechaza la subida ({codigo}): {self._msg(r)}"}
        for _ in range(30):   # Strava procesa el fichero en segundo plano
            if r.get("error"):
                return self._error_subida(r["error"])
            if r.get("activity_id"):
                return {"ok": True, "id": r["activity_id"],
                        "url": f"https://www.strava.com/activities/{r['activity_id']}"}
            self.dormir(2)
            codigo, r = self.http("GET", f"{self.API}/uploads/{r['id']}", None,
                                  {"Authorization": f"Bearer {token}"})
            if codigo != 200 or not isinstance(r, dict):
                return {"ok": False, "error": f"Error consultando la subida ({codigo}): {self._msg(r)}"}
        return {"ok": True, "id": None, "url": None, "aviso": "Strava sigue procesándola; mírala en un rato"}

    @staticmethod
    def _error_subida(err: str) -> dict:
        if "duplicate of" in err:
            act = err.rsplit("activity", 1)[-1].strip(" .")
            url = f"https://www.strava.com/activities/{act}" if act.isdigit() else None
            return {"ok": True, "duplicada": True, "url": url, "aviso": "Ya estaba en Strava"}
        return {"ok": False, "error": err}

    def desconectar(self):
        d = self._datos()
        if d.get("access_token"):
            self.http("POST", self.REVOCAR, urllib.parse.urlencode({"access_token": d["access_token"]}).encode(),
                      {"Content-Type": "application/x-www-form-urlencoded"})
        for k in ("access_token", "refresh_token", "expires_at", "atleta"):
            d.pop(k, None)
        self.llavero.guardar("strava", d)

    @staticmethod
    def _msg(r) -> str:
        if isinstance(r, dict):
            return r.get("message") or json.dumps(r.get("errors") or r, ensure_ascii=False)[:200]
        return str(r)[:200]


# ======================================================================================
EMPAQUETADO = bool(getattr(sys, "frozen", False))   # ejecutable de PyInstaller: lleva garminconnect dentro


def buscar_python_garmin(preferido: str | None = None) -> str | None:
    """Python que tenga la librería garminconnect (Python 3.12+).

    Empaquetado: el propio ejecutable (orden interna «garmin-ayudante»). Desde el código: el Python indicado
    en config.json, el que ejecuta Rodillo si la tiene, o el del MCP de Garmin instalado por uv (Linux/Mac/Windows).
    """
    if EMPAQUETADO:
        return sys.executable
    if preferido and os.path.exists(preferido):
        return preferido
    try:
        import importlib.util
        if importlib.util.find_spec("garminconnect"):
            return sys.executable
    except (ImportError, ValueError):
        pass
    patrones = [  # (fichero de la librería, carpeta y nombre del python respecto a la raíz del entorno)
        ("~/.cache/uv/archive-v0/*/lib/python3*/site-packages/garminconnect/__init__.py", ("bin", "python")),
        (os.path.join(os.environ.get("LOCALAPPDATA", "~/AppData/Local"),
                      "uv/cache/archive-v0/*/Lib/site-packages/garminconnect/__init__.py"), ("Scripts", "python.exe")),
    ]
    candidatos = []
    for patron, salto in patrones:
        for c in glob.glob(os.path.expanduser(patron)):
            sp = os.path.dirname(os.path.dirname(os.path.abspath(c)))      # .../site-packages
            lib = os.path.dirname(sp)                                      # .../lib/python3.x  o  .../Lib
            if os.path.basename(lib).lower().startswith("python"):
                lib = os.path.dirname(lib)                                 # .../lib
            candidatos.append((os.path.getmtime(c), os.path.join(os.path.dirname(lib), *salto)))
    for _, py in sorted(candidatos, reverse=True):
        if os.path.exists(py):
            return py
    return None


def orden_ayudante(py: str) -> list[str]:
    """Cómo lanzar el ayudante de Garmin: el ejecutable empaquetado lo lleva dentro; si no, garmin_ayudante.py."""
    if EMPAQUETADO and py == sys.executable:
        return [py, "garmin-ayudante"]
    return [py, "-I", Garmin.AYUDANTE]


class Garmin:
    AYUDANTE = os.path.join(DIR, "garmin_ayudante.py")

    def __init__(self, cfg: dict, ejecutar=subprocess.run):
        self.cfg = cfg
        self.ejecutar = ejecutar
        self._cache: tuple[float, dict] | None = None

    def python(self) -> str | None:
        return buscar_python_garmin(self.cfg.get("garmin_python"))

    def _llamar(self, *args: str, espera: float = 120) -> dict:
        py = self.python()
        if not py:
            return {"ok": False, "sin_libreria": True,
                    "error": "No encuentro la librería garminconnect: pip install garminconnect (Python 3.12+), "
                             "o usa el ejecutable de Releases, que ya la lleva."}
        try:
            r = self.ejecutar([*orden_ayudante(py), *args], capture_output=True, text=True, timeout=espera)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Garmin no responde (tiempo agotado)."}
        lineas = [x for x in (r.stdout or "").strip().splitlines() if x.startswith("{")]
        if not lineas:
            return {"ok": False, "error": (r.stderr or "sin respuesta del ayudante").strip()[-300:]}
        try:
            return json.loads(lineas[-1])
        except ValueError:
            return {"ok": False, "error": lineas[-1][:300]}

    def estado(self, refrescar: bool = False) -> dict:
        if self._cache and not refrescar and time.time() - self._cache[0] < 600:
            return self._cache[1]
        r = self._llamar("estado", espera=60)
        e = {"disponible": not r.get("sin_libreria"), "conectado": bool(r.get("ok")),
             "nombre": r.get("nombre"), "error": None if r.get("ok") else r.get("error")}
        self._cache = (time.time(), e)
        return e

    def perfil(self) -> dict:
        return self._llamar("perfil", espera=90)

    def subir(self, ruta: str) -> dict:
        return self._llamar("subir", ruta, espera=180)

    def entrenos(self) -> dict:
        return self._llamar("entrenos", espera=90)

    def entreno(self, id_: str) -> dict:
        return self._llamar("entreno", str(int(id_)), espera=90)


# ======================================================================================
class Subidor:
    """Lanza subidas en segundo plano y recuerda su resultado en salidas/subidas.json."""

    def __init__(self, dir_salidas: str, servicios: dict):
        self.dir = dir_salidas
        self.servicios = servicios          # {"garmin": fn(ruta, nombre, desc), "strava": ...}
        self.fichero = os.path.join(dir_salidas, "subidas.json")
        self._lock = threading.Lock()
        self._hilos: list[threading.Thread] = []
        try:
            with open(self.fichero, encoding="utf-8") as f:
                self.registro: dict = json.load(f)
        except (OSError, ValueError):
            self.registro = {}
        for est in self.registro.values():          # lo que quedó a medias al cerrar
            for s, v in est.items():
                if v.get("estado") == "subiendo":
                    est[s] = {"estado": "error", "error": "interrumpida al cerrar el programa"}

    def _guardar(self):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.fichero + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.registro, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.fichero)

    def estado(self, archivo: str, servicio: str) -> dict:
        with self._lock:
            return dict(self.registro.get(archivo, {}).get(servicio, {}))

    def lanzar(self, servicio: str, ruta: str, nombre: str, descripcion: str = "",
               forzar: bool = False) -> bool:
        archivo = os.path.basename(ruta)
        with self._lock:
            previo = self.registro.get(archivo, {}).get(servicio, {})
            if previo.get("estado") == "subiendo" or (previo.get("estado") == "ok" and not forzar):
                return False
            self.registro.setdefault(archivo, {})[servicio] = {"estado": "subiendo", "t": time.time()}
            self._guardar()
        h = threading.Thread(target=self._subir, args=(servicio, ruta, nombre, descripcion),
                             daemon=True, name=f"subir-{servicio}")
        self._hilos.append(h)
        h.start()
        return True

    def _subir(self, servicio, ruta, nombre, descripcion):
        try:
            r = self.servicios[servicio](ruta, nombre, descripcion)
        except Exception as e:   # que un fallo no deje la subida «subiendo» para siempre
            log.exception("subida a %s", servicio)
            r = {"ok": False, "error": str(e)}
        res = {"estado": "ok" if r.get("ok") else "error", "t": time.time()}
        for k in ("url", "id", "error", "aviso", "duplicada"):
            if r.get(k) is not None:
                res[k] = r[k]
        log.info("subida a %s de %s: %s", servicio, os.path.basename(ruta), res)
        with self._lock:
            self.registro.setdefault(os.path.basename(ruta), {})[servicio] = res
            self._guardar()

    def sesiones(self, n: int = 15) -> list[dict]:
        fits = sorted(glob.glob(os.path.join(self.dir, "*.fit")), reverse=True)[:n]
        salida = []
        with self._lock:
            for ruta in fits:
                archivo = os.path.basename(ruta)
                base = archivo[:-4]
                fecha, _, resto = base.partition("_")
                hora, _, nombre = resto.partition("_")
                salida.append({"archivo": archivo, "fecha": fecha, "hora": hora[:2] + ":" + hora[2:],
                               "nombre": nombre.replace("_", " ") or "Sesión",
                               "subidas": self.registro.get(archivo, {})})
        return salida

    def esperar(self, segundos: float):
        fin = time.monotonic() + segundos
        for h in list(self._hilos):
            h.join(max(0.0, fin - time.monotonic()))
