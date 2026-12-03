"""Pruebas de PuertoUSB (pyusb) con un módulo `usb` falso: no hace falta pyusb ni el stick."""
import sys
import types
import unittest
from unittest import mock

import ant


class USBError(IOError):
    def __init__(self, msg, errno=None, backend_error_code=None):
        super().__init__(errno, msg)
        self.backend_error_code = backend_error_code


class USBTimeoutError(USBError):
    pass


class Endpoint:
    def __init__(self, direccion):
        self.bEndpointAddress = 0x81 if direccion == "in" else 0x01
        self.wMaxPacketSize = 64
        self.leer = []                 # lo que devolverá read(), o excepciones
        self.escrito = []
        self.timeouts = []

    def read(self, tam, timeout):
        self.timeouts.append(timeout)
        x = self.leer.pop(0) if self.leer else USBTimeoutError("timeout", errno=110, backend_error_code=-7)
        if isinstance(x, Exception):
            raise x
        return x

    def write(self, datos, timeout):
        self.timeouts.append(timeout)
        self.escrito.append(datos)


class Dispositivo:
    def __init__(self, kernel=True):
        self.idVendor, self.idProduct = 0x0FCF, 0x1009
        self.kernel = kernel
        self.soltado = self.configurado = False
        self.ep_in, self.ep_out = Endpoint("in"), Endpoint("out")

    def is_kernel_driver_active(self, i):
        return self.kernel

    def detach_kernel_driver(self, i):
        self.soltado = True

    def attach_kernel_driver(self, i):
        pass

    def set_configuration(self):
        self.configurado = True

    def get_active_configuration(self):
        return {(0, 0): [self.ep_out, self.ep_in]}


def usb_falso(dispositivos, timeout_moderno=True):
    usb = types.ModuleType("usb")
    core = types.ModuleType("usb.core")
    util = types.ModuleType("usb.util")
    backend = types.ModuleType("usb.backend")
    libusb1 = types.ModuleType("usb.backend.libusb1")
    core.USBError = USBError
    if timeout_moderno:
        core.USBTimeoutError = USBTimeoutError
    core.find = lambda idVendor, idProduct, backend=None: next(
        (d for d in dispositivos if d.idVendor == idVendor and d.idProduct == idProduct), None)
    util.ENDPOINT_IN, util.ENDPOINT_OUT = 0x80, 0x00
    util.endpoint_direction = lambda a: a & 0x80
    util.find_descriptor = lambda intf, custom_match: next((e for e in intf if custom_match(e)), None)
    util.claim_interface = lambda dev, i: None
    util.dispose_resources = lambda dev: None
    libusb1.get_backend = lambda find_library=None: object()
    usb.core, usb.util, usb.backend, backend.libusb1 = core, util, backend, libusb1
    return {"usb": usb, "usb.core": core, "usb.util": util, "usb.backend": backend,
            "usb.backend.libusb1": libusb1, "libusb_package": None}


class PuertoUSBPruebas(unittest.TestCase):
    def abrir(self, dev, **kw):
        m = mock.patch.dict(sys.modules, usb_falso([dev], **kw))
        m.start()
        self.addCleanup(m.stop)
        return ant.PuertoUSB()

    def test_abre_suelta_kernel_y_escribe(self):
        dev = Dispositivo(kernel=True)
        p = self.abrir(dev)
        self.assertTrue(dev.soltado and dev.configurado)
        p.write(b"\xa4\x01\x4a\x00\xef")
        self.assertEqual(dev.ep_out.escrito, [b"\xa4\x01\x4a\x00\xef"])
        self.assertGreater(dev.ep_out.timeouts[0], 0)            # escritura con timeout finito
        self.assertIn("0fcf:1009", p.ruta)

    def test_timeout_es_vacio_y_nunca_cero(self):
        dev = Dispositivo()
        p = self.abrir(dev)
        self.assertEqual(p.read(0.1), b"")
        self.assertEqual(p.read(0), b"")
        self.assertEqual(dev.ep_in.timeouts, [100, 1])            # 0 en libusb sería esperar para siempre
        dev.ep_in.leer.append([0xA4, 1, 2])
        self.assertEqual(p.read(0.1), b"\xa4\x01\x02")

    def test_timeout_pyusb_antiguo(self):
        dev = Dispositivo()
        p = self.abrir(dev, timeout_moderno=False)
        dev.ep_in.leer.append(USBError("Operation timed out", errno=110))
        self.assertEqual(p.read(0.1), b"")

    def test_desenchufado_es_oserror(self):
        dev = Dispositivo()
        p = self.abrir(dev)
        dev.ep_in.leer.append(USBError("No such device", errno=19, backend_error_code=-4))
        with self.assertRaises(OSError):
            p.read(0.1)

    def test_sin_pyusb_mensaje_claro(self):
        with mock.patch.dict(sys.modules, {"usb": None, "usb.core": None}):
            with self.assertRaises(ant.ErrorUSB) as c:
                ant.buscar_usb()
        self.assertIn("pip install pyusb", str(c.exception))

    def test_rodillo_elige_usb_fuera_de_linux(self):
        import rodillo
        dev = Dispositivo(kernel=False)
        args = types.SimpleNamespace(demo=False, puerto=None, usb=False, ftp=200)
        with mock.patch.dict(sys.modules, usb_falso([dev])), mock.patch.object(sys, "platform", "win32"):
            t, desc = rodillo.obtener_transporte(args)
        self.assertIsInstance(t, ant.PuertoUSB)
        self.assertIn("USB", desc)
        with mock.patch.dict(sys.modules, {"usb": None, "usb.core": None}), mock.patch.object(sys, "platform", "darwin"):
            with self.assertRaises(ant.ErrorUSB):
                rodillo.obtener_transporte(args)

    def test_windows_sin_winusb_avisa_de_zadig(self):
        import rodillo
        dev = Dispositivo(kernel=False)

        def no_soportado():
            raise NotImplementedError("Operation not supported or unimplemented on this platform")
        dev.set_configuration = no_soportado
        args = types.SimpleNamespace(demo=False, puerto=None, usb=False, ftp=200)
        with mock.patch.dict(sys.modules, usb_falso([dev])), mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(rodillo, "AYUDA_PERMISO_USB", "instala WinUSB con Zadig"):
            with self.assertRaises(ant.ErrorUSB) as c:     # OSError: el conector lo enseña y reintenta
                rodillo.obtener_transporte(args)
        self.assertIn("Zadig", str(c.exception))

    def test_linux_sin_pyusb_ni_stick_sigue_esperando(self):
        import rodillo
        args = types.SimpleNamespace(demo=False, puerto=None, usb=False, ftp=200)
        with mock.patch.dict(sys.modules, {"usb": None, "usb.core": None}), \
                mock.patch.object(sys, "platform", "linux"), mock.patch.object(ant, "buscar_puerto", lambda: None):
            self.assertEqual(rodillo.obtener_transporte(args), (None, None))


if __name__ == "__main__":
    unittest.main()
