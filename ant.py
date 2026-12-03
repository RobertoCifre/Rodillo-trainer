"""Driver ANT/ANT+ mínimo, solo con la biblioteca estándar de Python.

El stick USB ANT+ de Garmin/Dynastream (0fcf:1008 «USB2», 0fcf:1009 «USB-m») se usa de dos formas:
- Linux: aparece como /dev/ttyUSB* gracias al driver del kernel ``usb_serial_simple``; basta con leer y
  escribir bytes en ese puerto (grupo ``dialout``). Solo biblioteca estándar. ``PuertoSerie``.
- Windows, Mac (y Linux si se pide o no hay ttyUSB): USB directo con pyusb + libusb (``PuertoUSB``,
  como el USBDriver de openant). Necesita ``pip install pyusb libusb-package``; en Windows además el
  driver WinUSB en el stick (con Zadig).

Constantes contrastadas con openant (github.com/Tigge/openant): clave de red ANT+, periodos,
RF 57, ids de mensaje, páginas FE-C 16/25/48/49/70/71, pulsómetro y medidor de potencia.
Las páginas FE-C 51 (pendiente), 54 (capacidades) y 55 (datos del ciclista) están escritas
según la especificación ANT+ FE-C y NO se han probado con un rodillo real.
"""
from __future__ import annotations

import glob
import logging
import os
import queue
import sys
import threading
import time
from collections import deque

log = logging.getLogger("ant")

ANTPLUS_KEY = (0xB9, 0xA5, 0x21, 0xFB, 0xBD, 0x72, 0xC3, 0x45)
SYNC = 0xA4
RF_ANTPLUS = 57  # 2457 MHz

# Identificadores de mensaje ANT
MSG_EVENT = 0x40          # respuesta a comando o evento de canal
MSG_UNASSIGN = 0x41
MSG_ASSIGN = 0x42
MSG_PERIOD = 0x43
MSG_SEARCH_TIMEOUT = 0x44
MSG_RF_FREQ = 0x45
MSG_NETWORK_KEY = 0x46
MSG_RESET = 0x4A
MSG_OPEN = 0x4B
MSG_CLOSE = 0x4C
MSG_REQUEST = 0x4D
MSG_BROADCAST = 0x4E
MSG_ACK = 0x4F
MSG_BURST = 0x50
MSG_CHANNEL_ID = 0x51
MSG_LIB_CONFIG = 0x6E
MSG_STARTUP = 0x6F

# Códigos de evento de canal (MSG_EVENT con id de mensaje 0x01)
EV_RX_SEARCH_TIMEOUT = 0x01
EV_RX_FAIL = 0x02
EV_TX_COMPLETED = 0x05
EV_TX_FAILED = 0x06
EV_CHANNEL_CLOSED = 0x07
EV_RX_FAIL_GO_TO_SEARCH = 0x08

TIPOS = {
    17: "rodillo FE-C",
    11: "medidor de potencia",
    120: "pulsómetro",
    121: "sensor velocidad/cadencia",
    122: "sensor de cadencia",
    123: "sensor de velocidad",
}

# Perfiles ANT+: tipo de dispositivo -> periodo de canal (1/32768 s)
PERIODO_FEC = 8192
PERIODO_POTENCIA = 8182
PERIODO_FC = 8070


def trama(msg_id: int, datos) -> bytes:
    """Construye un mensaje ANT: A4 | longitud | id | datos | checksum (XOR de todo)."""
    cuerpo = bytes([SYNC, len(datos), msg_id]) + bytes(datos)
    ck = 0
    for b in cuerpo:
        ck ^= b
    return cuerpo + bytes([ck])


class Parser:
    """Trocea el flujo de bytes del stick en mensajes (id, datos). Se resincroniza solo."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, datos: bytes) -> list[tuple[int, bytes]]:
        self.buf += datos
        salida = []
        while True:
            i = self.buf.find(SYNC)
            if i < 0:
                self.buf.clear()
                break
            if i:
                del self.buf[:i]
            if len(self.buf) < 4:
                break
            n = self.buf[1]
            if n > 40:  # ningún mensaje ANT es tan largo: basura, saltar este A4
                del self.buf[0]
                continue
            total = n + 4
            if len(self.buf) < total:
                break
            ck = 0
            for b in self.buf[:total - 1]:
                ck ^= b
            if ck != self.buf[total - 1]:
                del self.buf[0]
                continue
            salida.append((self.buf[2], bytes(self.buf[3:total - 1])))
            del self.buf[:total]
        return salida


def buscar_puerto() -> str | None:
    """Devuelve /dev/ttyUSBx del stick ANT (vendor 0fcf) o None."""
    for tty in sorted(glob.glob("/sys/class/tty/ttyUSB*")) + sorted(glob.glob("/sys/class/tty/ttyACM*")):
        d = os.path.realpath(os.path.join(tty, "device"))
        for _ in range(6):
            f = os.path.join(d, "idVendor")
            if os.path.exists(f):
                try:
                    with open(f) as fh:
                        if fh.read().strip().lower() == "0fcf":
                            return "/dev/" + os.path.basename(tty)
                except OSError:
                    pass
                break
            d = os.path.dirname(d)
    return None


class PuertoSerie:
    """Acceso en crudo a /dev/ttyUSBx con termios (sin pyserial)."""

    def __init__(self, ruta: str):
        import termios          # solo Linux/Mac: aquí dentro para que el módulo cargue también en Windows
        self.ruta = ruta
        self.fd = os.open(ruta, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0                                                  # iflag
        attrs[1] = 0                                                  # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL       # cflag
        attrs[3] = 0                                                  # lflag
        attrs[4] = attrs[5] = termios.B115200
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def write(self, datos: bytes):
        import select
        vista = memoryview(bytes(datos))
        while vista:
            try:
                n = os.write(self.fd, vista)
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)
                continue
            vista = vista[n:]

    def read(self, espera: float) -> bytes:
        import select
        r, _, _ = select.select([self.fd], [], [], espera)
        if not r:
            return b""
        try:
            datos = os.read(self.fd, 512)
        except BlockingIOError:
            return b""
        if not datos:  # «listo para leer» pero vacío: el dispositivo ha desaparecido
            raise OSError("el stick ya no responde (¿desenchufado?)")
        return datos

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


USB_VENDOR = 0x0FCF
USB_PRODUCTOS = (0x1009, 0x1008)          # USB-m (el pequeño) y USB2, como openant


class ErrorUSB(OSError):
    """Falta pyusb/libusb, no hay permiso o el sistema no deja abrir el stick."""


def _backend_usb():
    """Backend libusb para pyusb: el de `libusb-package` si está (trae libusb para Windows/Mac), si no el del sistema."""
    try:
        import usb.core  # noqa: F401
    except ImportError as e:
        raise ErrorUSB("Falta pyusb para hablar con el stick por USB: pip install pyusb libusb-package") from e
    try:
        import libusb_package
        b = libusb_package.get_libusb1_backend()
        if b is not None:
            return b
    except ImportError:
        pass
    import usb.backend.libusb1
    b = usb.backend.libusb1.get_backend()
    if b is None:
        raise ErrorUSB("pyusb no encuentra la librería libusb: pip install libusb-package")
    return b


def buscar_usb():
    """El stick ANT por USB (pyusb) o None. Lanza ErrorUSB si falta pyusb o libusb."""
    backend = _backend_usb()
    import usb.core
    for prod in USB_PRODUCTOS:
        dev = usb.core.find(idVendor=USB_VENDOR, idProduct=prod, backend=backend)
        if dev is not None:
            return dev
    return None


def _errno_usb(e) -> int | None:
    return getattr(e, "errno", None)


class PuertoUSB:
    """El stick ANT hablando USB directo con pyusb (Linux, Windows y Mac). Mismo contrato que PuertoSerie."""

    def __init__(self, dev=None):
        self.dev = dev if dev is not None else buscar_usb()
        import usb.core
        import usb.util
        self._usb = usb
        if self.dev is None:
            raise ErrorUSB("no encuentro el stick ANT+ por USB (vendor 0fcf)")
        try:
            try:                                   # Linux: soltar usb_serial_simple, que lo tiene cogido
                if self.dev.is_kernel_driver_active(0):
                    self.dev.detach_kernel_driver(0)
            except (NotImplementedError, usb.core.USBError):
                pass
            self.dev.set_configuration()
            try:
                usb.util.claim_interface(self.dev, 0)
            except (NotImplementedError, usb.core.USBError):
                pass
            intf = self.dev.get_active_configuration()[(0, 0)]
            dirn = usb.util.endpoint_direction
            self.ep_out = usb.util.find_descriptor(intf, custom_match=lambda e: dirn(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
            self.ep_in = usb.util.find_descriptor(intf, custom_match=lambda e: dirn(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
        except usb.core.USBError as e:
            if _errno_usb(e) in (13, 1) or getattr(e, "backend_error_code", None) == -3:
                raise PermissionError(f"sin permiso para abrir el stick por USB ({e})") from e
            raise ErrorUSB(f"no puedo abrir el stick por USB: {e}") from e
        except NotImplementedError as e:          # libusb NOT_SUPPORTED: en Windows, el stick sin driver WinUSB
            raise ErrorUSB(f"el sistema no deja usar el stick por USB ({e})") from e
        if self.ep_out is None or self.ep_in is None:
            raise ErrorUSB("el stick no tiene los endpoints esperados")
        self.tam = max(64, getattr(self.ep_in, "wMaxPacketSize", 64) or 64)
        self.ruta = f"USB {self.dev.idVendor:04x}:{self.dev.idProduct:04x}"
        if sys.platform == "win32":
            time.sleep(1.0)                         # openant espera tras abrirlo en Windows

    def write(self, datos: bytes):
        try:
            self.ep_out.write(bytes(datos), timeout=1000)
        except self._usb.core.USBError as e:
            raise OSError(f"el stick ya no responde (¿desenchufado?): {e}") from e

    def read(self, espera: float) -> bytes:
        ms = max(1, int(espera * 1000))           # 0 en libusb = esperar para siempre
        try:
            return bytes(self.ep_in.read(self.tam, timeout=ms))
        except self._usb.core.USBError as e:
            t = getattr(self._usb.core, "USBTimeoutError", None)     # existe desde pyusb 1.2
            if (t and isinstance(e, t)) or _errno_usb(e) in (110, 60, 116) or getattr(e, "backend_error_code", None) == -7:
                return b""                        # timeout en versiones viejas de pyusb / otros sistemas
            raise OSError(f"el stick ya no responde (¿desenchufado?): {e}") from e

    def close(self):
        try:
            self._usb.util.dispose_resources(self.dev)
        except Exception:
            pass
        try:
            self.dev.attach_kernel_driver(0)
        except Exception:
            pass


class Canal:
    """Canal ANT esclavo (recepción bidireccional) emparejado por tipo de dispositivo."""

    def __init__(self, nodo: "Nodo", num: int, nombre: str, tipo: int, periodo: int,
                 num_disp: int = 0, tipo_trans: int = 0):
        self.nodo = nodo
        self.num = num
        self.nombre = nombre
        self.tipo = tipo
        self.periodo = periodo
        self.num_disp = num_disp
        self.tipo_trans = tipo_trans
        self.estado = "cerrado"          # cerrado | buscando | conectado | error
        self.disp: tuple[int, int, int] | None = None  # (número, tipo, transmisión)
        self.ultimo_rx = 0.0
        self.paginas: set[int] = set()
        self.on_pagina = None            # callback(datos8)
        self.on_conectado = None         # callback()
        self.on_disp = None              # callback(num, tipo, trans)
        self.parar = False
        self.acks_ok = 0
        self.acks_fallidos = 0
        self._lock = threading.Lock()
        self._cola: deque = deque()      # [(datos, clave)]
        self._vuelo = None               # [datos, clave, reintentos, t]

    # --- configuración -------------------------------------------------------------
    def abrir(self):
        n, k = self.nodo, self.num
        n.cmd(MSG_ASSIGN, [k, 0x00, 0x00])  # esclavo bidireccional, red 0
        n.cmd(MSG_CHANNEL_ID, [k, self.num_disp & 0xFF, (self.num_disp >> 8) & 0xFF,
                               self.tipo, self.tipo_trans])
        n.cmd(MSG_PERIOD, [k, self.periodo & 0xFF, (self.periodo >> 8) & 0xFF])
        n.cmd(MSG_RF_FREQ, [k, RF_ANTPLUS])
        n.cmd(MSG_SEARCH_TIMEOUT, [k, 0xFF])  # búsqueda sin límite
        self._abrir_solo()

    def _abrir_solo(self):
        r = self.nodo.cmd(MSG_OPEN, [self.num])
        if r == 0:
            if self.estado != "conectado":  # pueden llegar datos antes que la respuesta
                self.estado = "buscando"
        else:
            self.estado = "error"
        if r != 0:
            log.error("%s: el stick no abre el canal (respuesta %r)", self.nombre, r)

    # --- envío de datos con acuse (comandos al rodillo) -----------------------------
    def enviar_ack(self, datos, clave: str | None = None):
        """Encola un mensaje con acuse. Un mensaje nuevo con la misma clave sustituye
        al que aún no se haya enviado (p.ej. sólo importa el último objetivo de potencia)."""
        with self._lock:
            if clave:
                self._cola = deque(x for x in self._cola if x[1] != clave)
            self._cola.append((bytes(datos), clave))
        self._bombear()

    def _bombear(self):
        with self._lock:
            if self._vuelo or not self._cola or self.estado != "conectado":
                return
            datos, clave = self._cola.popleft()
            self._vuelo = [datos, clave, 0, time.monotonic()]
        self.nodo.enviar(MSG_ACK, [self.num, *datos])

    def _fallo_ack(self):
        reenviar = None
        with self._lock:
            v = self._vuelo
            if not v:
                return
            self.acks_fallidos += 1
            hay_nuevo = v[1] is not None and any(x[1] == v[1] for x in self._cola)
            if hay_nuevo or v[2] >= 3:
                self._vuelo = None
            else:
                v[2] += 1
                v[3] = time.monotonic()
                reenviar = v[0]
        if reenviar is not None:
            self.nodo.enviar(MSG_ACK, [self.num, *reenviar])
        else:
            self._bombear()

    # --- llamados desde el hilo lector del nodo --------------------------------------
    def _rx(self, datos: bytes, ext: bytes):
        nuevo = self.estado != "conectado"
        self.estado = "conectado"
        self.ultimo_rx = time.monotonic()
        self.paginas.add(datos[0] & 0x7F)
        if len(ext) >= 5 and ext[0] & 0x80:
            self._set_disp(ext[1] | (ext[2] << 8), ext[3], ext[4])
        elif self.disp is None and nuevo:
            self.nodo.enviar(MSG_REQUEST, [self.num, MSG_CHANNEL_ID])
        if nuevo:
            log.info("%s: recibiendo datos", self.nombre)
            if self.on_conectado:
                self.on_conectado()
        if self.on_pagina:
            self.on_pagina(datos)
        self._bombear()

    def _set_disp(self, num: int, tipo: int, trans: int):
        nuevo = (num, tipo & 0x7F, trans)
        if nuevo != self.disp:
            self.disp = nuevo
            log.info("%s: emparejado con dispositivo nº %d (tipo %d, transmisión 0x%02X)",
                     self.nombre, num, tipo & 0x7F, trans)
            if self.on_disp:
                self.on_disp(*nuevo)

    def _evento(self, codigo: int):
        if codigo == EV_TX_COMPLETED:
            with self._lock:
                if self._vuelo:
                    self.acks_ok += 1
                self._vuelo = None
            self._bombear()
        elif codigo == EV_TX_FAILED:
            self._fallo_ack()
        elif codigo == EV_RX_FAIL_GO_TO_SEARCH:
            if self.estado == "conectado":
                log.warning("%s: señal perdida, buscando de nuevo", self.nombre)
            self.estado = "buscando"
        elif codigo == EV_CHANNEL_CLOSED:
            self.estado = "cerrado"
            if not self.parar:
                threading.Thread(target=self._reabrir, daemon=True).start()

    def _reabrir(self):
        time.sleep(1.0)
        if not self.parar:
            log.info("%s: reabriendo canal", self.nombre)
            self._abrir_solo()

    def _vigilar(self, ahora: float):
        with self._lock:
            atascado = self._vuelo and ahora - self._vuelo[3] > 3.0
            if atascado:
                self._vuelo = None
        if atascado:
            self._bombear()
        if self.estado == "conectado" and ahora - self.ultimo_rx > 5.0:
            self.estado = "buscando"


class Nodo:
    """El stick ANT: hilo lector, comandos con respuesta y reparto de mensajes a canales."""

    def __init__(self, transporte):
        self.t = transporte
        self.parser = Parser()
        self.canales: dict[int, Canal] = {}
        self.ext_ok = False
        self.error: str | None = None
        self._lock_tx = threading.Lock()
        self._lock_cmd = threading.Lock()
        self._resp: queue.Queue = queue.Queue()
        self._arranque = threading.Event()
        self._parar = threading.Event()
        self._hilo = threading.Thread(target=self._bucle, daemon=True, name="ant-rx")

    def iniciar(self):
        self._hilo.start()
        self.enviar(MSG_RESET, [0])
        if not self._arranque.wait(2.0):
            log.warning("el stick no envió el mensaje de arranque tras el reset; sigo igualmente")
        time.sleep(0.3)
        r = self.cmd(MSG_NETWORK_KEY, [0, *ANTPLUS_KEY])
        if r != 0:
            raise RuntimeError(f"el stick no acepta la clave de red ANT+ (respuesta {r!r})")
        # Que cada mensaje recibido lleve el número/tipo del dispositivo emisor
        self.ext_ok = self.cmd(MSG_LIB_CONFIG, [0, 0x80]) == 0

    def canal(self, nombre: str, tipo: int, periodo: int, num_disp: int = 0,
              tipo_trans: int = 0) -> Canal:
        c = Canal(self, len(self.canales), nombre, tipo, periodo, num_disp, tipo_trans)
        self.canales[c.num] = c
        c.abrir()
        return c

    def enviar(self, msg_id: int, datos):
        with self._lock_tx:
            try:
                self.t.write(trama(msg_id, datos))
            except OSError as e:
                if self.error is None:
                    log.error("error escribiendo al stick: %s", e)
                self.error = f"stick ANT: {e}"

    def cmd(self, msg_id: int, datos, espera: float = 1.0) -> int | None:
        """Envía un comando de configuración y espera su respuesta (0 = sin error)."""
        with self._lock_cmd:
            while not self._resp.empty():
                self._resp.get_nowait()
            self.enviar(msg_id, datos)
            fin = time.monotonic() + espera
            while (quedan := fin - time.monotonic()) > 0:
                try:
                    _, ref, codigo = self._resp.get(timeout=quedan)
                except queue.Empty:
                    break
                if ref == msg_id:
                    if codigo != 0:
                        log.warning("comando 0x%02X respondido con código 0x%02X", msg_id, codigo)
                    return codigo
            log.warning("sin respuesta al comando 0x%02X", msg_id)
            return None

    def cerrar(self):
        for c in self.canales.values():
            c.parar = True
        if self.error is None:  # con el stick desenchufado no tiene sentido despedirse
            for c in self.canales.values():
                self.cmd(MSG_CLOSE, [c.num], espera=0.5)
            self.enviar(MSG_RESET, [0])
            time.sleep(0.2)
        self._parar.set()
        self._hilo.join(1.0)
        self.t.close()

    # --- hilo lector ---------------------------------------------------------------
    def _bucle(self):
        ultimo = 0.0
        while not self._parar.is_set():
            try:
                datos = self.t.read(0.1)
            except OSError as e:
                if self.error is None:
                    log.error("error leyendo del stick: %s", e)
                self.error = f"stick ANT: {e}"
                time.sleep(1.0)
                continue
            if datos:
                for msg_id, p in self.parser.feed(datos):
                    try:
                        self._despachar(msg_id, p)
                    except Exception:
                        log.exception("error procesando mensaje 0x%02X", msg_id)
            ahora = time.monotonic()
            if ahora - ultimo > 0.25:
                ultimo = ahora
                for c in list(self.canales.values()):
                    c._vigilar(ahora)

    def _despachar(self, msg_id: int, p: bytes):
        if msg_id in (MSG_BROADCAST, MSG_ACK, MSG_BURST) and len(p) >= 9:
            c = self.canales.get(p[0] & 0x1F)
            if c:
                c._rx(p[1:9], p[9:])
        elif msg_id == MSG_EVENT and len(p) >= 3:
            ch, ref, codigo = p[0], p[1], p[2]
            c = self.canales.get(ch)
            if ref == 0x01:
                if c:
                    c._evento(codigo)
            elif ref in (MSG_ACK, MSG_BURST) and codigo != 0:
                if c:
                    c._fallo_ack()
            else:
                self._resp.put((ch, ref, codigo))
        elif msg_id == MSG_STARTUP:
            self._arranque.set()
        elif msg_id == MSG_CHANNEL_ID and len(p) >= 5:
            c = self.canales.get(p[0])
            if c:
                c._set_disp(p[1] | (p[2] << 8), p[3], p[4])


# ======================================================================================
# Perfiles ANT+ (decodificación de páginas y comandos)
# ======================================================================================

def _pagina_comun(d: bytes, info: dict):
    """Páginas comunes 80 (fabricante) y 81 (producto)."""
    p = d[0]
    if p == 0x50:
        info["hw"] = d[3]
        info["fabricante"] = d[4] | (d[5] << 8)
        info["modelo"] = d[6] | (d[7] << 8)
    elif p == 0x51:
        sup, principal = d[2], d[3]
        info["version_sw"] = principal / 10 if sup == 0xFF else (principal * 100 + sup) / 1000
        serie = int.from_bytes(d[4:8], "little")
        if serie != 0xFFFFFFFF:
            info["serie"] = serie


class _Sensor:
    TIPO = 0
    PERIODO = PERIODO_FC
    NOMBRE = ""

    def __init__(self, canal: Canal):
        self.canal = canal
        self.info: dict = {}
        self.t_dato = 0.0
        canal.on_pagina = self.pagina

    def fresco(self, ahora: float | None = None, max_s: float = 3.0) -> bool:
        ahora = time.monotonic() if ahora is None else ahora
        return self.canal.estado == "conectado" and ahora - self.t_dato < max_s

    def pagina(self, d: bytes):
        raise NotImplementedError


class Rodillo(_Sensor):
    """Rodillo inteligente ANT+ FE-C (tipo 17)."""
    TIPO = 17
    PERIODO = PERIODO_FEC
    NOMBRE = "rodillo FE-C"

    LIMITES = {0: "en objetivo", 1: "velocidad demasiado baja", 2: "velocidad demasiado alta",
               3: "indeterminado"}
    ESTADOS_FE = {1: "reposo", 2: "listo", 3: "en uso", 4: "pausa/fin"}
    ESTADOS_CMD = {0: "aceptado", 1: "fallo", 2: "no soportado", 3: "rechazado", 4: "pendiente",
                   0xFF: "sin comandos"}

    def __init__(self, canal: Canal):
        super().__init__(canal)
        self.potencia: int | None = None
        self.cadencia: int | None = None
        self.velocidad: float | None = None   # km/h
        self.fc: int | None = None
        self.tipo_fe: int | None = None
        self.estado_fe: int | None = None
        self.capacidades: dict | None = None   # de la página 54
        self.resistencia_max: int | None = None
        self.limite: int | None = None         # página 25, bits 0-1 del byte 7
        self.calibracion: set[str] = set()
        self.ultimo_cmd: int | None = None
        self.estado_cmd: int | None = None
        self.necesita_config = True
        canal.on_conectado = self._conectado

    def _conectado(self):
        self.necesita_config = True
        self.pedir_pagina(0x36)

    def pagina(self, d: bytes):
        p = d[0]
        if p == 0x10:  # datos generales
            self.tipo_fe = d[1] & 0x1F
            vel = d[4] | (d[5] << 8)
            self.velocidad = None if vel == 0xFFFF else round(vel * 0.0036, 1)
            self.fc = None if d[6] in (0x00, 0xFF) else d[6]
            self.estado_fe = (d[7] >> 4) & 0x07
        elif p == 0x19:  # datos específicos del rodillo
            pot = d[5] | ((d[6] & 0x0F) << 8)
            self.potencia = None if pot == 0xFFF else pot
            self.cadencia = None if d[2] == 0xFF else d[2]
            st = d[6] >> 4
            self.calibracion = {n for b, n in ((0, "calibración de potencia"),
                                               (1, "calibración de resistencia"),
                                               (2, "datos del ciclista")) if st & (1 << b)}
            if st & 0x04:
                self.necesita_config = True
            self.limite = d[7] & 0x03
            self.estado_fe = (d[7] >> 4) & 0x07
            self.t_dato = time.monotonic()
        elif p == 0x36:  # capacidades
            mx = d[5] | (d[6] << 8)
            self.resistencia_max = None if mx == 0xFFFF else mx
            self.capacidades = {"resistencia": bool(d[7] & 1), "potencia": bool(d[7] & 2),
                                "simulacion": bool(d[7] & 4)}
        elif p == 0x47:  # estado del último comando
            self.ultimo_cmd = d[1]
            self.estado_cmd = d[3]
        else:
            _pagina_comun(d, self.info)

    # --- comandos (mensajes con acuse) ------------------------------------------------
    def potencia_objetivo(self, vatios: float):
        """Modo ERG: página 49, unidades de 0,25 W."""
        raw = int(round(max(0.0, min(4000.0, vatios)) * 4))
        self.canal.enviar_ack(cmd_potencia(raw / 4), "control")

    def resistencia(self, pct: float):
        """Resistencia básica: página 48, unidades de 0,5 %."""
        self.canal.enviar_ack(cmd_resistencia(pct), "control")

    def pendiente(self, pct: float, crr: float | None = None):
        """Modo simulación: página 51 (pendiente en 0,01 % con desplazamiento -200 %)."""
        self.canal.enviar_ack(cmd_pendiente(pct, crr), "control")

    def config_usuario(self, peso_kg: float, bici_kg: float = 9.0, rueda_m: float = 0.7):
        self.canal.enviar_ack(cmd_usuario(peso_kg, bici_kg, rueda_m), "usuario")
        self.necesita_config = False

    def pedir_pagina(self, pagina: int, veces: int = 2):
        self.canal.enviar_ack(cmd_pedir_pagina(pagina, veces), f"pedir{pagina}")


def cmd_potencia(vatios: float) -> list[int]:
    raw = int(round(max(0.0, min(4000.0, vatios)) * 4))
    return [0x31, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, raw & 0xFF, (raw >> 8) & 0xFF]


def cmd_resistencia(pct: float) -> list[int]:
    raw = int(round(max(0.0, min(100.0, pct)) * 2))
    return [0x30, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, raw]


def cmd_pendiente(pct: float, crr: float | None = None) -> list[int]:
    raw = int(round((max(-200.0, min(200.0, pct)) + 200.0) * 100))
    c = 0xFF if crr is None else max(0, min(0xFE, int(round(crr / 5e-5))))
    return [0x33, 0xFF, 0xFF, 0xFF, 0xFF, raw & 0xFF, (raw >> 8) & 0xFF, c]


def cmd_usuario(peso_kg: float, bici_kg: float = 9.0, rueda_m: float = 0.7) -> list[int]:
    u = max(0, min(0xFFFE, int(round(peso_kg * 100))))       # 0,01 kg
    b = max(0, min(0xFFE, int(round(bici_kg / 0.05))))        # 0,05 kg, 12 bits
    r = max(0, min(0xFE, int(round(rueda_m * 100))))          # 0,01 m
    return [0x37, u & 0xFF, (u >> 8) & 0xFF, 0xFF, (b & 0x0F) << 4, (b >> 4) & 0xFF, r, 0x00]


def cmd_pedir_pagina(pagina: int, veces: int = 2) -> list[int]:
    return [0x46, 0xFF, 0xFF, 0xFF, 0xFF, veces & 0x7F, pagina & 0xFF, 0x01]


class Potenciometro(_Sensor):
    """Medidor de potencia ANT+ (tipo 11). Solo lectura: no controla el rodillo."""
    TIPO = 11
    PERIODO = PERIODO_POTENCIA
    NOMBRE = "medidor de potencia"

    def __init__(self, canal: Canal):
        super().__init__(canal)
        self.potencia: int | None = None
        self.cadencia: int | None = None

    def pagina(self, d: bytes):
        if d[0] == 0x10:
            self.potencia = d[6] | (d[7] << 8)
            self.cadencia = None if d[3] == 0xFF else d[3]
            self.t_dato = time.monotonic()
        else:
            _pagina_comun(d, self.info)


class Pulsometro(_Sensor):
    """Banda de frecuencia cardiaca ANT+ (tipo 120)."""
    TIPO = 120
    PERIODO = PERIODO_FC
    NOMBRE = "pulsómetro"

    def __init__(self, canal: Canal):
        super().__init__(canal)
        self.fc: int | None = None
        self.bateria: int | None = None

    def pagina(self, d: bytes):
        self.fc = d[7] or None
        self.t_dato = time.monotonic()
        p = d[0] & 0x7F
        if p == 0x07 and d[1] <= 100:
            self.bateria = d[1]


def abrir_sensor(nodo: Nodo, clase, num_disp: int = 0):
    canal = nodo.canal(clase.NOMBRE, clase.TIPO, clase.PERIODO, num_disp)
    return clase(canal)
