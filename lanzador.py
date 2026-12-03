#!/usr/bin/env python3
"""Lanzador del icono «Rodillo» del escritorio (sin terminal).

  lanzador.py           arranca rodillo.py en segundo plano (si no lo está ya) y abre el navegador
  lanzador.py --demo    igual, con rodillo y banda simulados
  lanzador.py --parar   guarda la sesión, suelta el rodillo y cierra el programa

El registro queda en ~/.local/state/rodillo/rodillo.log.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

DIR = os.path.dirname(os.path.abspath(__file__))
PUERTO = int(os.environ.get("RODILLO_PUERTO", "8088"))
URL = f"http://localhost:{PUERTO}/"
LOG = os.path.join(os.path.expanduser("~/.local/state/rodillo"), "rodillo.log")
ICONO = os.path.join(DIR, "icono.svg")
PRUEBA = os.environ.get("RODILLO_PRUEBA") == "1"   # pruebas: ni navegador ni notificaciones


def en_marcha() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PUERTO), timeout=0.5):
            return True
    except OSError:
        return False


def avisar(titulo: str, texto: str = ""):
    print(f"{titulo}: {texto}" if texto else titulo)
    if not PRUEBA and shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Rodillo", "-i", ICONO, titulo, texto], check=False)


def abrir_navegador():
    if PRUEBA:
        return
    subprocess.Popen(["xdg-open", URL], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def ultimas_lineas(n: int = 6) -> str:
    try:
        with open(LOG, errors="replace") as f:
            return "".join(f.readlines()[-n:]).strip()
    except OSError:
        return ""


def arrancar(demo: bool):
    if en_marcha():
        abrir_navegador()
        return 0
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
        os.replace(LOG, LOG + ".1")
    cmd = [sys.executable, os.path.join(DIR, "rodillo.py"), "--no-navegador", "--port", str(PUERTO)]
    if demo:
        cmd.append("--demo")
    with open(LOG, "a") as log:
        log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd[1:])}\n")
        log.flush()
        p = subprocess.Popen(cmd, cwd=DIR, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(75):  # hasta 15 s
        if en_marcha():
            abrir_navegador()
            return 0
        if p.poll() is not None:
            avisar("Rodillo no ha arrancado", ultimas_lineas() or f"mira {LOG}")
            return 1
        time.sleep(0.2)
    avisar("Rodillo tarda en arrancar", f"mira {LOG}")
    return 1


def parar():
    if not en_marcha():
        avisar("Rodillo", "No estaba en marcha.")
        return 0
    req = urllib.request.Request(URL + "api/cmd", data=json.dumps({"accion": "salir"}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            res = json.load(r)
    except OSError as e:
        avisar("Rodillo", f"No he podido pararlo: {e}")
        return 1
    for _ in range(50):
        if not en_marcha():
            break
        time.sleep(0.1)
    g = res.get("guardado") or []
    avisar("Rodillo cerrado", "Sesión guardada: " + ", ".join(os.path.basename(x) for x in g) if g
           else "No había nada que guardar.")
    return 0


def main():
    if "--parar" in sys.argv:
        return parar()
    return arrancar("--demo" in sys.argv)


if __name__ == "__main__":
    sys.exit(main())
