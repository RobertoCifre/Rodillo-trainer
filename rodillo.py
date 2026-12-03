#!/usr/bin/env python3
"""Rodillo: potencia, FC y entrenos por intervalos con control ERG (ANT+ FE-C).

Uso:
  python3 rodillo.py scan              ¿qué emite el rodillo y la banda? (hazlo primero)
  python3 rodillo.py                   arranca la app y abre el navegador
  python3 rodillo.py --demo            igual, con rodillo y banda simulados
  python3 rodillo.py --ftp 230 --peso 72 --puerto /dev/ttyUSB0 --host 0.0.0.0

Solo usa la biblioteca estándar de Python.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import ant
import control
import cuentas
import entrenos
import fit
import resumen as resumen_mod
import rutas
import zonas

DIR = os.path.dirname(os.path.abspath(__file__))
# Empaquetado con PyInstaller (Windows .exe, macOS, Linux): la web y los ejemplos van dentro del ejecutable
# (sys._MEIPASS, carpeta temporal que se borra al salir) y tus datos en ~/Rodillo para que no se pierdan.
EMPAQUETADO = bool(getattr(sys, "frozen", False))
DIR_RECURSOS = getattr(sys, "_MEIPASS", DIR)
DIR_DATOS = os.path.join(os.path.expanduser("~"), "Rodillo") if EMPAQUETADO else DIR
DIR_ENTRENOS = os.path.join(DIR_DATOS, "entrenos")
DIR_RUTAS = os.path.join(DIR_DATOS, "rutas")
DIR_SALIDAS = os.path.join(DIR_DATOS, "salidas")
DIR_WEB = os.path.join(DIR_RECURSOS, "web")
FICHERO_CONFIG = os.path.join(DIR_DATOS, "config.json")
ORDEN_DEMO = (os.path.basename(sys.executable) if EMPAQUETADO else "python3 rodillo.py") + " --demo"


def ftp_de_garmin(dato) -> dict:
    """FTP de ciclismo que devuelve Garmin (dict o lista de dicts): vatios enteros si está entre 50 y 600 W."""
    items = dato if isinstance(dato, list) else [dato]
    items = [x for x in items if isinstance(x, dict) and x.get("functionalThresholdPower")]
    items.sort(key=lambda x: str(x.get("calendarDate") or ""), reverse=True)    # el más reciente
    if not items:
        return {"vatios": None, "fecha": ""}
    try:
        w = int(round(float(items[0]["functionalThresholdPower"])))
    except (TypeError, ValueError):
        return {"vatios": None, "fecha": ""}
    return {"vatios": w if 50 <= w <= 600 else None, "fecha": str(items[0].get("calendarDate") or "")[:10]}


def preparar_datos(origen: str = DIR_RECURSOS, destino: str = DIR_DATOS) -> None:
    """Crea las carpetas de datos y copia los entrenos y rutas de ejemplo que falten (nunca pisa los tuyos)."""
    for sub in ("entrenos", "rutas", "salidas"):
        os.makedirs(os.path.join(destino, sub), exist_ok=True)
    if os.path.abspath(origen) == os.path.abspath(destino):
        return
    for sub in ("entrenos", "rutas"):
        carpeta = os.path.join(origen, sub)
        if not os.path.isdir(carpeta):
            continue
        for nombre in os.listdir(carpeta):
            dst = os.path.join(destino, sub, nombre)
            if not os.path.exists(dst):
                shutil.copy2(os.path.join(carpeta, nombre), dst)
CONFIG_DEFECTO = {"ftp": 220, "peso": 75.0, "bici_kg": 9.0, "zonas_fc": None,
                  "auto_garmin": False, "auto_strava": False, "garmin_python": None,
                  "proteccion_cadencia": True, "dificultad": 50, "arranque_suave": 5}

log = logging.getLogger("rodillo")


def leer_config() -> dict:
    cfg = dict(CONFIG_DEFECTO)
    try:
        with open(FICHERO_CONFIG, encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in CONFIG_DEFECTO})
    except (FileNotFoundError, ValueError):
        pass
    return cfg


def guardar_config(cfg: dict):
    with open(FICHERO_CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ======================================================================================
class Sesion:
    """Estado de la sesión: lecturas, reloj del entreno, control del rodillo y grabación."""

    def __init__(self, nodo: ant.Nodo | None, rodillo: ant.Rodillo | None,
                 potmetro: ant.Potenciometro | None, pulso: ant.Pulsometro | None,
                 cfg: dict, stick: str):
        self.nodo, self.rodillo, self.potmetro, self.pulso = nodo, rodillo, potmetro, pulso
        self.cfg = cfg
        self.stick = stick
        self.lock = threading.RLock()
        self.t_arranque = time.monotonic()
        # entreno
        self.entreno: entrenos.Entreno | None = None
        self.version = 0
        self.t_ent = 0.0
        self.terminado = False
        self.intensidad = 100
        self.erg = True
        # modo libre (sin entreno, o con ERG apagado)
        self.libre = {"modo": "pendiente", "vatios": 150, "pendiente": 0.0, "resistencia": 20}
        # grabación
        self.corriendo = False
        self.t_mov = 0.0
        self.dist_m = 0.0
        self.inicio_wall: float | None = None
        self.muestras: list[dict] = []
        self.guardado: list[str] = []
        self._hist = deque()
        self._t_tick = time.monotonic()
        self._ultimo_envio = None   # (modo, valor, t)
        self._lect = (None, None, None, None)
        self._parar = threading.Event()
        self.error_stick: str | None = None
        self.conexiones = None   # Conexiones (Garmin/Strava), solo al ejecutar la app
        self.proteccion = control.ProteccionCadencia()
        self.arranque = control.ArranqueSuave()
        self._modo_prev = None
        self.control_fc = control.ControlFC()
        # ruta GPX
        self.ruta: rutas.Ruta | None = None
        self.ruta_d = 0.0
        self.vel_virtual = 0.0          # m/s
        self.ruta_terminada = False
        self._aviso_fc: str | None = None
        self._fc_rango: tuple[int, int] | None = None
        self.aviso_control: str | None = None
        self.al_salir = None   # callback que apaga el servidor (orden «salir» de la web)

    # --- stick enchufado / desenchufado -------------------------------------------------
    def conectar(self, nodo, rodillo, potmetro, pulso, desc: str):
        with self.lock:
            self.nodo, self.rodillo, self.potmetro, self.pulso = nodo, rodillo, potmetro, pulso
            self.stick, self.error_stick = desc, None
            self.t_arranque = time.monotonic()
            self._ultimo_envio = None

    def desconectar(self):
        with self.lock:
            self.nodo = self.rodillo = self.potmetro = self.pulso = None
            self.stick = "buscando stick…"
            self._ultimo_envio = None

    # --- lecturas --------------------------------------------------------------------
    def lecturas(self):
        ahora = time.monotonic()
        pot = cad = vel = fc = None
        r, pm, hr = self.rodillo, self.potmetro, self.pulso
        if r and r.fresco(ahora):
            pot, cad, vel = r.potencia, r.cadencia, r.velocidad
        elif pm and pm.fresco(ahora):
            pot, cad = pm.potencia, pm.cadencia
        if hr and hr.fresco(ahora):
            fc = hr.fc
        elif r and r.fresco(ahora) and r.fc:
            fc = r.fc
        return pot, cad, vel, fc

    # --- bucle principal (4 Hz) -------------------------------------------------------
    def bucle(self):
        while not self._parar.wait(0.25):
            try:
                self.tick()
            except Exception:
                log.exception("error en el bucle de la sesión")

    def tick(self):
        with self.lock:
            ahora = time.monotonic()
            dt = min(1.0, ahora - self._t_tick)
            self._t_tick = ahora
            pot, cad, vel, fc = self.lecturas()
            self._lect = (pot, cad, vel, fc)
            self._hist.append((ahora, pot or 0))
            while self._hist and ahora - self._hist[0][0] > 3.0:
                self._hist.popleft()
            pedaleando = (pot or 0) > 0 or (cad or 0) > 0
            if self.corriendo and pedaleando:
                if self.inicio_wall is None:
                    self.inicio_wall = time.time()
                self.t_mov += dt
                if self.ruta and not self.ruta_terminada:
                    pend = self.ruta.pendiente(self.ruta_d)
                    vt = rutas.velocidad_virtual(pot or 0, pend, self.cfg["peso"] + self.cfg["bici_kg"])
                    self.vel_virtual += (vt - self.vel_virtual) * min(1.0, dt / 3)   # inercia
                    self.ruta_d = min(self.ruta.total, self.ruta_d + self.vel_virtual * dt)
                    self.dist_m = self.ruta_d
                    vel = round(self.vel_virtual * 3.6, 1)
                    if self.ruta_d >= self.ruta.total:
                        self.ruta_terminada = True
                        self.corriendo = False
                        log.info("ruta terminada")
                        self._guardar()
                else:
                    self.dist_m += (vel or 0) / 3.6 * dt
                if self.entreno and not self.terminado:
                    self.t_ent += dt
                    if self.t_ent >= self.entreno.total:
                        self.t_ent = self.entreno.total
                        self.terminado = True
                        self.corriendo = False
                        log.info("entreno terminado")
                        self._guardar()
                while self.t_mov >= len(self.muestras) + 1:
                    obj = self.objetivo()
                    m = {"t": len(self.muestras) + 1, "te": round(self.t_ent, 1),
                         "ts": time.time(), "w": pot, "fc": fc, "cad": cad, "vel": vel,
                         "dist": round(self.dist_m, 1),
                         "obj": round(obj[1]) if obj and obj[0] == "erg" else None}
                    if self.ruta:
                        la, lo = self.ruta.posicion(self.ruta_d)
                        m.update(lat=round(la, 6), lon=round(lo, 6), alt=round(self.ruta.altitud(self.ruta_d), 1),
                                 pend=round(self.ruta.pendiente(self.ruta_d), 1))
                    self.muestras.append(m)
            self._controlar(ahora)

    def pot3s(self):
        if not self._hist:
            return None
        return round(sum(w for _, w in self._hist) / len(self._hist))

    # --- control del rodillo ----------------------------------------------------------
    def objetivo(self):
        """(modo, valor) que debería tener el rodillo ahora, o None."""
        self._aviso_fc, self._fc_rango = None, None
        if self.ruta and not self.ruta_terminada:
            if not self.corriendo:
                return ("resistencia", 0.0)
            pend = self.ruta.pendiente(self.ruta_d) * self.cfg.get("dificultad", 50) / 100
            return ("pendiente", round(pend, 1))
        if self.entreno and not self.terminado:
            if not self.corriendo:
                return ("resistencia", 0.0)
            i, _ = self.entreno.posicion(self.t_ent)
            tr = self.entreno.tramos[i] if i < len(self.entreno.tramos) else None
            if tr and self.erg and tr.es_fc:
                rango = tr.rango_fc(self.cfg.get("zonas_fc"))
                if rango:
                    w, self._aviso_fc = self.control_fc.objetivo(rango, self._lect[3], time.monotonic(),
                                                                 self.cfg["ftp"], self.pot3s())
                    self._fc_rango = rango
                    return ("erg", w)
                self._aviso_fc = ("Este tramo va por zona de FC y no hay zonas guardadas: "
                                  "tráelas de Garmin en el menú. Mientras, va libre.")
            elif tr:
                self.control_fc.reiniciar()
            if tr and self.erg and not tr.libre and not tr.es_fc:
                return ("erg", self.entreno.objetivo(self.t_ent, self.cfg["ftp"]) * self.intensidad / 100)
            modo = self.libre["modo"] if self.libre["modo"] != "erg" else "pendiente"
            return (modo, float(self.libre[modo]))
        modo = self.libre["modo"]
        return (modo, float(self.libre[modo]))

    def _controlar(self, ahora: float):
        r = self.rodillo
        if not r or r.canal.estado != "conectado":
            self._ultimo_envio = None
            return
        if r.necesita_config:
            r.config_usuario(self.cfg["peso"], self.cfg["bici_kg"])
        obj = self.objetivo()
        if not obj:
            return
        modo, valor = obj
        self.aviso_control = None
        if modo == "erg":
            if self._modo_prev != "erg":            # empezar, reanudar o salir de un tramo sin ERG
                self.arranque.arrancar(ahora)
            valor0 = valor
            valor, self.aviso_control = self.arranque.aplicar(valor0, self._lect[1], ahora,
                                                              float(self.cfg.get("arranque_suave", 5) or 0))
            if self.arranque.estado != "normal":
                self.proteccion.reiniciar()
            else:
                valor, self.aviso_control = self.proteccion.aplicar(
                    valor0, self._lect[1], ahora, bool(self.cfg.get("proteccion_cadencia", True)))
        else:
            self.proteccion.reiniciar()
            self.arranque.estado = "normal"
        self._modo_prev = modo
        u = self._ultimo_envio
        umbral = {"erg": 2.0, "pendiente": 0.1, "resistencia": 1.0}[modo]
        cambio = u is None or u[0] != modo or abs(u[1] - valor) >= umbral
        transcurrido = 1e9 if u is None else ahora - u[2]
        if (cambio and transcurrido >= 1.0) or transcurrido >= 5.0:
            if modo == "erg":
                r.potencia_objetivo(valor)
            elif modo == "pendiente":
                r.pendiente(valor)
            else:
                r.resistencia(valor)
            self._ultimo_envio = (modo, valor, ahora)

    # --- comandos desde la web --------------------------------------------------------
    def comando(self, d: dict) -> dict:
        a = d.get("accion")
        if a in ("garmin_sync", "garmin_refrescar", "strava_config", "strava_desconectar", "subir", "auto",
                 "garmin_entrenos", "garmin_importar"):
            if not self.conexiones:
                return {"error": "Las cuentas no están disponibles en este modo."}
            return self.conexiones.comando(d, self)
        with self.lock:
            if a == "alternar":
                a = "pausa" if self.corriendo else "empezar"
            if a == "empezar":
                if self.terminado:
                    return {"error": "El entreno ya ha terminado: pulsa «Terminar y guardar» o carga otro."}
                self.corriendo = True
            elif a == "pausa":
                self.corriendo = False
            elif a == "saltar":
                if self.entreno and not self.terminado:
                    i, _ = self.entreno.posicion(self.t_ent)
                    self.t_ent = min(self.entreno.inicio(i + 1), self.entreno.total - 0.5)
            elif a == "atras":
                if self.entreno and not self.terminado:
                    i, dentro = self.entreno.posicion(self.t_ent)
                    self.t_ent = self.entreno.inicio(i if dentro > 5 or i == 0 else i - 1)
            elif a == "intensidad":
                self.intensidad = max(50, min(150, self.intensidad + int(d.get("delta", 0))))
            elif a == "erg":
                self.erg = bool(d.get("valor"))
            elif a == "libre":
                modo = d.get("modo", self.libre["modo"])
                if modo not in ("erg", "pendiente", "resistencia"):
                    return {"error": "modo no válido"}
                self.libre["modo"] = modo
                if "valor" in d:
                    v = float(d["valor"])
                    lim = {"erg": (0, 1500), "pendiente": (-10, 20), "resistencia": (0, 100)}[modo]
                    self.libre[modo] = round(max(lim[0], min(lim[1], v)), 1)
            elif a == "cargar_ruta":
                nombre = os.path.basename(str(d.get("archivo", "")))
                ruta = os.path.join(DIR_RUTAS, nombre)
                if not os.path.isfile(ruta):
                    return {"error": f"No existe {nombre}"}
                try:
                    self._poner_ruta(rutas.cargar(ruta))
                except (rutas.ErrorRuta, ValueError) as e:
                    return {"error": f"{nombre}: {e}"}
            elif a == "importar_ruta":
                nombre = os.path.basename(str(d.get("nombre", "")))
                contenido = str(d.get("contenido", ""))
                if not nombre.lower().endswith(".gpx"):
                    return {"error": "Solo ficheros .gpx"}
                if not contenido.strip() or len(contenido) > 20_000_000:
                    return {"error": "El fichero está vacío o es demasiado grande"}
                try:
                    r = rutas.desde_gpx(contenido, os.path.splitext(nombre)[0])
                except (rutas.ErrorRuta, ValueError) as e:
                    return {"error": f"{nombre} no se puede usar: {e}"}
                os.makedirs(DIR_RUTAS, exist_ok=True)
                destino = entrenos.nombre_fichero(os.path.splitext(nombre)[0], ".gpx", DIR_RUTAS)
                with open(destino, "w", encoding="utf-8") as f:
                    f.write(contenido)
                return {"ok": True, "archivo": os.path.basename(destino), "nombre": r.nombre,
                        "km": round(r.total / 1000, 1), "desnivel": round(r.desnivel())}
            elif a == "ruta_ir":
                if not self.ruta:
                    return {"error": "No hay ruta cargada"}
                self.ruta_d = max(0.0, min(self.ruta.total - 10, float(d.get("km", 0)) * 1000))
                self.ruta_terminada = False
            elif a == "dificultad":
                self.cfg["dificultad"] = max(0, min(100, int(self.cfg.get("dificultad", 50)) + int(d.get("delta", 0))))
                guardar_config(self.cfg)
            elif a == "cargar":
                nombre = os.path.basename(str(d.get("archivo", "")))
                ruta = os.path.join(DIR_ENTRENOS, nombre)
                if not os.path.isfile(ruta):
                    return {"error": f"No existe {nombre}"}
                try:
                    self._poner_entreno(entrenos.cargar(ruta))
                except (entrenos.ErrorEntreno, ValueError) as e:
                    return {"error": f"{nombre}: {e}"}
            elif a == "texto":
                try:
                    e = entrenos.desde_texto(str(d.get("texto", "")), "Entreno rápido")
                except (entrenos.ErrorEntreno, ValueError) as e:
                    return {"error": str(e)}
                if d.get("guardar"):
                    nombre = "".join(c if c.isalnum() or c in "-_" else "_" for c in e.nombre)[:60]
                    with open(os.path.join(DIR_ENTRENOS, nombre + ".txt"), "w", encoding="utf-8") as f:
                        f.write(f"nombre: {e.nombre}\n{d.get('texto', '')}\n")
                self._poner_entreno(e)
            elif a == "importar":
                nombre = os.path.basename(str(d.get("nombre", "")))
                ext = os.path.splitext(nombre)[1].lower()
                if ext not in (".zwo", ".erg", ".mrc", ".txt"):
                    return {"error": "Solo se pueden importar ficheros .zwo, .erg, .mrc o .txt"}
                contenido = str(d.get("contenido", ""))
                if not contenido.strip() or len(contenido) > 500_000:
                    return {"error": "El fichero está vacío o es demasiado grande"}
                ruta = entrenos.nombre_fichero(os.path.splitext(nombre)[0], ext, DIR_ENTRENOS)
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(contenido)
                try:
                    e = entrenos.cargar(ruta)
                except (entrenos.ErrorEntreno, ValueError) as err:
                    os.remove(ruta)
                    return {"error": f"{nombre} no se puede leer: {err}"}
                return {"ok": True, "archivo": os.path.basename(ruta), "nombre": e.nombre}
            elif a == "quitar_entreno":
                self._poner_entreno(None)
            elif a == "config":
                for k, (lo, hi) in {"ftp": (50, 600), "peso": (30, 200), "bici_kg": (3, 30)}.items():
                    if k in d:
                        self.cfg[k] = round(max(lo, min(hi, float(d[k]))), 1)
                self.cfg["ftp"] = int(self.cfg["ftp"])
                if "arranque_suave" in d:
                    self.cfg["arranque_suave"] = max(0, min(15, int(d["arranque_suave"])))
                if "proteccion_cadencia" in d:
                    self.cfg["proteccion_cadencia"] = bool(d["proteccion_cadencia"])
                guardar_config(self.cfg)
                if self.rodillo:
                    self.rodillo.necesita_config = True
                self.version += 1
            elif a == "terminar":
                guardadas = self._guardar()
                self._reiniciar()
                return {"ok": True, "guardado": guardadas}
            elif a == "salir":
                guardadas = self._guardar()
                if self.al_salir:
                    self.al_salir()
                return {"ok": True, "guardado": guardadas}
            else:
                return {"error": f"acción desconocida: {a}"}
            self._ultimo_envio = None if a in ("erg", "libre", "intensidad", "saltar", "atras",
                                              "empezar", "pausa") else self._ultimo_envio
            return {"ok": True}

    def nombre_sesion(self) -> str:
        if self.ruta:
            return self.ruta.nombre
        return self.entreno.nombre if self.entreno else "Rodillo"

    def _poner_ruta(self, r):
        self._poner_entreno(None)
        self.ruta = r
        self.version += 1
        log.info("ruta: %s (%.1f km)", r.nombre, r.total / 1000)

    def _poner_entreno(self, e):
        if self.muestras and self.t_mov > 60:
            self._guardar()
            self._reiniciar()
        self.ruta = None
        self.ruta_d, self.vel_virtual, self.ruta_terminada = 0.0, 0.0, False
        self.entreno = e
        self.t_ent = 0.0
        self.intensidad = 100
        self.terminado = False
        self.corriendo = False
        self.version += 1
        self._ultimo_envio = None
        log.info("entreno: %s", e.nombre if e else "modo libre")

    def _reiniciar(self):
        self.corriendo = False
        self.t_mov = self.t_ent = self.dist_m = 0.0
        self.terminado = False
        self.ruta_d, self.vel_virtual, self.ruta_terminada = 0.0, 0.0, False
        self.inicio_wall = None
        self.muestras = []
        self.version += 1

    # --- estado para la web -------------------------------------------------------------
    def _disp(self, s, extra=None) -> dict | None:
        if s is None:
            return None
        c = s.canal
        d = {"estado": c.estado, "num": c.disp[0] if c.disp else None, "info": s.info}
        d.update(extra or {})
        return d

    def estado(self) -> dict:
        with self.lock:
            pot, cad, vel, fc = self._lect
            r = self.rodillo
            ahora = time.monotonic()
            obj_vis = self.objetivo()
            avisos = []
            if self.aviso_control:
                avisos.append(self.aviso_control)
            if self._aviso_fc:
                avisos.append(self._aviso_fc)
            if self.nodo is None:
                avisos.append(self.error_stick or "No encuentro el stick ANT+ USB. Enchúfalo: lo detecto solo.")
            elif self.nodo.error:
                avisos.append(self.nodo.error + " — si lo vuelves a enchufar, lo reconecto solo.")
            if r:
                if r.canal.estado != "conectado" and ahora - self.t_arranque > 15:
                    if self.potmetro and self.potmetro.fresco(ahora):
                        avisos.append("No hay rodillo FE-C: solo se lee la potencia, el rodillo NO se ajusta. Sigue los vatios a mano.")
                    else:
                        avisos.append("No encuentro el rodillo FE-C. ¿Está encendido y con FE-C activado? Prueba «python3 rodillo.py scan».")
                if r.fresco(ahora) and r.limite in (1, 2) and obj_vis and obj_vis[0] == "erg":
                    avisos.append("Cadencia o marcha demasiado bajas para el objetivo" if r.limite == 1
                                  else "Cadencia o marcha demasiado altas para el objetivo")
                if r.calibracion - {"datos del ciclista"}:
                    avisos.append("El rodillo pide " + " y ".join(sorted(r.calibracion - {"datos del ciclista"})))
                if r.estado_cmd in (1, 2, 3) and r.ultimo_cmd is not None:
                    avisos.append(f"El rodillo responde «{ant.Rodillo.ESTADOS_CMD[r.estado_cmd]}» al comando 0x{r.ultimo_cmd:02X}")
                if r.capacidades and not r.capacidades["potencia"] and obj_vis and obj_vis[0] == "erg":
                    avisos.append("El rodillo dice que no admite potencia objetivo (ERG)")
            ent = None
            if self.entreno:
                e = self.entreno
                i, dentro = e.posicion(self.t_ent)
                n = len(e.tramos)
                tr = e.tramos[i] if i < n else None
                sig = e.tramos[i + 1] if i + 1 < n else None
                ftp = self.cfg["ftp"]
                ent = {"nombre": e.nombre, "total": e.total, "t": round(self.t_ent, 2), "i": i, "n": n,
                       "restante": (tr.dur - dentro) if tr else 0, "terminado": self.terminado,
                       "restante_total": max(0.0, e.total - self.t_ent),
                       "tramo": {"dur": tr.dur, "w0": tr.extremos(ftp)[0], "w1": tr.extremos(ftp)[1],
                                 "libre": tr.libre, "serie": list(tr.serie) if tr.serie else None,
                                 "fc": list(tr.rango_fc(self.cfg.get("zonas_fc")) or []) or None if tr.es_fc else None}
                       if tr else None,
                       "siguiente": {"dur": sig.dur, "w0": sig.extremos(ftp)[0], "w1": sig.extremos(ftp)[1],
                                     "libre": sig.libre, "serie": list(sig.serie) if sig.serie else None,
                                     "fc": list(sig.rango_fc(self.cfg.get("zonas_fc")) or []) or None
                                     if sig.es_fc else None} if sig else None}
            return {
                "demo": isinstance(getattr(self.nodo, "t", None), _TipoSim),
                "stick": self.stick,
                "disp": {
                    "rodillo": self._disp(r, r and {
                        "capacidades": r.capacidades, "resistencia_max": r.resistencia_max,
                        "estado_cmd": ant.Rodillo.ESTADOS_CMD.get(r.estado_cmd) if r.estado_cmd is not None else None,
                        "acks_ok": r.canal.acks_ok, "acks_fallidos": r.canal.acks_fallidos}),
                    "potencia": self._disp(self.potmetro),
                    "fc": self._disp(self.pulso, self.pulso and {"bateria": self.pulso.bateria}),
                },
                "potencia": pot, "potencia3s": self.pot3s(), "cadencia": cad, "velocidad": vel, "fc": fc,
                "objetivo": {"modo": obj_vis[0], "valor": round(obj_vis[1], 1),
                             "fc": list(self._fc_rango) if self._fc_rango else None} if obj_vis else None,
                "aplicado": bool(r and r.canal.estado == "conectado"),
                "corriendo": self.corriendo, "t_mov": round(self.t_mov, 1), "dist_km": round(self.dist_m / 1000, 2),
                "ruta": self._estado_ruta(),
                "entreno": ent, "version": self.version, "intensidad": self.intensidad, "erg": self.erg,
                "libre": self.libre, "ftp": self.cfg["ftp"], "peso": self.cfg["peso"], "bici_kg": self.cfg["bici_kg"],
                "zona_pot": zonas.zona_potencia(self.pot3s() if pot is not None else None, self.cfg["ftp"]),
                "zona_fc": zonas.zona_fc(fc, self.cfg.get("zonas_fc")), "zonas_fc": self.cfg.get("zonas_fc"),
                "auto_garmin": bool(self.cfg.get("auto_garmin")),
                "proteccion_cadencia": bool(self.cfg.get("proteccion_cadencia", True)),
                "arranque_suave": int(self.cfg.get("arranque_suave", 5) or 0), "auto_strava": bool(self.cfg.get("auto_strava")),
                "n_muestras": len(self.muestras), "resumen": self.resumen(), "avisos": avisos,
                "guardado": self.guardado,
            }

    def _estado_ruta(self) -> dict | None:
        r = self.ruta
        if not r:
            return None
        x = self.ruta_d
        return {"nombre": r.nombre, "total_km": round(r.total / 1000, 2), "km": round(x / 1000, 2),
                "quedan_km": round((r.total - x) / 1000, 2), "pendiente": round(r.pendiente(x), 1),
                "pendiente_aplicada": round(r.pendiente(x) * self.cfg.get("dificultad", 50) / 100, 1),
                "altitud": round(r.altitud(x)), "desnivel_hecho": round(r.desnivel(0, x)),
                "lat": round(r.posicion(x)[0], 6), "lon": round(r.posicion(x)[1], 6),
                "desnivel_queda": round(r.desnivel(x)), "velocidad": round(self.vel_virtual * 3.6, 1),
                "dificultad": self.cfg.get("dificultad", 50), "terminada": self.ruta_terminada}

    def ruta_json(self) -> dict:
        with self.lock:
            base = {"version": self.version}
            return base | (self.ruta.a_json() if self.ruta else {"nombre": None})

    def entreno_json(self) -> dict:
        with self.lock:
            base = {"version": self.version, "ftp": self.cfg["ftp"]}
            if not self.entreno:
                return base | {"nombre": None, "tramos": [], "total": 0}
            return base | self.entreno.a_json(self.cfg["ftp"], self.cfg.get("zonas_fc"))

    def muestras_desde(self, k: int) -> list:
        with self.lock:
            return [[m["t"], m["te"], m["w"], m["fc"], m["obj"]] for m in self.muestras[k:]]

    def resumen(self) -> dict:
        ws = [m["w"] for m in self.muestras if m["w"] is not None]
        fcs = [m["fc"] for m in self.muestras if m["fc"]]
        np_ = None
        if len(ws) >= 30:
            medias, acc = [], sum(ws[:30])
            medias.append(acc / 30)
            for i in range(30, len(ws)):
                acc += ws[i] - ws[i - 30]
                medias.append(acc / 30)
            np_ = (sum(x ** 4 for x in medias) / len(medias)) ** 0.25
        ftp = self.cfg["ftp"]
        return {
            "t": round(self.t_mov), "media": round(sum(ws) / len(ws)) if ws else None,
            "np": round(np_) if np_ else None, "max": max(ws) if ws else None,
            "fc_media": round(sum(fcs) / len(fcs)) if fcs else None, "fc_max": max(fcs) if fcs else None,
            "kj": round(sum(ws) / 1000), "if": round(np_ / ftp, 2) if np_ else None,
            "tss": round(len(ws) * np_ * (np_ / ftp) / (ftp * 36)) if np_ else None,
        }

    # --- grabación ----------------------------------------------------------------------
    def _guardar(self) -> list[str]:
        if len(self.muestras) < 30:
            return []
        os.makedirs(DIR_SALIDAS, exist_ok=True)
        t0 = self.inicio_wall or self.muestras[0]["ts"]
        nombre = self.nombre_sesion() if (self.entreno or self.ruta) else "libre"
        slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in nombre)[:40]
        base = os.path.join(DIR_SALIDAS, datetime.fromtimestamp(t0).strftime("%Y-%m-%d_%H%M") + "_" + slug)
        with open(base + ".csv", "w", encoding="utf-8") as f:
            f.write("segundo,hora,potencia_w,objetivo_w,fc,cadencia,velocidad_kmh,distancia_m\n")
            for m in self.muestras:
                hora = datetime.fromtimestamp(m["ts"]).strftime("%H:%M:%S")
                f.write(",".join("" if v is None else str(v) for v in
                                 (m["t"], hora, m["w"], m["obj"], m["fc"], m["cad"], m["vel"], m["dist"])) + "\n")
        with open(base + ".tcx", "w", encoding="utf-8") as f:
            f.write(tcx(self.muestras, t0, nombre))
        cortes, intens = self._vueltas()
        etiquetas = None
        if cortes and self.entreno:
            etiquetas = []
            for a, _ in cortes:
                i = self.entreno.posicion(max(0.0, self.muestras[a]["te"] - 0.5))[0]
                tr = self.entreno.tramos[i] if i < len(self.entreno.tramos) else None
                if tr is None:
                    etiquetas.append("después del entreno")
                elif tr.es_fc:
                    r = tr.rango_fc(self.cfg.get("zonas_fc"))
                    etiquetas.append(f"FC {r[0]}-{r[1]}" if r else "FC")
                elif tr.libre:
                    etiquetas.append("libre")
                else:
                    w0, w1 = tr.extremos(self.cfg["ftp"])
                    etiquetas.append(f"{round(w0)} W" if round(w0) == round(w1) else f"{round(w0)}→{round(w1)} W")
        ficha = {"nombre": self.nombre_sesion(), "descripcion": self._descripcion(),
                 "fecha": datetime.fromtimestamp(t0).strftime("%Y-%m-%d %H:%M"),
                 "resumen": resumen_mod.completo(self.muestras, self.cfg["ftp"], self.cfg.get("zonas_fc"),
                                                 cortes, etiquetas)}
        with open(base + ".json", "w", encoding="utf-8") as f:
            json.dump(ficha, f, ensure_ascii=False)
        with open(base + ".fit", "wb") as f:
            f.write(fit.actividad(self.muestras, self.cfg["ftp"], cortes, intens,
                                  fit.SUBSPORT_VIRTUAL if self.ruta else None))
        self.guardado = [base + ".fit", base + ".tcx", base + ".csv"]
        if self.conexiones:
            self.conexiones.auto(base + ".fit", self.nombre_sesion(),
                                 self._descripcion(), self.cfg)
        log.info("guardado %s.{fit,tcx,csv}", base)
        return self.guardado

    def _descripcion(self) -> str:
        r = self.resumen()
        partes = [f"{round(r['t'] / 60)} min"]
        if r["media"] is not None:
            partes.append(f"media {r['media']} W")
        if r["np"]:
            partes.append(f"NP {r['np']} W · IF {r['if']} · TSS {r['tss']}")
        if r["fc_media"]:
            partes.append(f"FC media {r['fc_media']}")
        return "Rodillo · " + " · ".join(partes)

    def _vueltas(self):
        """Una vuelta FIT por tramo del entreno (y otra para lo pedaleado después)."""
        e = self.entreno
        if not e or not self.muestras:
            return None, None
        cortes, intens, ini, previo = [], [], 0, None
        for k, m in enumerate(self.muestras):
            i = e.posicion(max(0.0, m["te"] - 0.5))[0]
            if previo is not None and i != previo:
                cortes.append((ini, k))
                intens.append(self._intensidad(previo))
                ini = k
            previo = i
        cortes.append((ini, len(self.muestras)))
        intens.append(self._intensidad(previo))
        return cortes, intens

    def _intensidad(self, i: int) -> int:
        e = self.entreno
        if i >= len(e.tramos):
            return fit.INTENSIDAD_ENFRIAR
        tr = e.tramos[i]
        previo = e.tramos[i - 1] if i > 0 else None
        if tr.serie and previo is not None and previo.serie == tr.serie:
            return fit.INTENSIDAD_DESCANSO          # recuperación dentro de una serie
        if i == 0 and tr.p1 > tr.p0:
            return fit.INTENSIDAD_CALENTAR
        if i == len(e.tramos) - 1 and tr.p1 < tr.p0:
            return fit.INTENSIDAD_ENFRIAR
        return fit.INTENSIDAD_ACTIVA

    def parar(self):
        self._parar.set()
        with self.lock:
            self._guardar()
            if self.rodillo and self.rodillo.canal.estado == "conectado":
                self.rodillo.resistencia(0)   # que no se quede clavado en vatios altos
                time.sleep(0.8)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tcx(muestras: list[dict], t0: float, nombre: str) -> str:
    """TCX (Garmin Training Center) con potencia, FC, cadencia y velocidad."""
    ws = [m["w"] for m in muestras if m["w"] is not None]
    fcs = [m["fc"] for m in muestras if m["fc"]]
    dist = muestras[-1]["dist"] if muestras else 0
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" '
           'xmlns:ns3="http://www.garmin.com/xmlschemas/ActivityExtension/v2">',
           '<Activities><Activity Sport="Biking">', f"<Id>{_iso(t0)}</Id>",
           f'<Lap StartTime="{_iso(t0)}">', f"<TotalTimeSeconds>{len(muestras)}</TotalTimeSeconds>",
           f"<DistanceMeters>{dist}</DistanceMeters>", f"<Calories>{round(sum(ws) / 1000)}</Calories>"]
    if fcs:
        out += [f"<AverageHeartRateBpm><Value>{round(sum(fcs) / len(fcs))}</Value></AverageHeartRateBpm>",
                f"<MaximumHeartRateBpm><Value>{max(fcs)}</Value></MaximumHeartRateBpm>"]
    out += ["<Intensity>Active</Intensity>", "<TriggerMethod>Manual</TriggerMethod>", "<Track>"]
    for m in muestras:
        p = [f"<Trackpoint><Time>{_iso(m['ts'])}</Time>", f"<DistanceMeters>{m['dist']}</DistanceMeters>"]
        if m["fc"]:
            p.append(f"<HeartRateBpm><Value>{m['fc']}</Value></HeartRateBpm>")
        if m["cad"] is not None:
            p.append(f"<Cadence>{min(254, m['cad'])}</Cadence>")
        ext = ""
        if m["vel"] is not None:
            ext += f"<ns3:Speed>{round(m['vel'] / 3.6, 3)}</ns3:Speed>"
        if m["w"] is not None:
            ext += f"<ns3:Watts>{m['w']}</ns3:Watts>"
        if ext:
            p.append(f"<Extensions><ns3:TPX>{ext}</ns3:TPX></Extensions>")
        p.append("</Trackpoint>")
        out.append("".join(p))
    out += ["</Track>", "</Lap>", f"<Notes>{escape(nombre)}</Notes>", "</Activity></Activities>",
            "</TrainingCenterDatabase>", ""]
    return "\n".join(out)


# ======================================================================================
class Conexiones:
    """Garmin Connect, Strava y las subidas de sesiones, para la web."""

    def __init__(self, cfg: dict, puerto: int, demo: bool = False, llavero=None, garmin=None, strava=None):
        self.puerto = puerto
        self.demo = demo
        self.llavero = llavero or cuentas.Llavero()
        self.strava = strava or cuentas.Strava(self.llavero)
        self.garmin = garmin or cuentas.Garmin(cfg)
        self.subidor = cuentas.Subidor(DIR_SALIDAS, {
            "garmin": lambda ruta, nombre, desc: self.garmin.subir(ruta),
            "strava": lambda ruta, nombre, desc: self.strava.subir(ruta, nombre, desc)})

    @property
    def redirect(self) -> str:
        return f"http://localhost:{self.puerto}/strava/callback"

    def estado(self, refrescar: bool = False) -> dict:
        return {"garmin": self.garmin.estado(refrescar), "strava": self.strava.estado(), "demo": self.demo}

    def auto(self, ruta: str, nombre: str, descripcion: str, cfg: dict):
        if self.demo:
            return                      # nunca subir sesiones simuladas
        for s in ("garmin", "strava"):
            if cfg.get(f"auto_{s}"):
                self.subidor.lanzar(s, ruta, nombre, descripcion)

    def comando(self, d: dict, sesion: "Sesion") -> dict:
        a = d.get("accion")
        try:
            if a == "garmin_refrescar":
                return {"ok": True, "cuentas": self.estado(True)}
            if a == "garmin_sync":
                p = self.garmin.perfil()
                if not p.get("ok"):
                    return {"error": p.get("error") or "Garmin no responde"}
                z = zonas.zonas_fc_de_garmin(p.get("zonas_fc") or [])
                ftp = ftp_de_garmin(p.get("ftp"))
                anterior = None
                with sesion.lock:
                    if z:
                        z["fecha"] = time.strftime("%Y-%m-%d")
                        sesion.cfg["zonas_fc"] = z
                    if ftp["vatios"] is not None and ftp["vatios"] != sesion.cfg["ftp"]:
                        anterior = sesion.cfg["ftp"]
                        sesion.cfg["ftp"] = ftp["vatios"]
                        if sesion.rodillo:
                            sesion.rodillo.necesita_config = True
                        sesion.version += 1                 # recalcula los vatios del entreno con el FTP nuevo
                    if z or anterior is not None:
                        guardar_config(sesion.cfg)
                return {"ok": True, "zonas_fc": z, "ftp_garmin": ftp["vatios"], "ftp_fecha": ftp["fecha"],
                        "ftp_anterior": anterior, "ftp": sesion.cfg["ftp"]}
            if a == "auto":
                s = d.get("servicio")
                if s not in ("garmin", "strava"):
                    return {"error": "servicio no válido"}
                with sesion.lock:
                    sesion.cfg[f"auto_{s}"] = bool(d.get("valor"))
                    guardar_config(sesion.cfg)
                return {"ok": True}
            if a == "strava_config":
                self.strava.configurar(d.get("client_id", ""), d.get("client_secret", ""))
                return {"ok": True, "url": "/strava/conectar"}
            if a == "garmin_entrenos":
                r = self.garmin.entrenos()
                return {"ok": True, "entrenos": r["entrenos"]} if r.get("ok") else {"error": r.get("error")}
            if a == "garmin_importar":
                r = self.garmin.entreno(str(d.get("id", "")))
                if not r.get("ok"):
                    return {"error": r.get("error")}
                nombre, texto, avisos = entrenos.desde_garmin(r["entreno"])
                ruta = entrenos.nombre_fichero(nombre, ".txt", DIR_ENTRENOS)
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(texto)
                return {"ok": True, "archivo": os.path.basename(ruta), "nombre": nombre, "avisos": avisos}
            if a == "strava_desconectar":
                self.strava.desconectar()
                return {"ok": True}
            if a == "subir":
                if self.demo:
                    return {"error": "En modo demo no se sube nada (son datos simulados)."}
                s = d.get("servicio")
                archivo = os.path.basename(str(d.get("archivo", "")))
                ruta = os.path.join(DIR_SALIDAS, archivo)
                if s not in ("garmin", "strava") or not archivo.endswith(".fit") or not os.path.isfile(ruta):
                    return {"error": "No encuentro esa sesión."}
                ficha = {}
                try:
                    with open(ruta[:-4] + ".json", encoding="utf-8") as f:
                        ficha = json.load(f)
                except (OSError, ValueError):
                    pass
                lanzada = self.subidor.lanzar(s, ruta, ficha.get("nombre") or "Rodillo",
                                              ficha.get("descripcion") or "Rodillo", forzar=bool(d.get("forzar")))
                return {"ok": True, "lanzada": lanzada}
        except ValueError as e:
            return {"error": str(e)}
        return {"error": f"acción desconocida: {a}"}


# ======================================================================================
# Servidor web
# ======================================================================================
def crear_servidor(sesion: Sesion, host: str, puerto: int) -> ThreadingHTTPServer:
    class Manejador(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, codigo=200):
            cuerpo = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(codigo)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                with open(os.path.join(DIR_WEB, "index.html"), "rb") as f:
                    cuerpo = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)
            elif u.path == "/api/estado":
                self._json(sesion.estado())
            elif u.path == "/api/entreno":
                self._json(sesion.entreno_json())
            elif u.path == "/api/rutas":
                self._json(rutas.listar(DIR_RUTAS))
            elif u.path == "/api/ruta":
                self._json(sesion.ruta_json())
            elif u.path == "/api/entrenos":
                self._json(entrenos.listar(DIR_ENTRENOS))
            elif u.path == "/api/muestras":
                k = int(parse_qs(u.query).get("desde", ["0"])[0])
                self._json(sesion.muestras_desde(max(0, k)))
            elif u.path == "/api/cuentas" and sesion.conexiones:
                self._json(sesion.conexiones.estado())
            elif u.path == "/api/historial":
                self._json(resumen_mod.historial(DIR_SALIDAS))
            elif u.path == "/api/resumen":
                d = resumen_mod.leer(DIR_SALIDAS, parse_qs(u.query).get("archivo", [""])[0])
                self._json(d if d else {"error": "no encontrado"}, 200 if d else 404)
            elif u.path == "/api/sesiones" and sesion.conexiones:
                self._json(sesion.conexiones.subidor.sesiones())
            elif u.path == "/strava/conectar" and sesion.conexiones:
                try:
                    destino = sesion.conexiones.strava.url_autorizar(sesion.conexiones.redirect)
                except ValueError as e:
                    return self._html(f"<p>{escape(str(e))}</p>")
                self.send_response(302)
                self.send_header("Location", destino)
                self.end_headers()
            elif u.path == "/strava/callback" and sesion.conexiones:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if "error" in q:
                    return self._html("<p>Has cancelado la autorización en Strava.</p>")
                try:
                    est = sesion.conexiones.strava.canjear(q.get("code", ""), q.get("state"), q.get("scope"))
                except ValueError as e:
                    return self._html(f"<p>⚠ {escape(str(e))}</p>")
                self._html(f"<p>✓ Strava conectado{(' como ' + escape(est['atleta'])) if est.get('atleta') else ''}.</p>"
                           "<p>Vuelvo a la app…</p><script>setTimeout(() => location.href = '/', 1500)</script>")
            else:
                self._json({"error": "no encontrado"}, 404)

        def _html(self, cuerpo: str):
            pagina = ("<!doctype html><meta charset='utf-8'><title>Rodillo</title><body style='font-family:system-ui;"
                      "background:#0b0f14;color:#e8eef4;padding:40px;font-size:20px'>" + cuerpo +
                      "<p><a style='color:#7cb4ff' href='/'>Volver a Rodillo</a></p>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(pagina)))
            self.end_headers()
            self.wfile.write(pagina)

        def do_POST(self):
            if urlparse(self.path).path != "/api/cmd":
                return self._json({"error": "no encontrado"}, 404)
            n = int(self.headers.get("Content-Length", 0))
            try:
                d = json.loads(self.rfile.read(min(n, 100_000)) or b"{}")
            except ValueError:
                return self._json({"error": "JSON no válido"}, 400)
            self._json(sesion.comando(d))

    srv = ThreadingHTTPServer((host, puerto), Manejador)
    srv.daemon_threads = True
    return srv


# ======================================================================================
# Arranque
# ======================================================================================
class _TipoSim:  # marcador para saber si el transporte es el simulador
    pass


def obtener_transporte(args):
    """(transporte, descripción), o (None, None) si no hay stick. PermissionError si no hay permiso."""
    if args.demo:
        import simulador

        class Sim(simulador.StickSimulado, _TipoSim):
            pass
        return Sim(ftp=args.ftp or leer_config()["ftp"]), "simulado (--demo)"
    # Linux: el puerto serie del kernel (/dev/ttyUSB*, solo biblioteca estándar) y, si no hay, USB con pyusb.
    # Windows y Mac: USB con pyusb (pip install pyusb libusb-package).
    usar_usb = getattr(args, "usb", False)
    if not usar_usb:
        puerto = args.puerto or (ant.buscar_puerto() if sys.platform.startswith("linux") else None)
        if puerto and os.path.exists(puerto):
            try:
                return ant.PuertoSerie(puerto), puerto
            except PermissionError as e:
                raise PermissionError(f"Sin permiso para abrir {puerto}: tu usuario tiene que estar en el grupo "
                                      "'dialout'.") from e
        if args.puerto:
            return None, None
    try:
        dev = ant.buscar_usb()
    except ant.ErrorUSB:
        if usar_usb or not sys.platform.startswith("linux"):
            raise
        return None, None                      # en Linux sin pyusb: seguimos esperando el ttyUSB
    if dev is None:
        return None, None
    try:
        t = ant.PuertoUSB(dev)
    except PermissionError as e:
        raise PermissionError(f"{e}. " + AYUDA_PERMISO_USB) from e
    except ant.ErrorUSB as e:
        raise ant.ErrorUSB(f"{e}. " + AYUDA_PERMISO_USB) from e
    return t, t.ruta


if sys.platform == "win32":
    AYUDA_PERMISO_USB = ("En Windows el stick necesita el driver WinUSB: instálalo una vez con Zadig "
                         "(zadig.akeo.ie, elige «ANT USB-m Stick» → WinUSB) y cierra Garmin Express u otras apps ANT.")
elif sys.platform == "darwin":
    AYUDA_PERMISO_USB = "En Mac cierra cualquier otra app que use el stick ANT (Zwift, Garmin Express…)."
else:
    AYUDA_PERMISO_USB = ("En Linux por USB directo hace falta una regla udev, p. ej. "
                         "SUBSYSTEM==\"usb\", ATTR{idVendor}==\"0fcf\", MODE=\"0666\" en /etc/udev/rules.d/99-ant.rules")


def abrir_transporte(args):
    try:
        transporte, desc = obtener_transporte(args)
    except (PermissionError, ant.ErrorUSB) as e:
        sys.exit(str(e))
    if transporte is None:
        if sys.platform.startswith("linux") and not getattr(args, "usb", False):
            sys.exit("No encuentro el stick ANT+ (ningún /dev/ttyUSB* de Garmin/Dynastream, vendor 0fcf).\n"
                     "Enchúfalo y mira 'dmesg | tail' y 'ls -l /dev/ttyUSB*'.\n"
                     "Para probar la app sin hardware: " + ORDEN_DEMO)
        sys.exit("No encuentro el stick ANT+ por USB (vendor 0fcf). Enchúfalo y vuelve a probar.\n"
                 + AYUDA_PERMISO_USB + "\nPara probar la app sin hardware: " + ORDEN_DEMO)
    return transporte, desc


def conector(sesion: Sesion, args):
    """Busca el stick, lo pone en marcha y lo vuelve a conectar si se desenchufa."""
    while not sesion._parar.is_set():
        nodo = sesion.nodo
        if nodo is not None and nodo.error:
            log.warning("stick perdido (%s); espero a que vuelva", nodo.error)
            sesion.desconectar()
            try:
                nodo.cerrar()
            except Exception:
                log.exception("error cerrando el stick")
        elif nodo is None:
            try:
                transporte, desc = obtener_transporte(args)
            except (PermissionError, OSError) as e:
                sesion.error_stick, transporte = str(e), None
            if transporte is not None:
                nuevo = ant.Nodo(transporte)
                try:
                    nuevo.iniciar()
                    rod = ant.abrir_sensor(nuevo, ant.Rodillo, args.rodillo_id)
                    pm = ant.abrir_sensor(nuevo, ant.Potenciometro)
                    fc = ant.abrir_sensor(nuevo, ant.Pulsometro, args.fc_id)
                    sesion.conectar(nuevo, rod, pm, fc, desc)
                    log.info("stick listo: %s", desc)
                except Exception as e:
                    log.error("el stick no responde: %s", e)
                    sesion.error_stick = f"El stick está enchufado pero no responde ({e}). Prueba a desenchufarlo y volverlo a enchufar."
                    try:
                        nuevo.cerrar()
                    except Exception:
                        pass
        sesion._parar.wait(2.0)


def escanear(args):
    """Escucha 30 s y dice qué aparatos ANT+ hay y qué sabe hacer el rodillo."""
    transporte, desc = abrir_transporte(args)
    print(f"Stick ANT: {desc}")
    nodo = ant.Nodo(transporte)
    nodo.iniciar()
    print(f"Mensajes extendidos (nº de dispositivo en cada mensaje): {'sí' if nodo.ext_ok else 'no'}")
    t0 = time.monotonic()
    vistos: dict[str, set] = {}

    def anotar(nombre):
        def f(num, tipo, trans):
            print(f"[{time.monotonic() - t0:5.1f}s] {nombre}: dispositivo nº {num}, tipo {tipo} "
                  f"({ant.TIPOS.get(tipo, 'desconocido')}), transmisión 0x{trans:02X}")
            vistos.setdefault(nombre, set()).add((num, tipo))
        return f

    rod = ant.abrir_sensor(nodo, ant.Rodillo, args.rodillo_id)
    pm = ant.abrir_sensor(nodo, ant.Potenciometro)
    fc = ant.abrir_sensor(nodo, ant.Pulsometro, args.fc_id)
    comodin = nodo.canal("comodín", 0, ant.PERIODO_FEC)
    for s in (rod, pm, fc):
        s.canal.on_disp = anotar(s.NOMBRE)
    comodin.on_disp = anotar("comodín (cualquier ANT+)")
    print(f"Escuchando {args.segundos} s… (pedalea y ponte la banda humedecida)\n")
    try:
        siguiente = 5
        while (t := time.monotonic() - t0) < args.segundos:
            time.sleep(0.2)
            if t >= siguiente:
                siguiente += 5
                partes = []
                if rod.fresco():
                    partes.append(f"rodillo {rod.potencia} W, {rod.cadencia} rpm, {rod.velocidad} km/h")
                if pm.fresco():
                    partes.append(f"potencia {pm.potencia} W")
                if fc.fresco():
                    partes.append(f"FC {fc.fc}")
                print(f"[{t:5.1f}s] " + (" · ".join(partes) if partes else "nada todavía…"))
    except KeyboardInterrupt:
        pass
    print("\n=== Resultado ===")
    if rod.canal.disp:
        print(f"Rodillo FE-C: SÍ (nº {rod.canal.disp[0]}). Páginas vistas: {sorted(rod.canal.paginas)}")
        if rod.info:
            print(f"  Fabricante {rod.info.get('fabricante')}, modelo {rod.info.get('modelo')}, "
                  f"versión de software {rod.info.get('version_sw')}, serie {rod.info.get('serie')}")
        if rod.capacidades:
            c = rod.capacidades
            print(f"  Capacidades: resistencia {'sí' if c['resistencia'] else 'no'}, "
                  f"potencia objetivo/ERG {'sí' if c['potencia'] else 'no'}, "
                  f"simulación/pendiente {'sí' if c['simulacion'] else 'no'}; "
                  f"resistencia máx {rod.resistencia_max} N")
        else:
            print("  No ha contestado a la petición de capacidades (página 54); el ERG puede funcionar igual.")
        print("  → La app puede ajustar el rodillo (modo ERG).")
    elif pm.canal.disp:
        print("Rodillo FE-C: NO. Medidor de potencia ANT+: SÍ → la app enseña la potencia pero NO puede ajustar el rodillo.")
    else:
        print("Rodillo: NO he oído nada del rodillo en ANT+ FE-C ni en ANT+ potencia.")
        print("  Los Bkool antiguos (Classic/Pro anteriores a agosto de 2014) traen un protocolo propio;")
        print("  sólo hablan FE-C si se les actualizó el firmware (los de versión 3.02 no se pueden).")
    print(f"Banda de FC: {'SÍ (nº %d)' % fc.canal.disp[0] if fc.canal.disp else 'NO'}"
          + (f", última lectura {fc.fc} ppm" if fc.fc else ""))
    otros = vistos.get("comodín (cualquier ANT+)")
    if otros:
        print("Canal comodín: " + ", ".join(f"nº {n} tipo {t} ({ant.TIPOS.get(t, 'desconocido')})" for n, t in otros))
    nodo.cerrar()


def ejecutar(args):
    cfg = leer_config()
    if args.ftp:
        cfg["ftp"] = args.ftp
    if args.peso:
        cfg["peso"] = args.peso
    sesion = Sesion(None, None, None, None, cfg, "buscando stick…")
    srv = crear_servidor(sesion, args.host, args.port)   # primero: si el puerto está ocupado, falla ya
    sesion.conexiones = Conexiones(cfg, args.port, demo=args.demo)
    sesion.al_salir = lambda: threading.Thread(target=srv.shutdown, daemon=True).start()
    threading.Thread(target=sesion.bucle, daemon=True, name="sesion").start()
    threading.Thread(target=conector, args=(sesion, args), daemon=True, name="conector").start()
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
    print(f"Rodillo en marcha. Abre {url}  — Ctrl+C para salir (guarda la sesión).", flush=True)
    if args.host == "0.0.0.0":
        print("Escuchando en todas las interfaces: para verlo desde otro equipo, firewalld tiene que dejar pasar "
              f"el puerto {args.port}/tcp.")
    if not args.no_navegador:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    def salir(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, salir)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nSaliendo…")
    finally:
        sesion.parar()
        if sesion.guardado:
            print("Sesión guardada en:\n  " + "\n  ".join(sesion.guardado), flush=True)
        srv.server_close()
        if sesion.nodo:
            sesion.nodo.cerrar()
        sesion.conexiones.subidor.esperar(90)   # que acaben las subidas en marcha


def ayudante_garmin(argumentos: list[str]) -> None:
    """Orden interna del ejecutable: hace de garmin_ayudante.py (que lleva garminconnect dentro)."""
    import garmin_ayudante
    sys.argv = [sys.argv[0], *argumentos]
    garmin_ayudante.main()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "garmin-ayudante":    # uso interno, no sale en --help
        return ayudante_garmin(sys.argv[2:])
    ap = argparse.ArgumentParser(description="Rodillo ANT+ FE-C: potencia, FC y entrenos con ERG")
    ap.add_argument("orden", nargs="?", default="run", choices=["run", "scan", "garmin-login"],
                    help="run (por defecto) arranca la app; scan diagnostica qué emite cada aparato; "
                         "garmin-login inicia sesión en Garmin Connect para subir actividades")
    ap.add_argument("--demo", action="store_true", help="rodillo y banda simulados (sin hardware)")
    ap.add_argument("--puerto", help="puerto del stick (por defecto lo busca: /dev/ttyUSB*)")
    ap.add_argument("--usb", action="store_true", help="hablar con el stick por USB con pyusb (por defecto en Windows y Mac)")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 para verlo desde la tablet o la tele")
    ap.add_argument("--port", type=int, default=8088)
    ap.add_argument("--ftp", type=int, help="FTP en vatios (se guarda en config.json desde la web)")
    ap.add_argument("--peso", type=float, help="tu peso en kg (lo usa el rodillo en modo pendiente)")
    ap.add_argument("--rodillo-id", type=int, default=0, help="nº ANT del rodillo (0 = el primero que oiga)")
    ap.add_argument("--fc-id", type=int, default=0, help="nº ANT de la banda (0 = la primera que oiga)")
    ap.add_argument("--segundos", type=int, default=30, help="duración del scan")
    ap.add_argument("--no-navegador", action="store_true", help="no abrir el navegador")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if EMPAQUETADO:
        preparar_datos()
        print(f"Tus entrenos, rutas, sesiones y ajustes están en {DIR_DATOS}", flush=True)
    if args.orden == "garmin-login":
        if EMPAQUETADO:
            return ayudante_garmin(["login"])
        py = cuentas.buscar_python_garmin(leer_config().get("garmin_python"))
        if not py:
            sys.exit("No encuentro la librería garminconnect: pip install garminconnect (Python 3.12+).")
        import subprocess
        sys.exit(subprocess.call([*cuentas.orden_ayudante(py), "login"]))
    if args.orden == "scan":
        escanear(args)
    else:
        ejecutar(args)


if __name__ == "__main__":
    main()
