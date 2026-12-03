"""Lógica de control sin hardware (probable con pruebas): protección de cadencia y ERG por FC."""
from __future__ import annotations


def _limitar(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


class ControlFC:
    """ERG por pulsaciones: ajusta los vatios para mantener la FC dentro de un rango.

    La FC tarda 30-60 s en responder a un cambio de potencia, así que se corrige poco y despacio:
    cada PERIODO segundos, como mucho PASO_MAX vatios (el doble si la FC se pasa mucho por arriba).
    Los vatios se mantienen entre el 35 % y el 105 % del FTP por seguridad.
    """
    PERIODO, GANANCIA, PASO_MAX = 5.0, 0.6, 6.0
    MIN_FTP, MAX_FTP = 0.35, 1.05

    def __init__(self):
        self.vatios: float | None = None
        self._rango = None
        self._t = None

    def reiniciar(self):
        self.vatios, self._rango, self._t = None, None, None

    def objetivo(self, rango: tuple[int, int], fc: float | None, ahora: float, ftp: float,
                 potencia_actual: float | None = None) -> tuple[float, str | None]:
        lo, hi = rango
        if self._rango != tuple(rango) or self.vatios is None:
            base = self.vatios if self.vatios is not None else (potencia_actual or 0.6 * ftp)
            self.vatios = _limitar(base, self.MIN_FTP * ftp, self.MAX_FTP * ftp)
            self._rango, self._t = tuple(rango), ahora
        if not fc:
            return self.vatios, "Sin señal de FC: mantengo los vatios"
        if ahora - self._t >= self.PERIODO:
            self._t = ahora
            medio = (lo + hi) / 2
            error = medio - fc if (fc < lo or fc > hi) else (medio - fc) * 0.3
            tope = self.PASO_MAX * (2 if fc > hi + 10 else 1)
            self.vatios = _limitar(self.vatios + _limitar(error * self.GANANCIA, -tope, tope),
                                   self.MIN_FTP * ftp, self.MAX_FTP * ftp)
        return self.vatios, None


class ArranqueSuave:
    """Arranque suave del ERG para que la rueda no patine en un rodillo de rueda.

    Si te paras (cadencia < PARADO durante 1 s), el objetivo baja a INICIO × objetivo. Al volver a
    pedalear, o al empezar/reanudar un entreno, sube en rampa hasta el objetivo en `segundos`.
    """
    PARADO, INICIO = 15, 0.3

    def __init__(self):
        self.estado = "normal"          # normal | parado | rampa
        self._t_parado = None
        self._t = None

    def arrancar(self, ahora: float):
        self.estado, self._t = "rampa", ahora

    def aplicar(self, objetivo: float | None, cadencia: float | None, ahora: float,
                segundos: float = 5) -> tuple[float | None, str | None]:
        if objetivo is None or not segundos or segundos <= 0:
            self.estado = "normal"
            return objetivo, None
        cad = cadencia or 0
        if cad < self.PARADO:
            if self._t_parado is None:
                self._t_parado = ahora
            if ahora - self._t_parado >= 1.0:
                self.estado = "parado"
        else:
            self._t_parado = None
        if self.estado == "parado":
            if cad >= self.PARADO:
                self.arrancar(ahora)
            else:
                return objetivo * self.INICIO, "Parado: rodillo suave hasta que vuelvas a pedalear"
        if self.estado == "rampa":
            x = (ahora - self._t) / segundos
            if x >= 1:
                self.estado = "normal"
                return objetivo, None
            return objetivo * (self.INICIO + (1 - self.INICIO) * x), f"Arranque suave: subiendo a {round(objetivo)} W"
        return objetivo, None


class ProteccionCadencia:
    """Evita la «espiral de la muerte» del ERG: con cadencia baja, el rodillo frena cada vez más.

    Si en ERG la cadencia cae por debajo de BAJA durante ESPERA segundos, el objetivo baja a la
    mitad; al volver a RECUPERADA o más, sube en rampa hasta el original en RAMPA segundos.
    """
    BAJA, RECUPERADA, ESPERA, RAMPA, FACTOR = 50, 70, 2.0, 10.0, 0.5

    def __init__(self):
        self.reiniciar()

    def reiniciar(self):
        self.estado = "normal"          # normal | protegiendo | rampa
        self._t_baja = None
        self._t_rampa = None

    def aplicar(self, objetivo: float | None, cadencia: float | None, ahora: float,
                activa: bool = True) -> tuple[float | None, str | None]:
        """(vatios a mandar al rodillo, aviso o None)."""
        if not activa or objetivo is None:
            self.reiniciar()
            return objetivo, None
        cad = cadencia or 0
        bajo = objetivo * self.FACTOR
        if self.estado == "normal":
            if cad < self.BAJA:
                if self._t_baja is None:
                    self._t_baja = ahora
                elif ahora - self._t_baja >= self.ESPERA:
                    self.estado = "protegiendo"
            else:
                self._t_baja = None
        if self.estado == "protegiendo":
            if cad >= self.RECUPERADA:
                self.estado, self._t_rampa = "rampa", ahora
            else:
                return bajo, (f"Cadencia baja: suelto el rodillo a {round(bajo)} W. "
                              f"Sube de {self.RECUPERADA} rpm y vuelvo al objetivo poco a poco.")
        if self.estado == "rampa":
            if cad < self.BAJA:
                self.estado = "protegiendo"
                return bajo, "Cadencia baja otra vez: mantengo el rodillo suelto."
            x = (ahora - self._t_rampa) / self.RAMPA
            if x >= 1:
                self.reiniciar()
                return objetivo, None
            return bajo + (objetivo - bajo) * x, "Recuperando el objetivo poco a poco…"
        return objetivo, None
