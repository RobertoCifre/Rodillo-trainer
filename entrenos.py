"""Entrenos estructurados: lectura de .zwo (Zwift), .erg/.mrc y un formato de texto propio.

Formato de texto (una línea o separado por comas; '#' empieza un comentario):

    nombre: Sweet spot 3x10
    10m 45-70%            rampa del 45 al 70 % del FTP en 10 minutos
    3x(10m 90%, 5m 55%)   repeticiones (se pueden anidar)
    30s 400w              vatios absolutos
    1m30s 120%            duraciones: 1h, 10m, 10min, 90s, 1m30s, 1:30
    5m libre              tramo sin objetivo (rodillo en modo pendiente 0 %)
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


@dataclass
class Tramo:
    dur: float            # segundos
    p0: float             # inicio: fracción del FTP (rel) o vatios
    p1: float             # final (igual que p0 si es constante)
    rel: bool = True
    libre: bool = False
    serie: tuple[int, int] | None = None   # (k, N) si es parte de una repetición «Nx(...)»
    fc: tuple[int, int] | None = None      # objetivo de pulsaciones (lo, hi): el ERG se ajusta por FC
    fc_zona: int | None = None             # o una zona de FC (se resuelve con las zonas de config.json)

    @property
    def es_fc(self) -> bool:
        return self.fc is not None or self.fc_zona is not None

    def rango_fc(self, zonas_fc: dict | None) -> tuple[int, int] | None:
        if self.fc:
            return self.fc
        if self.fc_zona and zonas_fc and zonas_fc.get("suelos"):
            suelos = list(zonas_fc["suelos"]) + [zonas_fc.get("max") or zonas_fc["suelos"][-1] + 15]
            z = max(1, min(len(zonas_fc["suelos"]), self.fc_zona))
            return int(suelos[z - 1]), int(suelos[z]) - (0 if z == len(zonas_fc["suelos"]) else 1)
        return None

    def vatios(self, x: float, ftp: float) -> float | None:
        """Objetivo a la fracción x (0..1) del tramo."""
        if self.libre or self.es_fc:
            return None
        p = self.p0 + (self.p1 - self.p0) * min(1.0, max(0.0, x))
        return p * ftp if self.rel else p

    def extremos(self, ftp: float) -> tuple[float | None, float | None]:
        return self.vatios(0.0, ftp), self.vatios(1.0, ftp)


@dataclass
class Entreno:
    nombre: str
    tramos: list[Tramo] = field(default_factory=list)
    origen: str = ""

    @property
    def total(self) -> float:
        return sum(t.dur for t in self.tramos)

    def inicio(self, i: int) -> float:
        return sum(t.dur for t in self.tramos[:i])

    def posicion(self, t: float) -> tuple[int, float]:
        """(índice del tramo, segundos dentro del tramo). Índice = len(tramos) si ha terminado."""
        acc = 0.0
        for i, tr in enumerate(self.tramos):
            if t < acc + tr.dur:
                return i, t - acc
            acc += tr.dur
        return len(self.tramos), 0.0

    def objetivo(self, t: float, ftp: float) -> float | None:
        i, dentro = self.posicion(t)
        if i >= len(self.tramos):
            return None
        tr = self.tramos[i]
        return tr.vatios(dentro / tr.dur if tr.dur else 0.0, ftp)

    def a_json(self, ftp: float, zonas_fc: dict | None = None) -> dict:
        tramos, ini = [], 0.0
        for tr in self.tramos:
            w0, w1 = tr.extremos(ftp)
            fc = tr.rango_fc(zonas_fc) if tr.es_fc else None
            tramos.append({"ini": ini, "dur": tr.dur, "w0": w0, "w1": w1, "libre": tr.libre,
                           "serie": list(tr.serie) if tr.serie else None,
                           "fc": list(fc) if fc else None, "fc_zona": tr.fc_zona})
            ini += tr.dur
        return {"nombre": self.nombre, "total": ini, "tramos": tramos, "origen": self.origen}


class ErrorEntreno(ValueError):
    pass


# ---------------------------------------------------------------------------------------
def cargar(ruta: str) -> Entreno:
    with open(ruta, encoding="utf-8", errors="replace") as f:
        texto = f.read()
    base = os.path.splitext(os.path.basename(ruta))[0]
    ext = os.path.splitext(ruta)[1].lower()
    if ext == ".zwo":
        e = desde_zwo(texto, base)
    elif ext in (".erg", ".mrc"):
        e = desde_erg_mrc(texto, base)
    else:
        e = desde_texto(texto, base)
    e.origen = os.path.basename(ruta)
    return e


def _f(el, *nombres, defecto=None):
    """Atributo numérico, sin distinguir mayúsculas."""
    attrs = {k.lower(): v for k, v in el.attrib.items()}
    for n in nombres:
        v = attrs.get(n.lower())
        if v not in (None, ""):
            return float(v)
    return defecto


def desde_zwo(texto: str, nombre: str = "Entreno") -> Entreno:
    try:
        raiz = ET.fromstring(texto.strip())
    except ET.ParseError as e:
        raise ErrorEntreno(f"XML no válido: {e}") from e
    n = raiz.findtext("name")
    w = raiz.find("workout")
    if w is None:
        raise ErrorEntreno("el .zwo no tiene <workout>")
    tramos: list[Tramo] = []
    for el in w:
        tag = el.tag.lower()
        dur = _f(el, "Duration", defecto=0.0)
        if tag in ("warmup", "cooldown", "ramp"):
            lo = _f(el, "PowerLow", "Power", defecto=0.5)
            hi = _f(el, "PowerHigh", "Power", defecto=lo)
            if tag == "warmup":
                lo, hi = min(lo, hi), max(lo, hi)
            elif tag == "cooldown":
                lo, hi = max(lo, hi), min(lo, hi)
            tramos.append(Tramo(dur, lo, hi))
        elif tag == "steadystate":
            p = _f(el, "Power")
            if p is None:
                lo, hi = _f(el, "PowerLow", defecto=0.5), _f(el, "PowerHigh", defecto=0.5)
                p = (lo + hi) / 2
            tramos.append(Tramo(dur, p, p))
        elif tag == "intervalst":
            rep = int(_f(el, "Repeat", defecto=1))
            on_d, off_d = _f(el, "OnDuration", defecto=0.0), _f(el, "OffDuration", defecto=0.0)
            on_p = _f(el, "OnPower")
            if on_p is None:
                on_p = (_f(el, "PowerOnLow", defecto=1.0) + _f(el, "PowerOnHigh", defecto=1.0)) / 2
            off_p = _f(el, "OffPower")
            if off_p is None:
                off_p = (_f(el, "PowerOffLow", defecto=0.5) + _f(el, "PowerOffHigh", defecto=0.5)) / 2
            for k in range(rep):
                if on_d:
                    tramos.append(Tramo(on_d, on_p, on_p, serie=(k + 1, rep)))
                if off_d:
                    tramos.append(Tramo(off_d, off_p, off_p, serie=(k + 1, rep)))
        elif tag in ("freeride", "maxeffort"):
            tramos.append(Tramo(dur, 0, 0, libre=True))
        # textevent y otros: se ignoran
    tramos = [t for t in tramos if t.dur > 0]
    if not tramos:
        raise ErrorEntreno("el .zwo no tiene tramos reconocibles")
    return Entreno(n.strip() if n and n.strip() else nombre, tramos)


def desde_erg_mrc(texto: str, nombre: str = "Entreno") -> Entreno:
    rel, puntos, en_datos = None, [], False
    for linea in texto.splitlines():
        s = linea.strip()
        su = s.upper()
        if not s or s.startswith(";"):
            continue
        if su.startswith("[COURSE DATA"):
            en_datos = True
            continue
        if su.startswith("[END COURSE DATA"):
            en_datos = False
            continue
        if not en_datos:
            if "MINUTES" in su and "PERCENT" in su:
                rel = True
            elif "MINUTES" in su and "WATTS" in su:
                rel = False
            elif su.startswith(("FILE NAME", "DESCRIPTION")) and "=" in s:
                v = s.split("=", 1)[1].strip()
                if v and su.startswith("FILE NAME"):
                    nombre = os.path.splitext(v)[0]
            continue
        partes = s.replace(",", " ").split()
        if len(partes) >= 2:
            try:
                puntos.append((float(partes[0]), float(partes[1])))
            except ValueError:
                pass
    if rel is None:
        raise ErrorEntreno("no encuentro la cabecera 'MINUTES WATTS' ni 'MINUTES PERCENT'")
    tramos = []
    for (t0, p0), (t1, p1) in zip(puntos, puntos[1:]):
        if t1 > t0:
            esc = 0.01 if rel else 1.0
            tramos.append(Tramo((t1 - t0) * 60, p0 * esc, p1 * esc, rel=rel))
    if not tramos:
        raise ErrorEntreno("el fichero no tiene datos de tramos")
    return Entreno(nombre, tramos)


_RE_DUR = re.compile(r"^(?:(\d+(?:[.,]\d+)?)h)?(?:(\d+(?:[.,]\d+)?)m(?:in)?)?(?:(\d+(?:[.,]\d+)?)s)?$")
_RE_POT = re.compile(r"^(\d+(?:[.,]\d+)?)(?:-(\d+(?:[.,]\d+)?))?(%|w)$")
_RE_REP = re.compile(r"^(\d+)\s*[x×*]\s*\((.*)\)$", re.S)


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def _duracion(s: str) -> float:
    s = s.strip().lower()
    if ":" in s:
        partes = [int(p) for p in s.split(":")]
        seg = 0
        for p in partes:
            seg = seg * 60 + p
        return float(seg)
    m = _RE_DUR.match(s)
    if not s or not m or not any(m.groups()):
        raise ErrorEntreno(f"duración no válida: '{s}' (ejemplos: 10m, 90s, 1m30s, 1:30)")
    h, mi, se = (_num(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mi * 60 + se


def _trozos(s: str) -> list[str]:
    """Separa por comas, punto y coma o saltos de línea fuera de paréntesis."""
    out, prof, cur = [], 0, []
    for ch in s:
        if ch == "(":
            prof += 1
        elif ch == ")":
            prof -= 1
        if ch in ",;\n" and prof == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def _tramo(item: str) -> Tramo:
    m = re.match(r"^(\S+?)\s*(?:@\s*|\s+)(.+)$", item.strip())
    if not m:
        raise ErrorEntreno(f"no entiendo '{item}' (ejemplo: '10m 90%' o '30s 400w')")
    dur = _duracion(m.group(1))
    pot = re.sub(r"\s+", "", m.group(2).lower())
    if pot in ("libre", "free", "freeride"):
        return Tramo(dur, 0, 0, libre=True)
    mf = re.match(r"^fc(?:z(\d)|(\d{2,3})-(\d{2,3}))(?:ppm)?$", pot)
    if mf:
        if mf.group(1):
            return Tramo(dur, 0, 0, fc_zona=int(mf.group(1)))
        lo, hi = sorted((int(mf.group(2)), int(mf.group(3))))
        if not 40 <= lo <= hi <= 230:
            raise ErrorEntreno(f"pulsaciones fuera de rango en '{item}'")
        return Tramo(dur, 0, 0, fc=(lo, hi))
    mp = _RE_POT.match(pot)
    if not mp:
        raise ErrorEntreno(f"potencia no válida en '{item}' (ejemplos: 90%, 50-70%, 250w, libre, fc 135-145, fcZ2)")
    a = _num(mp.group(1))
    b = _num(mp.group(2)) if mp.group(2) else a
    if mp.group(3) == "%":
        return Tramo(dur, a / 100, b / 100, rel=True)
    return Tramo(dur, a, b, rel=False)


def _lista(s: str, prof: int = 0) -> list[Tramo]:
    if prof > 5:
        raise ErrorEntreno("demasiados paréntesis anidados")
    res: list[Tramo] = []
    for it in _trozos(s):
        m = _RE_REP.match(it)
        if m:
            dentro = _lista(m.group(2), prof + 1)
            n = int(m.group(1))
            for k in range(n):   # si ya venía de una repetición interior, manda la interior
                res.extend(Tramo(t.dur, t.p0, t.p1, t.rel, t.libre, t.serie or (k + 1, n), t.fc, t.fc_zona)
                           for t in dentro)
        else:
            res.append(_tramo(it))
    return res


def desde_texto(texto: str, nombre: str = "Entreno") -> Entreno:
    lineas = []
    for linea in texto.splitlines():
        s = linea.strip()
        if s.lower().startswith("nombre:"):
            nombre = s.split(":", 1)[1].strip() or nombre
            continue
        lineas.append(s.split("#", 1)[0])
    tramos = [t for t in _lista("\n".join(lineas)) if t.dur > 0]
    if not tramos:
        raise ErrorEntreno("el entreno está vacío")
    if len(tramos) > 2000:
        raise ErrorEntreno("demasiados tramos")
    return Entreno(nombre, tramos)


def listar(carpeta: str) -> list[str]:
    try:
        return sorted(f for f in os.listdir(carpeta)
                      if f.lower().endswith((".zwo", ".erg", ".mrc", ".txt")))
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------------------------------
# Entrenos de Garmin Connect (JSON de workout-service) -> formato de texto
POT_ZONA_GARMIN = {1: 50, 2: 65, 3: 83, 4: 98, 5: 113, 6: 135, 7: 160}   # % FTP en el centro de cada zona


def _dur_txt(seg: float) -> str:
    seg = int(round(seg))
    m, s_ = divmod(seg, 60)
    return (f"{m}m" if m else "") + (f"{s_}s" if s_ or not m else "")


def _paso_garmin(p: dict, avisos: list) -> str:
    if p.get("type") == "RepeatGroupDTO":
        n = int(p.get("numberOfIterations") or 1)
        hijos = [_paso_garmin(h, avisos) for h in p.get("workoutSteps") or []]
        return f"{n}x(" + ", ".join(hijos) + ")"
    cond = ((p.get("endCondition") or {}).get("conditionTypeKey") or "")
    if cond == "time" and p.get("endConditionValue"):
        dur = _dur_txt(float(p["endConditionValue"]))
    else:
        avisos.append(f"paso {p.get('stepOrder')}: termina por «{cond or '?'}», no por tiempo: lo pongo como 5 min libres")
        dur = "5m"
    t = ((p.get("targetType") or {}).get("workoutTargetTypeKey") or "no.target")
    v1, v2, zona = p.get("targetValueOne"), p.get("targetValueTwo"), p.get("zoneNumber")
    unidad = ((p.get("targetValueUnit") or {}).get("unitKey") or "")
    if t == "heart.rate.zone":
        if zona:
            return f"{dur} fcZ{int(zona)}"
        if v1 and v2:
            lo, hi = sorted((int(round(v1)), int(round(v2))))
            return f"{dur} fc {lo}-{hi}"
    if t in ("power.zone", "power.between", "power.lap", "power.3s", "power.10s", "power.30s"):
        if zona and not v1:
            return f"{dur} {POT_ZONA_GARMIN.get(int(zona), 65)}%"
        if v1 and v2:
            media = (float(v1) + float(v2)) / 2
            if unidad == "percent" or (t == "power.zone" and media < 30):
                return f"{dur} {round(media)}%"
            return f"{dur} {round(media)}w"
    if t not in ("no.target", "open"):
        avisos.append(f"paso {p.get('stepOrder')}: objetivo «{t}» no aplicable en el rodillo: tramo libre")
    return f"{dur} libre"


def desde_garmin(w: dict) -> tuple[str, str, list[str]]:
    """(nombre, texto en formato propio, avisos) a partir del JSON completo de un entreno de Garmin."""
    avisos: list[str] = []
    lineas = []
    for seg in w.get("workoutSegments") or []:
        for p in seg.get("workoutSteps") or []:
            lineas.append(_paso_garmin(p, avisos))
    if not lineas:
        raise ErrorEntreno("el entreno de Garmin no tiene pasos")
    nombre = (w.get("workoutName") or "Entreno de Garmin").strip()
    deporte = ((w.get("sportType") or {}).get("sportTypeKey") or "")
    cab = [f"nombre: {nombre}", f"# Importado de Garmin Connect (id {w.get('workoutId')}, deporte: {deporte})"]
    cab += [f"# Aviso: {a}" for a in avisos]
    texto = "\n".join(cab + lineas) + "\n"
    desde_texto(texto)   # valida que se puede cargar
    return nombre, texto, avisos


def nombre_fichero(nombre: str, ext: str, carpeta: str) -> str:
    """Nombre seguro y que no pise otro fichero."""
    base = "".join(c if c.isalnum() or c in "-_ " else " " for c in nombre)
    base = re.sub(r"[\s_]+", "_", base).strip("_-")[:60] or "entreno"
    ruta = os.path.join(carpeta, base + ext)
    k = 2
    while os.path.exists(ruta):
        ruta = os.path.join(carpeta, f"{base}_{k}{ext}")
        k += 1
    return ruta
