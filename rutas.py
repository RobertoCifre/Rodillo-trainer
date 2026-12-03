"""Rutas GPX para el modo pendiente: perfil, pendiente en cada punto, cimas y velocidad virtual."""
from __future__ import annotations

import bisect
import math
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

PASO = 10.0          # m entre puntos del perfil remuestreado


class ErrorRuta(ValueError):
    pass


def _dist(a, b) -> float:
    """Distancia en metros entre (lat, lon) (haversine)."""
    r = 6371000.0
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


@dataclass
class Ruta:
    nombre: str
    d: list[float]                       # distancia (m) cada PASO
    ele: list[float]                     # altitud suavizada (m)
    lat: list[float]
    lon: list[float]
    cimas: list[dict] = field(default_factory=list)
    origen: str = ""
    salida: str = ""                     # nombre del waypoint de salida/llegada, si lo hay
    meta: str = ""

    @property
    def total(self) -> float:
        return self.d[-1]

    def _interp(self, serie: list[float], x: float) -> float:
        x = max(0.0, min(self.total, x))
        i = min(len(self.d) - 2, int(x / PASO))
        f = (x - self.d[i]) / PASO
        return serie[i] + (serie[i + 1] - serie[i]) * f

    def altitud(self, x: float) -> float:
        return self._interp(self.ele, x)

    def posicion(self, x: float) -> tuple[float, float]:
        return self._interp(self.lat, x), self._interp(self.lon, x)

    def pendiente(self, x: float, ventana: float = 50.0) -> float:
        """Pendiente (%) centrada en x, sobre ±ventana metros."""
        a, b = max(0.0, x - ventana), min(self.total, x + ventana)
        if b - a < 1:
            return 0.0
        return max(-25.0, min(25.0, (self.altitud(b) - self.altitud(a)) / (b - a) * 100))

    def desnivel(self, desde: float = 0.0, hasta: float | None = None) -> float:
        hasta = self.total if hasta is None else hasta
        i0, i1 = int(max(0.0, desde) / PASO), int(min(self.total, hasta) / PASO)
        return sum(max(0.0, self.ele[i + 1] - self.ele[i]) for i in range(i0, min(i1, len(self.ele) - 1)))

    def a_json(self, n: int = 600) -> dict:
        paso = max(1, len(self.d) // n)
        idx = list(range(0, len(self.d), paso))
        if idx[-1] != len(self.d) - 1:
            idx.append(len(self.d) - 1)
        return {"nombre": self.nombre, "total_km": round(self.total / 1000, 2),
                "desnivel": round(self.desnivel()), "min": round(min(self.ele)), "max": round(max(self.ele)),
                "km": [round(self.d[i] / 1000, 3) for i in idx], "ele": [round(self.ele[i], 1) for i in idx],
                "lat": [round(self.lat[i], 5) for i in idx], "lon": [round(self.lon[i], 5) for i in idx],
                "cimas": self.cimas, "origen": self.origen, "salida": self.salida, "meta": self.meta}


def desde_gpx(texto: str, nombre_def: str = "Ruta") -> Ruta:
    try:
        raiz = ET.fromstring(texto.strip())
    except ET.ParseError as e:
        raise ErrorRuta(f"GPX no válido: {e}") from e
    nombre = None
    puntos, wpts = [], []
    for el in raiz.iter():
        t = _local(el.tag)
        if t in ("trkpt", "rtept"):
            try:
                lat, lon = float(el.get("lat")), float(el.get("lon"))
            except (TypeError, ValueError):
                continue
            e = next((c.text for c in el if _local(c.tag) == "ele"), None)
            puntos.append((lat, lon, float(e) if e not in (None, "") else None))
        elif t == "wpt":
            n = next((c.text for c in el if _local(c.tag) == "name"), None)
            try:
                wpts.append((float(el.get("lat")), float(el.get("lon")), (n or "").strip()))
            except (TypeError, ValueError):
                pass
        elif t in ("trk", "rte", "metadata") and nombre is None:
            n = next((c.text for c in el if _local(c.tag) == "name"), None)
            if n and n.strip():
                nombre = n.strip()
    if len(puntos) < 2:
        raise ErrorRuta("el GPX no tiene un track o ruta con puntos")
    if all(p[2] is None for p in puntos):
        raise ErrorRuta("el GPX no tiene altitudes (<ele>): no se puede simular la pendiente")
    # rellenar altitudes que falten
    ult = next(p[2] for p in puntos if p[2] is not None)
    pts = []
    for la, lo, e in puntos:
        ult = e if e is not None else ult
        pts.append((la, lo, ult))
    # distancia acumulada (sin puntos repetidos)
    acum, d = [0.0], [pts[0]]
    for p in pts[1:]:
        s = _dist(d[-1], p)
        if s > 0.5:
            acum.append(acum[-1] + s)
            d.append(p)
    if acum[-1] < 200:
        raise ErrorRuta("la ruta es demasiado corta")
    # remuestreo cada PASO metros
    xs, la, lo, el = [], [], [], []
    x, j = 0.0, 0
    while x <= acum[-1]:
        while j < len(acum) - 2 and acum[j + 1] < x:
            j += 1
        f = (x - acum[j]) / (acum[j + 1] - acum[j]) if acum[j + 1] > acum[j] else 0.0
        xs.append(x)
        la.append(d[j][0] + (d[j + 1][0] - d[j][0]) * f)
        lo.append(d[j][1] + (d[j + 1][1] - d[j][1]) * f)
        el.append(d[j][2] + (d[j + 1][2] - d[j][2]) * f)
        x += PASO
    # suavizado de altitud (media móvil de ~100 m) para que el GPS no meta rampas falsas
    k = 5
    suave = []
    for i in range(len(el)):
        tramo = el[max(0, i - k):i + k + 1]
        suave.append(sum(tramo) / len(tramo))
    r = Ruta(nombre or nombre_def, xs, suave, la, lo)
    r.cimas = _cimas(r, wpts)
    r.salida = _nombre_cerca(wpts, r.lat[0], r.lon[0], 500)
    r.meta = _nombre_cerca(wpts, r.lat[-1], r.lon[-1], 500)
    return r


def _nombre_cerca(wpts, lat: float, lon: float, radio: float) -> str:
    for wl, wo, wn in wpts:
        if wn and _dist((wl, wo), (lat, lon)) < radio:
            return wn
    return ""


def categoria(subida_m: float, pend_media: float) -> str:
    """Categoría aproximada del puerto (HC, 1..4 o "" si no llega), por desnivel × pendiente media.
    Calibrada a ojo con puertos conocidos: Alpe d'Huez (1100 m al 8 %) HC, Grand Ballon (~1000 m al 6 %) 1ª."""
    p = subida_m * max(0.0, pend_media)
    for umbral, cat in ((8000, "HC"), (4500, "1"), (2200, "2"), (1000, "3"), (350, "4")):
        if p >= umbral:
            return cat
    return ""


def _cimas(r: Ruta, wpts, prominencia: float = 80.0, separacion: float = 2000.0) -> list[dict]:
    """Máximos con al menos `prominencia` m de bajada a ambos lados antes de otro punto más alto."""
    e, n = r.ele, len(r.ele)
    cand = [i for i in range(1, n - 1) if e[i] >= e[i - 1] and e[i] >= e[i + 1]]
    cand.append(n - 1)   # la llegada en alto también cuenta si es prominente
    cimas = []
    for i in sorted(cand, key=lambda i: -e[i]):
        izq = e[i]
        j = i
        while j > 0 and e[j - 1] <= e[i]:
            j -= 1
            izq = min(izq, e[j])
        der, j = e[i], i
        while j < n - 1 and e[j + 1] <= e[i]:
            j += 1
            der = min(der, e[j])
        prom = e[i] - max(izq if i > 0 else e[i], der if i < n - 1 else izq)
        if i == n - 1:
            prom = e[i] - izq
        if prom >= prominencia and all(abs(r.d[i] - r.d[c["i"]]) > separacion for c in cimas):
            nombre = _nombre_cerca(wpts, r.lat[i], r.lon[i], 400)
            cimas.append({"i": i, "km": round(r.d[i] / 1000, 2), "ele": round(e[i]), "nombre": nombre})
    cimas.sort(key=lambda c: c["km"])
    # la subida de cada cima empieza en el punto más bajo desde la cima anterior (o la salida)
    previa = 0
    for c in cimas:
        i = c["i"]
        pie = min(range(previa, i + 1), key=lambda j: e[j])
        sube, largo = e[i] - e[pie], r.d[i] - r.d[pie]
        pend = sube / largo * 100 if largo > 0 else 0.0
        c.update(pie_km=round(r.d[pie] / 1000, 2), subida=round(sube), pend_media=round(pend, 1),
                 cat=categoria(sube, pend))
        previa = i
    return [{k: v for k, v in c.items() if k != "i"} for c in cimas]


def cargar(ruta: str) -> Ruta:
    with open(ruta, encoding="utf-8", errors="replace") as f:
        r = desde_gpx(f.read(), os.path.splitext(os.path.basename(ruta))[0].replace("_", " "))
    r.origen = os.path.basename(ruta)
    return r


def listar(carpeta: str) -> list[str]:
    try:
        return sorted(f for f in os.listdir(carpeta) if f.lower().endswith(".gpx"))
    except FileNotFoundError:
        return []


def velocidad_virtual(potencia: float, pendiente_pct: float, masa_kg: float,
                      crr: float = 0.005, cda: float = 0.32, rho: float = 1.2) -> float:
    """Velocidad (m/s) a la que irías por la carretera con esa potencia y pendiente (régimen estable)."""
    g = 9.81
    th = math.atan(pendiente_pct / 100)
    f_peso = masa_kg * g * (math.sin(th) + crr * math.cos(th))

    def sobra(v):
        return (f_peso + 0.5 * rho * cda * v * v) * v - potencia
    lo, hi = 0.0, 25.0
    if sobra(hi) < 0:
        return hi
    if sobra(lo) > 0 and f_peso >= 0:
        return 0.0
    # cuesta abajo sin pedalear, la velocidad sale de la gravedad (raíz positiva de la cúbica)
    for _ in range(60):
        m = (lo + hi) / 2
        if sobra(m) > 0:
            hi = m
        else:
            lo = m
    return (lo + hi) / 2


def gpx_ejemplo(nombre: str = "Puerto de ejemplo (ficticio)") -> str:
    """Ruta inventada para probar: llano, puerto largo, bajada, segundo puerto y final en alto."""
    perfil = [(0, 100), (4000, 110), (6000, 180), (10000, 450), (13500, 720), (14500, 730),
              (19000, 320), (20500, 300), (23000, 470), (26000, 690), (27000, 640), (30000, 560)]
    pts = []
    x = 0.0
    while x <= perfil[-1][0]:
        k = max(i for i, p in enumerate(perfil) if p[0] <= x)
        if k == len(perfil) - 1:
            e = perfil[-1][1]
        else:
            (x0, e0), (x1, e1) = perfil[k], perfil[k + 1]
            e = e0 + (e1 - e0) * (x - x0) / (x1 - x0)
        e += 6 * math.sin(x / 700)
        lat = 40.0 + x / 111_195
        lon = 0.0 + math.sin(x / 3000) * 0.01
        pts.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><ele>{e:.1f}</ele></trkpt>')
        x += 25
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="rodillo" '
            'xmlns="http://www.topografix.com/GPX/1/1">\n'
            f'<wpt lat="{40.0 + 14600 / 111_195:.6f}" lon="{math.sin(14600 / 3000) * 0.01:.6f}"><name>Alto ficticio</name></wpt>\n'
            f'<trk><name>{nombre}</name><trkseg>\n' + "\n".join(pts) + "\n</trkseg></trk></gpx>\n")
