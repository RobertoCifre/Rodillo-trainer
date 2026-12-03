"""Stick ANT simulado para el modo --demo y para las pruebas.

Imita al stick a nivel de bytes: entiende los comandos ANT que le manda ant.Nodo y emite los
mensajes que mandarían un rodillo FE-C y una banda de pecho (páginas 16, 25, 54, 71, 80, 81 y
del pulsómetro), con la misma codificación que usan los aparatos reales. Así la demo pasa por
el mismo parser y los mismos decodificadores que el hardware de verdad.
"""
from __future__ import annotations

import math
import random
import threading
import time
from collections import deque

from ant import (EV_CHANNEL_CLOSED, EV_TX_COMPLETED, MSG_ACK, MSG_ASSIGN, MSG_BROADCAST,
                 MSG_CHANNEL_ID, MSG_CLOSE, MSG_EVENT, MSG_LIB_CONFIG, MSG_NETWORK_KEY,
                 MSG_OPEN, MSG_PERIOD, MSG_REQUEST, MSG_RESET, MSG_RF_FREQ,
                 MSG_SEARCH_TIMEOUT, MSG_STARTUP, Parser, trama)

NUM_RODILLO = 4242
NUM_PULSOMETRO = 1717


class StickSimulado:
    def __init__(self, ftp: float = 220, con_rodillo: bool = True, con_fc: bool = True,
                 semilla: int | None = None):
        self.ftp = ftp
        self.con_rodillo = con_rodillo
        self.con_fc = con_fc
        self._rnd = random.Random(semilla)
        self._parser = Parser()
        self._salida = bytearray()
        self._cond = threading.Condition()
        self._canales: dict[int, dict] = {}
        self._ext = False
        self._pedidas: deque = deque()
        self._ack_pend: set[int] = set()
        self._parar = threading.Event()
        # «física» del ciclista y del rodillo
        self.modo, self.objetivo, self.res, self.pend = "res", 0.0, 0.0, 0.0
        self.potencia, self.cadencia, self.fc = 0.0, 0.0, 62.0
        self.peso = None
        self._evento, self._acum, self._n, self._toggle = 0, 0, 0, 0
        self._ultimo_cmd, self._seq = 0xFF, 0xFF
        self._t0 = time.monotonic()
        self._hilo = threading.Thread(target=self._bucle, daemon=True, name="stick-sim")
        self._hilo.start()

    # --- interfaz de transporte (igual que PuertoSerie) ------------------------------
    def write(self, datos: bytes):
        for msg_id, p in self._parser.feed(bytes(datos)):
            self._comando(msg_id, p)

    def read(self, espera: float) -> bytes:
        with self._cond:
            if not self._salida:
                self._cond.wait(espera)
            d = bytes(self._salida)
            self._salida.clear()
            return d

    def close(self):
        self._parar.set()

    # --- lado «stick» --------------------------------------------------------------
    def _emitir(self, msg_id: int, datos):
        with self._cond:
            self._salida += trama(msg_id, datos)
            self._cond.notify()

    def _ok(self, ch: int, msg_id: int):
        self._emitir(MSG_EVENT, [ch, msg_id, 0x00])

    def _comando(self, msg_id: int, p: bytes):
        if msg_id == MSG_RESET:
            self._canales.clear()
            self._emitir(MSG_STARTUP, [0x20])
        elif msg_id == MSG_NETWORK_KEY:
            self._ok(p[0], msg_id)
        elif msg_id == MSG_LIB_CONFIG:
            self._ext = bool(p[1] & 0x80)
            self._ok(0, msg_id)
        elif msg_id == MSG_ASSIGN:
            self._canales[p[0]] = {"tipo": 0, "abierto": False, "t": 0.0}
            self._ok(p[0], msg_id)
        elif msg_id == MSG_CHANNEL_ID:
            self._canales.setdefault(p[0], {"abierto": False, "t": 0.0})["tipo"] = p[3]
            self._ok(p[0], msg_id)
        elif msg_id in (MSG_PERIOD, MSG_RF_FREQ, MSG_SEARCH_TIMEOUT):
            self._ok(p[0], msg_id)
        elif msg_id == MSG_OPEN:
            c = self._canales.get(p[0])
            if c is not None:
                c["abierto"], c["t"] = True, time.monotonic()
            self._ok(p[0], msg_id)
        elif msg_id == MSG_CLOSE:
            self._ok(p[0], msg_id)
            c = self._canales.get(p[0])
            if c is not None:
                c["abierto"] = False
            self._emitir(MSG_EVENT, [p[0], 0x01, EV_CHANNEL_CLOSED])
        elif msg_id == MSG_REQUEST and len(p) >= 2 and p[1] == MSG_CHANNEL_ID:
            disp = self._disp(self._canales.get(p[0], {}).get("tipo", 0))
            if disp:
                num, tipo = disp
                self._emitir(MSG_CHANNEL_ID, [p[0], num & 0xFF, num >> 8, tipo, 0x05])
        elif msg_id == MSG_ACK and len(p) >= 9:
            self._ack(p[0], p[1:9])

    def _disp(self, tipo: int):
        """Qué aparato «contesta» en un canal de ese tipo (0 = comodín)."""
        if tipo == 17 and self.con_rodillo:
            return NUM_RODILLO, 17
        if tipo in (120, 0) and self.con_fc:
            return NUM_PULSOMETRO, 120
        return None

    def _ack(self, ch: int, d: bytes):
        pag = d[0]
        if pag == 0x31:
            self.modo, self.objetivo = "erg", (d[6] | (d[7] << 8)) / 4
        elif pag == 0x30:
            self.modo, self.res = "res", d[7] / 2
        elif pag == 0x33:
            self.modo, self.pend = "pend", (d[5] | (d[6] << 8)) / 100 - 200
        elif pag == 0x37:
            self.peso = (d[1] | (d[2] << 8)) / 100
        elif pag == 0x46:
            for _ in range(max(1, d[5] & 0x7F)):
                self._pedidas.append(d[6])
        if pag in (0x30, 0x31, 0x33, 0x37):
            self._ultimo_cmd = pag
            self._seq = (self._seq + 1) & 0xFF
        self._ack_pend.add(ch)

    # --- bucle de emisión a ~4 Hz ---------------------------------------------------
    def _fisica(self, dt: float):
        r = self._rnd
        t = time.monotonic() - self._t0
        if self.modo == "erg":
            eq = self.objetivo
        elif self.modo == "pend":
            eq = max(60.0, 135 + self.pend * 26)
        else:
            eq = 45 + self.res * 2.2
        eq += 8 * math.sin(t / 7)  # el ciclista no es una máquina
        self.potencia += (eq - self.potencia) * min(1.0, dt / 1.6) + r.gauss(0, 3)
        self.potencia = max(0.0, self.potencia)
        self.cadencia += (90 - self.cadencia) * min(1.0, dt / 4) + r.gauss(0, 0.8)
        fc_eq = 60 + 112 * max(0.0, self.potencia / self.ftp) ** 0.85
        self.fc += (min(fc_eq, 192) - self.fc) * min(1.0, dt / 25)

    def _pagina_fec(self) -> list[int]:
        if self._pedidas:
            pag = self._pedidas.popleft()
            if pag == 0x36:   # capacidades: básica + potencia + simulación, 1000 N
                return [0x36, 0xFF, 0xFF, 0xFF, 0xFF, 0xE8, 0x03, 0x07]
            if pag == 0x47:
                raw = int(self.objetivo * 4)
                return [0x47, self._ultimo_cmd, self._seq, 0x00, 0xFF, 0xFF, raw & 0xFF, raw >> 8]
        self._n += 1
        n = self._n % 66
        if n == 64:
            return [0x50, 0xFF, 0xFF, 0x01, 0xFF, 0x00, 0x01, 0x00]       # fabricante 255
        if n == 65:
            return [0x51, 0xFF, 0xFF, 0x20, 0x39, 0x30, 0x00, 0x00]       # sw 3.2, serie 12345
        if n % 2 == 0:
            vel = int(min(65.0, (max(self.potencia, 1) / 0.19) ** (1 / 3) * 3.6) / 0.0036)
            seg = int((time.monotonic() - self._t0) * 4) & 0xFF
            return [0x10, 25, seg, 0x00, vel & 0xFF, vel >> 8, 0xFF, 0x30 | 0x04]
        pot = int(round(self.potencia))
        self._evento = (self._evento + 1) & 0xFF
        self._acum = (self._acum + pot) & 0xFFFF
        limite = 1 if self.modo == "erg" and self.cadencia < 50 else 0
        return [0x19, self._evento, int(self.cadencia) & 0xFF, self._acum & 0xFF, self._acum >> 8,
                pot & 0xFF, (pot >> 8) & 0x0F, 0x30 | limite]

    def _pagina_fc(self) -> list[int]:
        self._toggle ^= 0x80
        latido = int((time.monotonic() - self._t0) * 1024) & 0xFFFF
        return [0x04 | self._toggle, 0xFF, 0x00, 0x00, latido & 0xFF, latido >> 8,
                int(time.monotonic() - self._t0) & 0xFF, int(round(self.fc))]

    def _bucle(self):
        ultimo = time.monotonic()
        while not self._parar.wait(0.25):
            ahora = time.monotonic()
            self._fisica(ahora - ultimo)
            ultimo = ahora
            for ch, c in list(self._canales.items()):
                if not c.get("abierto") or ahora - c["t"] < 0.8:
                    continue
                disp = self._disp(c.get("tipo", 0))
                if not disp:
                    continue
                num, tipo = disp
                datos = self._pagina_fec() if tipo == 17 else self._pagina_fc()
                ext = [0x80, num & 0xFF, num >> 8, tipo, 0x05] if self._ext else []
                self._emitir(MSG_BROADCAST, [ch, *datos, *ext])
                if ch in self._ack_pend:
                    self._ack_pend.discard(ch)
                    self._emitir(MSG_EVENT, [ch, 0x01, EV_TX_COMPLETED])
