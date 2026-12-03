"""Zonas de potencia y de FC con decimal, como las muestran los Garmin: 2.5 = mitad de la zona 2.

Se trunca a una décima (2.97 -> 2.9) para no anunciar la zona siguiente antes de tiempo.
"""
from __future__ import annotations

import math

# Potencia: 7 zonas por % del FTP (las de Garmin por defecto, que son las de Coggan)
POT_SUELOS = (0.0, 0.55, 0.76, 0.91, 1.06, 1.21, 1.51)
POT_TECHO = 2.0          # para dar decimal dentro de la Z7
POT_NOMBRES = ("Z1 recuperación", "Z2 resistencia", "Z3 tempo", "Z4 umbral", "Z5 VO2máx",
               "Z6 anaeróbico", "Z7 neuromuscular")


def _trunc(x: float) -> float:
    return math.floor(x * 10 + 1e-9) / 10


def decimal(v: float | None, suelos, techo: float, base: float | None = None) -> float | None:
    """Zona con decimal. suelos: inicio de cada zona (ascendente); techo: final de la última.
    Por debajo de la zona 1 devuelve 0.x respecto a «base» (p.ej. la FC en reposo)."""
    if v is None or not suelos:
        return None
    if v < suelos[0]:
        if base is None or base >= suelos[0]:
            return 0.0
        return _trunc(min(0.99, max(0.0, (v - base) / (suelos[0] - base))))
    limites = list(suelos) + [techo]
    for k in range(len(suelos)):
        lo, hi = limites[k], limites[k + 1]
        if v < hi or k == len(suelos) - 1:
            frac = (v - lo) / (hi - lo) if hi > lo else 0.0
            return _trunc(k + 1 + min(0.99, max(0.0, frac)))
    return None


def zona_potencia(vatios: float | None, ftp: float | None) -> float | None:
    if vatios is None or not ftp:
        return None
    return decimal(vatios / ftp, POT_SUELOS, POT_TECHO)


def zona_fc(fc: float | None, zonas: dict | None) -> float | None:
    """zonas: {"suelos": [z1..z5], "max": fc_max, "reposo": fc_reposo} (formato de config.json)."""
    if not fc or not zonas or not zonas.get("suelos") or not zonas.get("max"):
        return None
    return decimal(fc, zonas["suelos"], zonas["max"], zonas.get("reposo"))


def zonas_fc_de_garmin(lista: list[dict]) -> dict | None:
    """Convierte la respuesta de /biometric-service/heartRateZones al formato de config.json.
    Usa las zonas de ciclismo si existen; si no, las genéricas (DEFAULT)."""
    por_deporte = {z.get("sport"): z for z in lista or []}
    z = por_deporte.get("CYCLING") or por_deporte.get("DEFAULT")
    if not z:
        return None
    suelos = [z.get(f"zone{i}Floor") for i in range(1, 6)]
    if any(s is None for s in suelos) or not z.get("maxHeartRateUsed"):
        return None
    reposo = z.get("restingHeartRateUsed") or (por_deporte.get("DEFAULT") or {}).get("restingHeartRateUsed")
    return {"suelos": suelos, "max": z["maxHeartRateUsed"], "reposo": reposo,
            "umbral": z.get("lactateThresholdHeartRateUsed"),
            "origen": "Garmin (ciclismo)" if "CYCLING" in por_deporte else "Garmin (genéricas)"}
