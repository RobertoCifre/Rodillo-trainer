#!/usr/bin/env python3
"""Ayudante de Garmin Connect para Rodillo (vía NO oficial: librería garminconnect).

Se ejecuta con el Python que tenga garminconnect (el del MCP de Garmin; rodillo.py lo busca solo)
y usa la sesión guardada en ~/.garminconnect (o $GARMINTOKENS). Escribe una línea JSON.

  garmin_ayudante.py estado            ¿hay sesión válida? (nombre del usuario)
  garmin_ayudante.py perfil            zonas de FC y FTP de ciclismo
  garmin_ayudante.py subir F.fit       importa la actividad (como importación: Garmin no la reenvía)
  garmin_ayudante.py entrenos          lista los entrenos guardados en Garmin Connect
  garmin_ayudante.py entreno ID        JSON completo de un entreno
  garmin_ayudante.py login             inicia sesión pidiendo email, contraseña y MFA por la terminal
"""
import getpass
import json
import os
import sys

TOKENS = os.environ.get("GARMINTOKENS") or os.path.expanduser("~/.garminconnect")
# Dentro del ejecutable empaquetado el login se hace con «<ejecutable> garmin-login»
ORDEN_LOGIN = (os.path.basename(sys.executable) if getattr(sys, "frozen", False)
               else "python3 rodillo.py") + " garmin-login"


def salir(**d):
    print(json.dumps(d, ensure_ascii=False, default=str))
    sys.exit(0 if d.get("ok") else 1)


try:
    from garminconnect import Garmin
except ImportError:
    salir(ok=False, sin_libreria=True, error="Este Python no tiene la librería garminconnect.")


def cliente():
    g = Garmin()
    g.login(tokenstore=TOKENS)
    return g


def resultado_subida(r):
    det = r.get("detailedImportResult", r) if isinstance(r, dict) else {}
    ids = [s.get("internalId") for s in det.get("successes") or [] if s.get("internalId")]
    fallos = [m.get("content") for f in det.get("failures") or [] for m in f.get("messages") or []]
    if ids:
        salir(ok=True, id=ids[0], url=f"https://connect.garmin.com/modern/activity/{ids[0]}")
    if fallos:
        texto = "; ".join(x for x in fallos if x)
        if "uplicate" in texto:
            salir(ok=True, duplicada=True, aviso="Ya estaba en Garmin Connect")
        salir(ok=False, error=texto)
    salir(ok=True, aviso="Garmin la ha aceptado y la está procesando")


def main():
    orden = sys.argv[1] if len(sys.argv) > 1 else ""
    if orden == "login":
        email = input("Email de Garmin Connect: ").strip()
        clave = getpass.getpass("Contraseña (no se muestra): ")
        g = Garmin(email, clave, prompt_mfa=lambda: input("Código de verificación (MFA): ").strip())
        g.login(tokenstore=TOKENS)
        salir(ok=True, nombre=g.get_full_name())
    try:
        g = cliente()
    except Exception as e:
        salir(ok=False, error=f"Sin sesión válida de Garmin ({e}). Inicia sesión con: {ORDEN_LOGIN}")
    if orden == "estado":
        salir(ok=True, nombre=g.get_full_name())
    elif orden == "perfil":
        zonas = g.connectapi("/biometric-service/heartRateZones")
        try:
            ftp = g.get_cycling_ftp()
        except Exception:
            ftp = None
        salir(ok=True, zonas_fc=zonas, ftp=ftp)
    elif orden == "entrenos":
        lista = g.get_workouts(0, 200) or []
        salir(ok=True, entrenos=[{"id": w.get("workoutId"), "nombre": w.get("workoutName"),
                                  "deporte": (w.get("sportType") or {}).get("sportTypeKey"),
                                  "duracion": w.get("estimatedDurationInSecs")} for w in lista])
    elif orden == "entreno" and len(sys.argv) > 2:
        salir(ok=True, entreno=g.get_workout_by_id(sys.argv[2]))
    elif orden == "subir" and len(sys.argv) > 2:
        try:
            r = g.import_activity(sys.argv[2])
        except Exception as e:
            if "uplicate" in str(e):
                salir(ok=True, duplicada=True, aviso="Ya estaba en Garmin Connect")
            salir(ok=False, error=str(e))
        resultado_subida(r)
    else:
        salir(ok=False, error=f"orden desconocida: {orden}")


if __name__ == "__main__":
    main()
