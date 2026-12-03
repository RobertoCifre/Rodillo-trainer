"""Resumen de una sesión (zonas, vueltas) e historial a partir de las fichas .json de salidas/."""
from __future__ import annotations

import glob
import json
import os

import zonas


def _np(ws: list[float]) -> float | None:
    if len(ws) < 30:
        return None
    acc = sum(ws[:30])
    medias = [acc / 30]
    for i in range(30, len(ws)):
        acc += ws[i] - ws[i - 30]
        medias.append(acc / 30)
    return (sum(x ** 4 for x in medias) / len(medias)) ** 0.25


def _media(xs):
    return round(sum(xs) / len(xs)) if xs else None


def completo(muestras: list[dict], ftp: float, zonas_fc: dict | None,
             cortes: list[tuple[int, int]] | None = None, etiquetas: list[str] | None = None) -> dict:
    ws = [m["w"] for m in muestras if m["w"] is not None]
    fcs = [m["fc"] for m in muestras if m["fc"]]
    np_ = _np(ws)
    if_ = np_ / ftp if np_ and ftp else None
    # segundos en cada zona (una muestra = 1 s)
    pot_z = [0] * 7
    for w in ws:
        z = zonas.zona_potencia(w, ftp)
        if z is not None:
            pot_z[min(6, max(0, int(z) - 1))] += 1
    fc_z = None
    if zonas_fc and zonas_fc.get("suelos"):
        fc_z = [0] * 6                      # Z0 (por debajo de Z1) .. Z5
        for fc in fcs:
            z = zonas.zona_fc(fc, zonas_fc)
            if z is not None:
                fc_z[min(5, int(z))] += 1
    vueltas = []
    for k, (a, b) in enumerate(cortes or []):
        tramo = muestras[a:b]
        if not tramo:
            continue
        tw = [m["w"] for m in tramo if m["w"] is not None]
        tf = [m["fc"] for m in tramo if m["fc"]]
        vueltas.append({"n": k + 1, "etiqueta": (etiquetas or [None] * (k + 1))[k] if etiquetas and k < len(etiquetas) else None,
                        "dur": len(tramo), "media": _media(tw), "fc_media": _media(tf),
                        "fc_max": max(tf) if tf else None,
                        "obj": _media([m["obj"] for m in tramo if m.get("obj") is not None])})
    return {
        "t": len(muestras), "media": _media(ws), "max": max(ws) if ws else None,
        "np": round(np_) if np_ else None, "if": round(if_, 2) if if_ else None,
        "tss": round(len(ws) * np_ * if_ / (ftp * 36)) if if_ else None, "kj": round(sum(ws) / 1000),
        "fc_media": _media(fcs), "fc_max": max(fcs) if fcs else None,
        "dist_km": round((muestras[-1]["dist"] if muestras else 0) / 1000, 2),
        "cad_media": _media([m["cad"] for m in muestras if m["cad"]]),
        "ftp": ftp, "zonas_pot": pot_z, "zonas_fc": fc_z, "vueltas": vueltas,
    }


def historial(carpeta: str, n: int = 60) -> list[dict]:
    """Fichas de sesiones guardadas (más recientes primero), sin el detalle de vueltas."""
    salida = []
    for ruta in sorted(glob.glob(os.path.join(carpeta, "*.json")), reverse=True):
        if os.path.basename(ruta) == "subidas.json":
            continue
        try:
            with open(ruta, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        r = d.get("resumen") or {}
        salida.append({"archivo": os.path.basename(ruta)[:-5], "nombre": d.get("nombre"), "fecha": d.get("fecha"),
                       **{k: r.get(k) for k in ("t", "media", "np", "if", "tss", "kj", "fc_media", "fc_max",
                                                "dist_km")}})
        if len(salida) >= n:
            break
    return salida


def leer(carpeta: str, archivo: str) -> dict | None:
    ruta = os.path.join(carpeta, os.path.basename(archivo) + ".json")
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
