"""Escritura de actividades en formato FIT (el nativo de Garmin), solo con la biblioteca estándar.

Genera: file_id, event de inicio, un record por segundo (potencia, FC, cadencia, velocidad,
distancia), una vuelta (lap) por tramo del entreno, event de fin, session y activity.
Deporte: ciclismo (2), subdeporte: ciclismo en interiores (6).

Números de mensaje y de campo contrastados con el perfil FIT de python-fitparse (SDK 20.8).
Algunos enumerados (tipo de fichero 4, fabricante 255 «development», deporte 2, subdeporte 6,
lap_trigger, intensidad) y la cabecera/CRC salen de la especificación FIT sin haberlos podido
leer literalmente: la prueba de verdad es que Garmin Connect lo importe.
"""
from __future__ import annotations

import struct

FIT_EPOCH = 631065600   # 1989-12-31T00:00:00Z en segundos Unix

# tipos base: (código, formato struct, valor «inválido»)
ENUM = (0x00, "B", 0xFF)
UINT8 = (0x02, "B", 0xFF)
UINT16 = (0x84, "H", 0xFFFF)
UINT32 = (0x86, "I", 0xFFFFFFFF)
UINT32Z = (0x8C, "I", 0x00000000)
SINT32 = (0x85, "i", 0x7FFFFFFF)

_CRC_TABLA = (0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
              0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400)


def crc16(datos: bytes, crc: int = 0) -> int:
    for b in datos:
        t = _CRC_TABLA[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ t ^ _CRC_TABLA[b & 0xF]
        t = _CRC_TABLA[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ t ^ _CRC_TABLA[(b >> 4) & 0xF]
    return crc


# mensajes: nombre -> (nº global, [(nombre_campo, nº_campo, tipo)])
MENSAJES = {
    "file_id": (0, [("type", 0, ENUM), ("manufacturer", 1, UINT16), ("product", 2, UINT16),
                    ("serial_number", 3, UINT32Z), ("time_created", 4, UINT32)]),
    "event": (21, [("timestamp", 253, UINT32), ("event", 0, ENUM), ("event_type", 1, ENUM)]),
    "record": (20, [("timestamp", 253, UINT32), ("position_lat", 0, SINT32), ("position_long", 1, SINT32),
                    ("altitude", 2, UINT16), ("heart_rate", 3, UINT8), ("cadence", 4, UINT8),
                    ("distance", 5, UINT32), ("speed", 6, UINT16), ("power", 7, UINT16)]),
    "lap": (19, [("timestamp", 253, UINT32), ("message_index", 254, UINT16), ("event", 0, ENUM),
                 ("event_type", 1, ENUM), ("start_time", 2, UINT32), ("total_elapsed_time", 7, UINT32),
                 ("total_timer_time", 8, UINT32), ("total_distance", 9, UINT32),
                 ("total_calories", 11, UINT16), ("avg_heart_rate", 15, UINT8), ("max_heart_rate", 16, UINT8),
                 ("avg_cadence", 17, UINT8), ("avg_power", 19, UINT16), ("max_power", 20, UINT16),
                 ("intensity", 23, ENUM), ("lap_trigger", 24, ENUM), ("sport", 25, ENUM),
                 ("normalized_power", 33, UINT16), ("sub_sport", 39, ENUM)]),
    "session": (18, [("timestamp", 253, UINT32), ("message_index", 254, UINT16), ("event", 0, ENUM),
                     ("event_type", 1, ENUM), ("start_time", 2, UINT32), ("sport", 5, ENUM),
                     ("sub_sport", 6, ENUM), ("total_elapsed_time", 7, UINT32),
                     ("total_timer_time", 8, UINT32), ("total_distance", 9, UINT32),
                     ("total_calories", 11, UINT16), ("avg_speed", 14, UINT16), ("max_speed", 15, UINT16),
                     ("avg_heart_rate", 16, UINT8), ("max_heart_rate", 17, UINT8), ("avg_cadence", 18, UINT8),
                     ("max_cadence", 19, UINT8), ("avg_power", 20, UINT16), ("max_power", 21, UINT16),
                     ("first_lap_index", 25, UINT16), ("num_laps", 26, UINT16), ("trigger", 28, ENUM),
                     ("normalized_power", 34, UINT16), ("training_stress_score", 35, UINT16),
                     ("intensity_factor", 36, UINT16), ("threshold_power", 45, UINT16)]),
    "activity": (34, [("timestamp", 253, UINT32), ("total_timer_time", 0, UINT32), ("num_sessions", 1, UINT16),
                      ("type", 2, ENUM), ("event", 3, ENUM), ("event_type", 4, ENUM),
                      ("local_timestamp", 5, UINT32)]),
}
_LOCAL = {nombre: i for i, nombre in enumerate(MENSAJES)}   # tipo local fijo por mensaje

# enumerados
EV_TIMER, EV_SESSION, EV_LAP, EV_ACTIVITY = 0, 8, 9, 26
EVT_START, EVT_STOP, EVT_STOP_ALL = 0, 1, 4
SPORT_CYCLING, SUBSPORT_INDOOR, SUBSPORT_VIRTUAL = 2, 6, 58
INTENSIDAD_ACTIVA, INTENSIDAD_DESCANSO, INTENSIDAD_CALENTAR, INTENSIDAD_ENFRIAR = 0, 1, 2, 3


class EscritorFit:
    def __init__(self):
        self._cuerpo = bytearray()
        self._definidos: set[str] = set()

    def mensaje(self, nombre: str, **valores):
        num_global, campos = MENSAJES[nombre]
        local = _LOCAL[nombre]
        if nombre not in self._definidos:
            cab = struct.pack("<BBBHB", 0x40 | local, 0, 0, num_global, len(campos))
            for _, num, (codigo, fmt, _) in campos:
                cab += struct.pack("<BBB", num, struct.calcsize(fmt), codigo)
            self._cuerpo += cab
            self._definidos.add(nombre)
        datos = bytearray([local])
        for nombre_campo, _, (_, fmt, invalido) in campos:
            v = valores.get(nombre_campo)
            if v is None:
                v = invalido
            else:
                v = int(round(v))
                bits = 8 * struct.calcsize(fmt)
                if fmt.islower():   # con signo
                    v = max(-(1 << (bits - 1)) + 1, min((1 << (bits - 1)) - 1, v))
                else:
                    v = max(0, min(invalido - 1 if invalido else (1 << bits) - 1, v))
            datos += struct.pack("<" + fmt, v)
        self._cuerpo += datos

    def bytes(self) -> bytes:
        cab = struct.pack("<BBHI4s", 14, 0x20, 2080, len(self._cuerpo), b".FIT")
        cab += struct.pack("<H", crc16(cab))
        todo = cab + bytes(self._cuerpo)
        return todo + struct.pack("<H", crc16(todo))


def ts(unix: float) -> int:
    return int(unix) - FIT_EPOCH


def _np(ws: list[float]) -> float | None:
    if len(ws) < 30:
        return None
    acc, medias = sum(ws[:30]), []
    medias.append(acc / 30)
    for i in range(30, len(ws)):
        acc += ws[i] - ws[i - 30]
        medias.append(acc / 30)
    return (sum(x ** 4 for x in medias) / len(medias)) ** 0.25


def _resumen(ms: list[dict]) -> dict:
    ws = [m["w"] for m in ms if m["w"] is not None]
    fcs = [m["fc"] for m in ms if m["fc"]]
    cads = [m["cad"] for m in ms if m["cad"]]
    vels = [m["vel"] for m in ms if m["vel"] is not None]
    d0 = ms[0]["dist"] - (ms[0]["vel"] or 0) / 3.6 if ms else 0
    return {
        "avg_power": sum(ws) / len(ws) if ws else None, "max_power": max(ws) if ws else None,
        "normalized_power": _np(ws),
        "avg_heart_rate": sum(fcs) / len(fcs) if fcs else None, "max_heart_rate": max(fcs) if fcs else None,
        "avg_cadence": sum(cads) / len(cads) if cads else None, "max_cadence": max(cads) if cads else None,
        "avg_speed": sum(vels) / len(vels) / 3.6 * 1000 if vels else None,
        "max_speed": max(vels) / 3.6 * 1000 if vels else None,
        "total_distance": max(0.0, ms[-1]["dist"] - d0) * 100 if ms else 0,
        "total_calories": sum(ws) / 1000 if ws else 0,   # kJ ≈ kcal en bici
    }


def actividad(muestras: list[dict], ftp: float, cortes: list[tuple[int, int]] | None = None,
              intensidades: list[int] | None = None, sub_sport: int | None = None) -> bytes:
    """FIT de una sesión.

    muestras: dicts con ts (unix), w, fc, cad, vel (km/h), dist (m acumulados), una por segundo;
              opcionalmente lat, lon (grados) y alt (m) en las rutas.
    sub_sport: 6 ciclismo en interiores (por defecto) o 58 actividad virtual (rutas).
    cortes: [(inicio, fin)] índices de muestras de cada vuelta (fin excluido); None = una sola vuelta.
    intensidades: intensidad FIT de cada vuelta (0 activa, 1 descanso, 2 calentar, 3 enfriar).
    """
    if not muestras:
        raise ValueError("no hay muestras")
    cortes = cortes or [(0, len(muestras))]
    f = EscritorFit()
    t0, t_fin = muestras[0]["ts"], muestras[-1]["ts"]
    f.mensaje("file_id", type=4, manufacturer=255, product=1, serial_number=int(t0) & 0xFFFFFFFF,
              time_created=ts(t0))
    f.mensaje("event", timestamp=ts(t0), event=EV_TIMER, event_type=EVT_START)
    for m in muestras:
        semi = 2 ** 31 / 180
        f.mensaje("record", timestamp=ts(m["ts"]), heart_rate=m["fc"] or None, cadence=m["cad"],
                  position_lat=m["lat"] * semi if m.get("lat") is not None else None,
                  position_long=m["lon"] * semi if m.get("lon") is not None else None,
                  altitude=(m["alt"] + 500) * 5 if m.get("alt") is not None else None,
                  power=m["w"], speed=None if m["vel"] is None else m["vel"] / 3.6 * 1000,
                  distance=m["dist"] * 100)
    for k, (a, b) in enumerate(cortes):
        tramo = muestras[a:b]
        if not tramo:
            continue
        r = _resumen(tramo)
        dur = (tramo[-1]["ts"] - tramo[0]["ts"] + 1) * 1000
        f.mensaje("lap", timestamp=ts(tramo[-1]["ts"]), message_index=k, event=EV_LAP, event_type=EVT_STOP,
                  start_time=ts(tramo[0]["ts"]), total_elapsed_time=dur, total_timer_time=len(tramo) * 1000,
                  total_distance=r["total_distance"], total_calories=r["total_calories"],
                  avg_heart_rate=r["avg_heart_rate"], max_heart_rate=r["max_heart_rate"],
                  avg_cadence=r["avg_cadence"], avg_power=r["avg_power"], max_power=r["max_power"],
                  normalized_power=r["normalized_power"],
                  intensity=(intensidades[k] if intensidades and k < len(intensidades) else INTENSIDAD_ACTIVA),
                  lap_trigger=0 if len(cortes) == 1 else 1, sport=SPORT_CYCLING, sub_sport=sub_sport or SUBSPORT_INDOOR)
    f.mensaje("event", timestamp=ts(t_fin), event=EV_TIMER, event_type=EVT_STOP_ALL)
    r = _resumen(muestras)
    np_ = r["normalized_power"]
    if_ = np_ / ftp if np_ and ftp else None
    tss = len([m for m in muestras if m["w"] is not None]) * np_ * if_ / (ftp * 36) if if_ else None
    f.mensaje("session", timestamp=ts(t_fin), message_index=0, event=EV_SESSION, event_type=EVT_STOP,
              start_time=ts(t0), sport=SPORT_CYCLING, sub_sport=sub_sport or SUBSPORT_INDOOR,
              total_elapsed_time=(t_fin - t0 + 1) * 1000, total_timer_time=len(muestras) * 1000,
              total_distance=r["total_distance"], total_calories=r["total_calories"],
              avg_speed=r["avg_speed"], max_speed=r["max_speed"],
              avg_heart_rate=r["avg_heart_rate"], max_heart_rate=r["max_heart_rate"],
              avg_cadence=r["avg_cadence"], max_cadence=r["max_cadence"],
              avg_power=r["avg_power"], max_power=r["max_power"], first_lap_index=0,
              num_laps=len([c for c in cortes if c[1] > c[0]]), trigger=0, normalized_power=np_,
              training_stress_score=tss * 10 if tss else None,
              intensity_factor=if_ * 1000 if if_ else None, threshold_power=ftp)
    import time as _t
    desfase = _t.localtime(t_fin).tm_gmtoff
    f.mensaje("activity", timestamp=ts(t_fin), total_timer_time=len(muestras) * 1000, num_sessions=1,
              type=0, event=EV_ACTIVITY, event_type=EVT_STOP, local_timestamp=ts(t_fin) + desfase)
    return f.bytes()


# --- lector mínimo (para las pruebas: comprueba cabecera, CRC y estructura) --------------
def leer(datos: bytes) -> list[tuple[int, dict[int, int]]]:
    """Devuelve [(nº global, {nº campo: valor})]. Lanza ValueError si el fichero no es válido."""
    if len(datos) < 16:
        raise ValueError("demasiado corto")
    tam_cab, _, _, tam_datos, marca = struct.unpack("<BBHI4s", datos[:12])
    if marca != b".FIT" or tam_cab != 14:
        raise ValueError("cabecera no válida")
    if crc16(datos[:12]) != struct.unpack("<H", datos[12:14])[0]:
        raise ValueError("CRC de cabecera incorrecto")
    if len(datos) != 14 + tam_datos + 2:
        raise ValueError("tamaño incorrecto")
    if crc16(datos[:-2]) != struct.unpack("<H", datos[-2:])[0]:
        raise ValueError("CRC de fichero incorrecto")
    pos, fin, defs, salida = 14, 14 + tam_datos, {}, []
    while pos < fin:
        cab = datos[pos]
        pos += 1
        local = cab & 0x0F
        if cab & 0x40:
            _, arq, num, n = struct.unpack("<BBHB", datos[pos:pos + 5])
            pos += 5
            campos = []
            for _ in range(n):
                campos.append(tuple(datos[pos:pos + 3]))
                pos += 3
            defs[local] = (num, campos)
        else:
            num, campos = defs[local]
            valores = {}
            for fnum, tam, base in campos:
                fmt = "i" if base == 0x85 else {1: "B", 2: "H", 4: "I"}[tam]
                valores[fnum] = struct.unpack("<" + fmt, datos[pos:pos + tam])[0]
                pos += tam
            salida.append((num, valores))
    return salida
