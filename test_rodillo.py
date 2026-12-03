"""Pruebas: python3 -m unittest -v test_rodillo   (desde la carpeta rodillo/)"""
import os
import tempfile
import time
import unittest

import ant
import entrenos
import fit
import rodillo
from simulador import NUM_PULSOMETRO, NUM_RODILLO, StickSimulado

DIR = os.path.dirname(os.path.abspath(__file__))


class _CanalFalso:
    def __init__(self):
        self.enviados = []
        self.estado = "conectado"
        self.on_pagina = self.on_conectado = None

    def enviar_ack(self, datos, clave=None):
        self.enviados.append(list(datos))


class Tramas(unittest.TestCase):
    def test_checksum_y_vuelta(self):
        t = ant.trama(ant.MSG_RESET, [0])
        self.assertEqual(t, bytes([0xA4, 0x01, 0x4A, 0x00, 0xA4 ^ 0x01 ^ 0x4A ^ 0x00]))
        p = ant.Parser()
        self.assertEqual(p.feed(t), [(0x4A, b"\x00")])

    def test_resincroniza_con_basura_y_trozos(self):
        msg = ant.trama(ant.MSG_BROADCAST, [0, 0x19, 1, 90, 0, 0, 44, 1, 0x30])
        p = ant.Parser()
        flujo = b"\x00\x13\xA4\xFF" + msg + b"\x00\x00" + msg
        salida = p.feed(flujo[:7]) + p.feed(flujo[7:20]) + p.feed(flujo[20:])
        self.assertEqual(len(salida), 2)
        self.assertTrue(all(m == (0x4E, bytes([0, 0x19, 1, 90, 0, 0, 44, 1, 0x30])) for m in salida))

    def test_checksum_malo_se_descarta(self):
        msg = bytearray(ant.trama(ant.MSG_RESET, [0]))
        msg[-1] ^= 0xFF
        self.assertEqual(ant.Parser().feed(bytes(msg)), [])


class PaginasFEC(unittest.TestCase):
    def setUp(self):
        self.r = ant.Rodillo(_CanalFalso())

    def test_pagina_25_potencia_12_bits(self):
        # potencia = 0x2C | (0x31 & 0x0F) << 8 = 44 + 256 = 300 W; nibble alto 3 = calibraciones
        self.r.pagina(bytes([0x19, 0x05, 90, 0x10, 0x27, 0x2C, 0x31, 0x31]))
        self.assertEqual(self.r.potencia, 300)
        self.assertEqual(self.r.cadencia, 90)
        self.assertEqual(self.r.limite, 1)          # velocidad demasiado baja
        self.assertEqual(self.r.estado_fe, 3)       # en uso
        self.assertEqual(self.r.calibracion, {"calibración de potencia", "calibración de resistencia"})

    def test_pagina_25_potencia_invalida(self):
        self.r.pagina(bytes([0x19, 0x05, 0xFF, 0, 0, 0xFF, 0x0F, 0x30]))
        self.assertIsNone(self.r.potencia)
        self.assertIsNone(self.r.cadencia)

    def test_pagina_16_velocidad_y_fc(self):
        # 0x1388 = 5000 mm/s = 18,0 km/h
        self.r.pagina(bytes([0x10, 25, 0, 0, 0x88, 0x13, 0xFF, 0x34]))
        self.assertEqual(self.r.velocidad, 18.0)
        self.assertIsNone(self.r.fc)
        self.assertEqual(self.r.tipo_fe, 25)
        self.r.pagina(bytes([0x10, 25, 0, 0, 0x88, 0x13, 142, 0x34]))
        self.assertEqual(self.r.fc, 142)

    def test_paginas_54_71_80_81(self):
        self.r.pagina(bytes([0x36, 0xFF, 0xFF, 0xFF, 0xFF, 0xE8, 0x03, 0x07]))
        self.assertEqual(self.r.resistencia_max, 1000)
        self.assertEqual(self.r.capacidades, {"resistencia": True, "potencia": True, "simulacion": True})
        self.r.pagina(bytes([0x47, 0x31, 0x02, 0x00, 0xFF, 0xFF, 0xE8, 0x03]))
        self.assertEqual((self.r.ultimo_cmd, self.r.estado_cmd), (0x31, 0))
        self.r.pagina(bytes([0x50, 0xFF, 0xFF, 0x03, 0x43, 0x00, 0x02, 0x00]))
        self.assertEqual((self.r.info["fabricante"], self.r.info["modelo"], self.r.info["hw"]), (67, 2, 3))
        self.r.pagina(bytes([0x51, 0xFF, 0xFF, 0x20, 0x39, 0x30, 0x00, 0x00]))
        self.assertEqual(self.r.info["version_sw"], 3.2)
        self.assertEqual(self.r.info["serie"], 12345)
        self.r.pagina(bytes([0x51, 0xFF, 0x19, 0x03, 0xFF, 0xFF, 0xFF, 0xFF]))
        self.assertEqual(self.r.info["version_sw"], 0.325)

    def test_comandos(self):
        self.assertEqual(ant.cmd_potencia(250), [0x31, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xE8, 0x03])
        self.assertEqual(ant.cmd_potencia(-5)[6:], [0, 0])
        self.assertEqual(ant.cmd_resistencia(25), [0x30, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 50])
        self.assertEqual(ant.cmd_pendiente(5.0), [0x33, 0xFF, 0xFF, 0xFF, 0xFF, 0x14, 0x50, 0xFF])  # 20500
        self.assertEqual(ant.cmd_pendiente(-2.5)[5:7], [0x26, 0x4D])                             # 19750
        self.assertEqual(ant.cmd_pendiente(0, crr=0.004)[7], 80)
        u = ant.cmd_usuario(72.5, 9.0, 0.7)
        self.assertEqual(u[:3], [0x37, 7250 & 0xFF, 7250 >> 8])
        self.assertEqual(((u[4] >> 4) | (u[5] << 4)) * 0.05, 9.0)   # 180 × 0,05 kg
        self.assertEqual(u[6], 70)
        self.assertEqual(ant.cmd_pedir_pagina(0x36), [0x46, 0xFF, 0xFF, 0xFF, 0xFF, 2, 0x36, 0x01])


class OtrosPerfiles(unittest.TestCase):
    def test_pulsometro_byte_7(self):
        fc = ant.Pulsometro(_CanalFalso())
        fc.pagina(bytes([0x84, 0xFF, 0, 0, 0x10, 0x20, 0x33, 142]))
        self.assertEqual(fc.fc, 142)
        fc.pagina(bytes([0x87, 85, 0, 0, 0, 0, 0x34, 143]))
        self.assertEqual((fc.fc, fc.bateria), (143, 85))

    def test_potenciometro_pagina_16(self):
        pm = ant.Potenciometro(_CanalFalso())
        pm.pagina(bytes([0x10, 0x01, 0xFF, 88, 0x00, 0x10, 0x2C, 0x01]))
        self.assertEqual((pm.potencia, pm.cadencia), (300, 88))


class Entrenos(unittest.TestCase):
    def test_texto(self):
        e = entrenos.desde_texto("nombre: Prueba\n10m 45-70%  # calentar\n3x(1m30s 120%, 90s 50%), 30s 400w\n5m libre")
        self.assertEqual(e.nombre, "Prueba")
        self.assertEqual(len(e.tramos), 1 + 6 + 1 + 1)
        self.assertEqual(e.total, 600 + 3 * 180 + 30 + 300)
        self.assertAlmostEqual(e.objetivo(0, 200), 90)          # 45 % de 200
        self.assertAlmostEqual(e.objetivo(300, 200), 115)       # mitad de la rampa: 57,5 %
        self.assertAlmostEqual(e.objetivo(600 + 10, 200), 240)  # 120 %
        self.assertAlmostEqual(e.objetivo(600 + 540 + 1, 200), 400)
        self.assertIsNone(e.objetivo(600 + 540 + 30 + 5, 200))   # libre
        self.assertIsNone(e.objetivo(e.total + 1, 200))          # terminado
        self.assertEqual(e.posicion(e.total + 1)[0], len(e.tramos))

    def test_series(self):
        e = entrenos.desde_texto("10m 50%, 3x(4m 105%, 3m 55%), 5m 50%")
        self.assertEqual([t.serie for t in e.tramos],
                         [None, (1, 3), (1, 3), (2, 3), (2, 3), (3, 3), (3, 3), None])
        anid = entrenos.desde_texto("2x(3x(30s 150%, 30s 50%), 4m 50%)")
        self.assertEqual(anid.tramos[0].serie, (1, 3))   # manda la repetición interior
        self.assertEqual(anid.tramos[6].serie, (1, 2))   # el 4m pertenece a la exterior
        self.assertEqual(anid.tramos[13].serie, (2, 2))
        zwo = entrenos.cargar(os.path.join(DIR, "entrenos", "vo2max_5x3.zwo"))
        self.assertEqual(zwo.tramos[8].serie, (1, 5))
        self.assertEqual(zwo.a_json(200)["tramos"][8]["serie"], [1, 5])

    def test_texto_anidado_y_errores(self):
        e = entrenos.desde_texto("2x(3x(30s 150%, 30s 50%), 4m 50%)")
        self.assertEqual(len(e.tramos), 2 * (6 + 1))
        self.assertEqual(entrenos._duracion("1:30"), 90)
        self.assertEqual(entrenos._duracion("1h"), 3600)
        for malo in ("10x 90%", "10m noventa", "", "3x(10m 90%"):
            with self.assertRaises(entrenos.ErrorEntreno):
                entrenos.desde_texto(malo)

    def test_ficheros_de_ejemplo(self):
        carpeta = os.path.join(DIR, "entrenos")
        for f in entrenos.listar(carpeta):
            e = entrenos.cargar(os.path.join(carpeta, f))
            self.assertGreater(e.total, 0, f)
        zwo = entrenos.cargar(os.path.join(carpeta, "vo2max_5x3.zwo"))
        self.assertEqual(zwo.nombre, "VO2máx 5x3")
        self.assertEqual(len(zwo.tramos), 1 + 6 + 1 + 10 + 1)
        self.assertEqual(zwo.total, 600 + 180 + 180 + 1800 + 480)
        self.assertGreater(zwo.tramos[-1].p0, zwo.tramos[-1].p1)    # vuelta a la calma baja
        erg = entrenos.cargar(os.path.join(carpeta, "test_rampa.erg"))
        self.assertFalse(erg.tramos[0].rel)
        self.assertEqual(erg.objetivo(0, 999), 100)
        self.assertEqual(erg.objetivo(3 * 60 + 30, 999), 120)
        mrc = entrenos.cargar(os.path.join(carpeta, "recuperacion_45.mrc"))
        self.assertEqual(mrc.nombre, "Recuperación 45 min")
        self.assertAlmostEqual(mrc.objetivo(10 * 60, 200), 110)


class PuntaAPunta(unittest.TestCase):
    """Nodo + canales + decodificadores + sesión contra el stick simulado (bytes reales)."""

    def test_demo_completa(self):
        stick = StickSimulado(ftp=200, semilla=1)
        nodo = ant.Nodo(stick)
        nodo.iniciar()
        self.assertTrue(nodo.ext_ok)
        rod = ant.abrir_sensor(nodo, ant.Rodillo)
        pm = ant.abrir_sensor(nodo, ant.Potenciometro)
        fc = ant.abrir_sensor(nodo, ant.Pulsometro)
        try:
            fin = time.monotonic() + 5
            while time.monotonic() < fin and not (rod.fresco() and fc.fresco() and rod.capacidades):
                time.sleep(0.1)
            self.assertEqual(rod.canal.disp[0], NUM_RODILLO)
            self.assertEqual(fc.canal.disp[0], NUM_PULSOMETRO)
            self.assertIsNotNone(fc.fc)
            self.assertEqual(rod.capacidades["potencia"], True)
            self.assertEqual(pm.canal.estado, "buscando")     # no hay medidor aparte
            cfg = {"ftp": 200, "peso": 70.0, "bici_kg": 9.0}
            s = rodillo.Sesion(nodo, rod, pm, fc, cfg, "sim")
            s.comando({"accion": "texto", "texto": "10s 100w, 30s 250w"})
            s.comando({"accion": "empezar"})
            for _ in range(70):                     # ~17 s de sesión a 4 Hz
                s.tick()
                time.sleep(0.25)
            self.assertEqual(stick.modo, "erg")
            self.assertAlmostEqual(stick.objetivo, 250, delta=1)   # el rodillo recibió la página 49
            self.assertAlmostEqual(stick.peso, 70.0)              # y la 55
            self.assertGreater(rod.canal.acks_ok, 2)
            self.assertAlmostEqual(rod.potencia, 250, delta=35)
            est = s.estado()
            self.assertEqual(est["entreno"]["i"], 1)
            self.assertEqual(est["objetivo"], {"modo": "erg", "valor": 250.0, "fc": None})
            self.assertGreater(len(s.muestras), 10)
            s.comando({"accion": "pausa"})
            for _ in range(8):
                s.tick()
                time.sleep(0.25)
            self.assertEqual(stick.modo, "res")                   # en pausa: rodillo suelto
            self.assertEqual(stick.res, 0)
            with tempfile.TemporaryDirectory() as d:
                antes = rodillo.DIR_SALIDAS
                rodillo.DIR_SALIDAS = d
                try:
                    self.assertEqual(len(s._vueltas()[0]), 2)       # 100 W y 250 W: 2 vueltas
                    s.muestras = s.muestras * 3                   # > 30 muestras para guardar
                    rutas = s._guardar()
                finally:
                    rodillo.DIR_SALIDAS = antes
                self.assertEqual([os.path.splitext(r)[1] for r in rutas], [".fit", ".tcx", ".csv"])
                with open(rutas[0], "rb") as fh:
                    msgs = fit.leer(fh.read())
                self.assertEqual(sum(1 for n, _ in msgs if n == 20), len(s.muestras))
                self.assertEqual(sum(1 for n, _ in msgs if n == 19), len(s._vueltas()[0]))
                import xml.etree.ElementTree as ET
                arbol = ET.parse(rutas[1])
                ns = {"t": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2",
                      "x": "http://www.garmin.com/xmlschemas/ActivityExtension/v2"}
                self.assertGreater(len(arbol.findall(".//t:Trackpoint", ns)), 30)
                self.assertTrue(arbol.findall(".//x:Watts", ns))
        finally:
            nodo.cerrar()


class Fit(unittest.TestCase):
    def test_crc_vector_estandar(self):
        self.assertEqual(fit.crc16(b"123456789"), 0xBB3D)   # CRC-16/ARC, el que usa FIT

    def _muestras(self, n=120, t0=1_763_000_000):
        return [{"ts": t0 + i, "w": 200 if i < 60 else 100, "fc": 140, "cad": 90, "vel": 36.0,
                 "dist": 10.0 * (i + 1)} for i in range(n)]

    def test_actividad_se_lee_y_cuadra(self):
        ms = self._muestras()
        datos = fit.actividad(ms, 200, cortes=[(0, 60), (60, 120)],
                              intensidades=[fit.INTENSIDAD_ACTIVA, fit.INTENSIDAD_DESCANSO])
        self.assertEqual(datos[8:12], b".FIT")
        msgs = fit.leer(datos)
        por = lambda n: [v for g, v in msgs if g == n]
        file_id, = por(0)
        self.assertEqual((file_id[0], file_id[1]), (4, 255))            # actividad, «development»
        self.assertEqual(file_id[4], ms[0]["ts"] - fit.FIT_EPOCH)
        recs = por(20)
        self.assertEqual(len(recs), 120)
        self.assertEqual((recs[0][7], recs[0][3], recs[0][4]), (200, 140, 90))   # potencia, FC, cadencia
        self.assertEqual(recs[0][6], 10000)                                # 36 km/h = 10 m/s ×1000
        self.assertEqual(recs[-1][5], 120000)                              # 1200 m ×100
        laps = por(19)
        self.assertEqual([l[19] for l in laps], [200, 100])                # potencia media por vuelta
        self.assertEqual([l[23] for l in laps], [0, 1])                    # activa / descanso
        self.assertEqual([l[8] for l in laps], [60000, 60000])             # 60 s ×1000
        ses, = por(18)
        self.assertEqual((ses[5], ses[6]), (2, 6))                         # ciclismo en interiores
        self.assertEqual(ses[26], 2)
        self.assertEqual(ses[45], 200)                                     # FTP
        self.assertEqual(ses[20], 150)
        self.assertGreater(ses[34], 150)                                   # NP > media con cambios
        act, = por(34)
        self.assertEqual(act[1], 1)

    def test_fichero_corrupto(self):
        datos = bytearray(fit.actividad(self._muestras(40), 200))
        datos[100] ^= 0xFF
        with self.assertRaises(ValueError):
            fit.leer(bytes(datos))

    def test_huecos_sin_potencia_ni_fc(self):
        ms = self._muestras(40)
        for m in ms[:10]:
            m.update(w=None, fc=None, cad=None, vel=None)
        msgs = fit.leer(fit.actividad(ms, 200))
        rec0 = [v for g, v in msgs if g == 20][0]
        self.assertEqual((rec0[7], rec0[3], rec0[4], rec0[6]), (0xFFFF, 0xFF, 0xFF, 0xFFFF))   # «inválido»


class Desenchufar(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "openpty"), "puerto serie de prueba solo en Linux/Mac")
    def test_puerto_serie_detecta_cuelgue(self):
        maestro, esclavo = os.openpty()
        p = ant.PuertoSerie(os.ttyname(esclavo))
        os.close(esclavo)
        try:
            os.write(maestro, ant.trama(ant.MSG_STARTUP, [0x20]))
            leido = b""
            for _ in range(10):
                leido += p.read(0.2)
                if leido:
                    break
            self.assertEqual(ant.Parser().feed(leido), [(ant.MSG_STARTUP, b"\x20")])
            os.close(maestro)                       # como si desenchufaras el stick
            with self.assertRaises(OSError):
                for _ in range(10):
                    p.read(0.2)
        finally:
            p.close()

    def test_reconecta_solo(self):
        import argparse
        import threading
        args = argparse.Namespace(demo=True, ftp=200, puerto=None, rodillo_id=0, fc_id=0)
        s = rodillo.Sesion(None, None, None, None, {"ftp": 200, "peso": 70.0, "bici_kg": 9.0}, "buscando")
        self.assertIn("No encuentro el stick", s.estado()["avisos"][0])
        hilo = threading.Thread(target=rodillo.conector, args=(s, args), daemon=True)
        hilo.start()
        try:
            def esperar(cond, seg=8):
                fin = time.monotonic() + seg
                while time.monotonic() < fin and not cond():
                    time.sleep(0.1)
                return cond()
            self.assertTrue(esperar(lambda: s.rodillo is not None and s.rodillo.fresco()))
            primero = s.nodo
            primero.error = "stick ANT: desenchufado (simulado)"
            self.assertTrue(esperar(lambda: s.nodo is not None and s.nodo is not primero
                                    and s.rodillo.fresco()))
            self.assertEqual(s.estado()["disp"]["rodillo"]["estado"], "conectado")
        finally:
            s._parar.set()
            hilo.join(5)
            if s.nodo:
                s.nodo.cerrar()


if __name__ == "__main__":
    unittest.main()
