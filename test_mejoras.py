"""Pruebas de importar entrenos, tramos por FC y demás mejoras."""
import os
import tempfile
import unittest

import entrenos
import rodillo


def paso(orden, seg, tipo="no.target", v1=None, v2=None, zona=None, unidad=None, cond="time"):
    return {"type": "ExecutableStepDTO", "stepOrder": orden,
            "endCondition": {"conditionTypeKey": cond}, "endConditionValue": seg,
            "targetType": {"workoutTargetTypeKey": tipo}, "targetValueOne": v1, "targetValueTwo": v2,
            "zoneNumber": zona, "targetValueUnit": {"unitKey": unidad} if unidad else None}


class ImportarGarmin(unittest.TestCase):
    def test_conversion_completa(self):
        w = {"workoutId": 1, "workoutName": "Bici mixta", "sportType": {"sportTypeKey": "cycling"},
             "workoutSegments": [{"workoutSteps": [
                 paso(1, 600, "power.zone", zona=2),
                 {"type": "RepeatGroupDTO", "stepOrder": 2, "numberOfIterations": 3, "workoutSteps": [
                     paso(3, 240, "power.zone", 105, 110, unidad="percent"),
                     paso(4, 120, "power.between", 150, 170)]},
                 paso(5, 1200, "heart.rate.zone", 135, 145),
                 paso(6, 300, "heart.rate.zone", zona=2),
                 paso(7, 0, cond="lap.button"),
             ]}]}
        nombre, texto, avisos = entrenos.desde_garmin(w)
        self.assertEqual(nombre, "Bici mixta")
        cuerpo = [l for l in texto.splitlines() if not l.startswith(("nombre:", "#"))]
        self.assertEqual(cuerpo, ["10m 65%", "3x(4m 108%, 2m 160w)", "20m fc 135-145", "5m fcZ2", "5m libre"])
        self.assertEqual(len(avisos), 1)                       # el paso que acaba con el botón de vuelta
        e = entrenos.desde_texto(texto)
        self.assertEqual(len(e.tramos), 1 + 6 + 3)
        self.assertEqual(e.tramos[1].serie, (1, 3))
        self.assertEqual(e.tramos[7].fc, (135, 145))
        self.assertEqual(e.tramos[8].fc_zona, 2)

    def test_tramos_fc(self):
        e = entrenos.desde_texto("40m fc 150-140, 10m fcZ3")
        self.assertEqual(e.tramos[0].fc, (140, 150))            # se ordena
        self.assertIsNone(e.objetivo(10, 200))                  # sin vatios fijos
        z = {"suelos": [110, 135, 152, 159, 168], "max": 183}
        self.assertEqual(e.tramos[1].rango_fc(z), (152, 158))
        self.assertEqual(entrenos.desde_texto("1m fcZ5").tramos[0].rango_fc(z), (168, 183))
        self.assertIsNone(e.tramos[1].rango_fc(None))
        with self.assertRaises(entrenos.ErrorEntreno):
            entrenos.desde_texto("10m fc 20-30")
        j = e.a_json(200, z)
        self.assertEqual(j["tramos"][1]["fc"], [152, 158])

    def test_nombre_fichero(self):
        with tempfile.TemporaryDirectory() as d:
            r1 = entrenos.nombre_fichero("🔵 Rodaje 60' 143-153", ".txt", d)
            self.assertEqual(os.path.basename(r1), "Rodaje_60_143-153.txt")
            open(r1, "w").close()
            self.assertEqual(os.path.basename(entrenos.nombre_fichero("🔵 Rodaje 60' 143-153", ".txt", d)),
                             "Rodaje_60_143-153_2.txt")


class ImportarFichero(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.antes = rodillo.DIR_ENTRENOS
        rodillo.DIR_ENTRENOS = self.tmp.name
        self.s = rodillo.Sesion(None, None, None, None, {"ftp": 200, "peso": 70, "bici_kg": 9}, "x")

    def tearDown(self):
        rodillo.DIR_ENTRENOS = self.antes
        self.tmp.cleanup()

    def test_valido_e_invalido(self):
        zwo = ('<workout_file><name>Mi ZWO</name><workout><SteadyState Duration="300" Power="0.8"/>'
               '</workout></workout_file>')
        r = self.s.comando({"accion": "importar", "nombre": "mio.zwo", "contenido": zwo})
        self.assertEqual((r["ok"], r["archivo"], r["nombre"]), (True, "mio.zwo", "Mi ZWO"))
        r = self.s.comando({"accion": "importar", "nombre": "roto.zwo", "contenido": "<no es xml"})
        self.assertIn("error", r)
        self.assertEqual(sorted(os.listdir(self.tmp.name)), ["mio.zwo"])   # el roto no se queda
        self.assertIn("error", self.s.comando({"accion": "importar", "nombre": "x.exe", "contenido": "a"}))
        r = self.s.comando({"accion": "importar", "nombre": "../../fuera.txt", "contenido": "5m 50%"})
        self.assertEqual(r["archivo"], "fuera.txt")             # sin salir de la carpeta


class ErgPorFC(unittest.TestCase):
    def simular(self, rango, fc0=95.0, minutos=30, ftp=220):
        """Corazón de juguete: tiende a 60 + 112·(P/FTP)^0.85 con constante de tiempo de 40 s."""
        import control
        c = control.ControlFC()
        fc, t, historia = fc0, 0.0, []
        while t < minutos * 60:
            w, _ = c.objetivo(rango, fc, t, ftp, 100)
            eq = 60 + 112 * max(0.0, w / ftp) ** 0.85
            fc += (eq - fc) * 1 / 40
            historia.append((t, fc, w))
            t += 1
        return historia

    def test_llega_y_se_mantiene_en_el_rango(self):
        h = self.simular((142, 153))
        ultimos = [fc for t, fc, _ in h if t > 15 * 60]
        self.assertTrue(all(140 <= fc <= 155 for fc in ultimos), (min(ultimos), max(ultimos)))
        self.assertTrue(all(0.35 * 220 <= w <= 1.05 * 220 for _, _, w in h))

    def test_baja_si_te_pasas(self):
        h = self.simular((120, 130), fc0=165)
        self.assertLess(h[-1][1], 132)

    def test_sin_fc_mantiene(self):
        import control
        c = control.ControlFC()
        w1, _ = c.objetivo((140, 150), 120, 0, 200, 150)
        w2, aviso = c.objetivo((140, 150), None, 60, 200, 150)
        self.assertEqual(w1, w2)
        self.assertIn("Sin señal", aviso)

    def test_sesion_tramo_fc(self):
        s = rodillo.Sesion(None, None, None, None, {"ftp": 200, "peso": 70, "bici_kg": 9,
                           "zonas_fc": {"suelos": [110, 135, 152, 159, 168], "max": 183}}, "x")
        s.comando({"accion": "texto", "texto": "10m fcZ2, 5m fc 150-160"})
        s.corriendo = True
        s._lect = (150, 90, 30, 120)
        modo, w = s.objetivo()
        self.assertEqual(modo, "erg")
        self.assertEqual(s.estado()["objetivo"]["fc"], [135, 151])
        s.cfg["zonas_fc"] = None
        s.objetivo()
        self.assertIn("no hay zonas", s._aviso_fc)


class Resumen(unittest.TestCase):
    def test_zonas_y_vueltas(self):
        import resumen
        ms = [{"w": 100 if i < 60 else 220, "fc": 120 if i < 60 else 160, "cad": 90, "dist": i * 10.0,
               "obj": None} for i in range(120)]
        r = resumen.completo(ms, 200, {"suelos": [110, 135, 152, 159, 168], "max": 183},
                             [(0, 60), (60, 120)], ["100 W", "220 W"])
        self.assertEqual(r["zonas_pot"], [60, 0, 0, 0, 60, 0, 0])   # 50 % FTP -> Z1; 110 % -> Z5
        self.assertEqual(r["zonas_fc"], [0, 60, 0, 0, 60, 0])
        self.assertEqual([v["media"] for v in r["vueltas"]], [100, 220])
        self.assertEqual(r["vueltas"][1]["etiqueta"], "220 W")
        self.assertEqual(r["media"], 160)
        self.assertIsNone(resumen.completo(ms, 200, None)["zonas_fc"])

    def test_historial(self):
        import json
        import resumen
        with tempfile.TemporaryDirectory() as d:
            for nombre, media in (("2026-11-06_1930_A", 190), ("2026-11-13_1930_A", 200)):
                with open(os.path.join(d, nombre + ".json"), "w") as f:
                    json.dump({"nombre": "A", "fecha": nombre[:10], "resumen": {"media": media, "t": 60}}, f)
            with open(os.path.join(d, "subidas.json"), "w") as f:
                f.write("{}")
            h = resumen.historial(d)
            self.assertEqual([x["media"] for x in h], [200, 190])      # más reciente primero
            self.assertEqual(resumen.leer(d, "2026-11-06_1930_A")["resumen"]["media"], 190)
            self.assertIsNone(resumen.leer(d, "../../etc/passwd"))


class Rutas(unittest.TestCase):
    def test_gpx_perfil_cimas_y_velocidad(self):
        import rutas
        r = rutas.desde_gpx(rutas.gpx_ejemplo())
        self.assertEqual(r.nombre, "Puerto de ejemplo (ficticio)")
        self.assertAlmostEqual(r.total / 1000, 30.6, delta=0.5)
        self.assertAlmostEqual(r.desnivel(), 1030, delta=60)
        self.assertEqual([c["nombre"] for c in r.cimas], ["Alto ficticio", ""])
        self.assertEqual([c["cat"] for c in r.cimas], ["2", "2"])
        self.assertEqual(r.cimas[0]["pie_km"], 0.0)
        self.assertEqual(rutas.categoria(1100, 8.1), "HC")      # Alpe d'Huez
        self.assertEqual(rutas.categoria(1000, 6.0), "1")
        self.assertEqual(rutas.categoria(60, 3.0), "")
        self.assertIn("salida", r.a_json())
        self.assertGreater(r.pendiente(8000), 6)
        self.assertLess(r.pendiente(17000), -5)
        self.assertGreater(rutas.velocidad_virtual(200, 0, 84), rutas.velocidad_virtual(200, 8, 84) * 2.5)
        self.assertGreater(rutas.velocidad_virtual(0, -8, 84), 12)     # bajando sin pedalear
        with self.assertRaises(rutas.ErrorRuta):
            rutas.desde_gpx("<gpx><trk><trkseg><trkpt lat='1' lon='1'/></trkseg></trk></gpx>")

    def test_sesion_en_ruta(self):
        import rutas
        with tempfile.TemporaryDirectory() as d:
            antes = rodillo.DIR_RUTAS
            rodillo.DIR_RUTAS = d
            try:
                s = rodillo.Sesion(None, None, None, None, {"ftp": 200, "peso": 70, "bici_kg": 9,
                                                             "dificultad": 50}, "x")
                r = s.comando({"accion": "importar_ruta", "nombre": "mi ruta.gpx", "contenido": rutas.gpx_ejemplo()})
                self.assertTrue(r["ok"])
                self.assertTrue(s.comando({"accion": "cargar_ruta", "archivo": r["archivo"]})["ok"])
                s.comando({"accion": "empezar"})
                s.comando({"accion": "ruta_ir", "km": 8})
                modo, pend = s.objetivo()
                self.assertEqual(modo, "pendiente")
                self.assertAlmostEqual(pend, s.ruta.pendiente(8000) / 2, delta=0.1)   # dificultad 50 %
                s.lecturas = lambda: (250, 90, None, 140)      # 250 W, 90 rpm, FC 140
                for _ in range(20):                        # 20 ticks de 1 s simulados
                    s._t_tick -= 1.0
                    s.tick()
                e = s.estado()["ruta"]
                self.assertGreater(e["km"], 8.0)
                self.assertGreater(e["velocidad"], 0)
                self.assertTrue(s.muestras and "lat" in s.muestras[-1] and "alt" in s.muestras[-1])
            finally:
                rodillo.DIR_RUTAS = antes


class Arranque(unittest.TestCase):
    def test_parado_y_rampa(self):
        import control
        a = control.ArranqueSuave()
        a.arrancar(0)                                           # al empezar: rampa desde el 30 %
        self.assertAlmostEqual(a.aplicar(200, 80, 0)[0], 60)
        self.assertAlmostEqual(a.aplicar(200, 80, 2.5)[0], 130)
        self.assertEqual(a.aplicar(200, 80, 5.1), (200, None))
        a.aplicar(200, 0, 10)                                    # se para...
        w, aviso = a.aplicar(200, 0, 11.2)
        self.assertEqual(w, 60)
        self.assertIn("Parado", aviso)
        self.assertEqual(a.aplicar(200, 40, 12)[0], 60)          # vuelve a pedalear: rampa de 5 s
        self.assertAlmostEqual(a.aplicar(200, 85, 14.5)[0], 130)
        self.assertEqual(a.aplicar(200, 85, 17.1)[0], 200)
        self.assertEqual(a.aplicar(200, 0, 20, segundos=0), (200, None))   # desactivado

    def test_en_la_sesion_al_reanudar(self):
        import time as _t
        s = rodillo.Sesion(None, None, None, None, {"ftp": 200, "peso": 70, "bici_kg": 9, "arranque_suave": 5}, "x")
        class R:                                                  # rodillo de mentira que apunta lo que recibe
            necesita_config = False
            def __init__(self): self.vatios = []; self.canal = type("C", (), {"estado": "conectado"})()
            def potencia_objetivo(self, w): self.vatios.append(round(w))
            def resistencia(self, p): self.vatios.append(("res", p))
            def pendiente(self, p): pass
        s.rodillo = R()
        s.comando({"accion": "texto", "texto": "10m 200w"})
        s._lect = (150, 85, 30, 120)
        t0 = _t.monotonic()
        s._controlar(t0)                                          # en pausa: resistencia 0
        s.corriendo = True
        s._ultimo_envio = None
        s._controlar(t0 + 1)                                      # empieza: 30 % = 60 W
        s._controlar(t0 + 3.5)                                    # mitad de la rampa: 130 W
        s._controlar(t0 + 7)                                      # objetivo completo
        self.assertEqual(s.rodillo.vatios, [("res", 0.0), 60, 130, 200])


class Cadencia(unittest.TestCase):
    def test_protege_y_recupera(self):
        import control
        p = control.ProteccionCadencia()
        self.assertEqual(p.aplicar(200, 85, 0)[0], 200)
        self.assertEqual(p.aplicar(200, 40, 1)[0], 200)        # aún no: hace falta 2 s seguidos
        self.assertEqual(p.aplicar(200, 40, 2)[0], 200)
        w, aviso = p.aplicar(200, 40, 3.1)
        self.assertEqual(w, 100)
        self.assertIn("Cadencia baja", aviso)
        self.assertEqual(p.aplicar(200, 60, 5)[0], 100)        # 60 rpm: todavía no se recupera
        w, _ = p.aplicar(200, 75, 6)                            # empieza la rampa
        self.assertEqual(w, 100)
        self.assertAlmostEqual(p.aplicar(200, 80, 11)[0], 150)  # mitad de la rampa
        self.assertEqual(p.aplicar(200, 80, 16.5), (200, None))
        self.assertEqual(p.estado, "normal")

    def test_bajon_corto_no_salta_y_desactivada(self):
        import control
        p = control.ProteccionCadencia()
        p.aplicar(200, 40, 0)
        p.aplicar(200, 90, 1.5)                                 # se recupera antes de 2 s
        self.assertEqual(p.aplicar(200, 40, 3)[0], 200)
        self.assertEqual(p.aplicar(200, 0, 10, activa=False), (200, None))

    def test_con_rodillo_simulado(self):
        import time
        import ant
        from simulador import StickSimulado
        stick = StickSimulado(ftp=200, semilla=2)
        nodo = ant.Nodo(stick)
        nodo.iniciar()
        rod = ant.abrir_sensor(nodo, ant.Rodillo)
        try:
            fin = time.monotonic() + 5
            while time.monotonic() < fin and not rod.fresco():
                time.sleep(0.1)
            s = rodillo.Sesion(nodo, rod, None, None, {"ftp": 200, "peso": 70.0, "bici_kg": 9.0,
                                                       "arranque_suave": 0}, "sim")
            s.comando({"accion": "libre", "modo": "erg", "valor": 240})
            fin = time.monotonic() + 10                       # margen para runners lentos (macOS en CI)
            while time.monotonic() < fin:
                s.tick(); time.sleep(0.25)
                if stick.objetivo is not None and abs(stick.objetivo - 240) <= 1:
                    break
            self.assertAlmostEqual(stick.objetivo, 240, delta=1, msg=f"aviso de control: {s.aviso_control!r}")
            stick.cadencia = 30.0
            stick._fisica = lambda dt: None                      # el ciclista se atasca a 30 rpm
            for _ in range(20):
                s.tick(); time.sleep(0.25)
            self.assertAlmostEqual(stick.objetivo, 120, delta=1)  # el rodillo recibió la mitad
            self.assertTrue(any("Cadencia baja" in a for a in s.estado()["avisos"]))
        finally:
            nodo.cerrar()


class DatosEmpaquetado(unittest.TestCase):
    def test_copia_ejemplos_sin_pisar(self):
        with tempfile.TemporaryDirectory() as origen, tempfile.TemporaryDirectory() as destino:
            for sub, nombre in (("entrenos", "a.txt"), ("rutas", "r.gpx"), ("entrenos", "mio.txt")):
                os.makedirs(os.path.join(origen, sub), exist_ok=True)
                with open(os.path.join(origen, sub, nombre), "w", encoding="utf-8") as f:
                    f.write("ejemplo")
            os.makedirs(os.path.join(destino, "entrenos"))
            with open(os.path.join(destino, "entrenos", "mio.txt"), "w", encoding="utf-8") as f:
                f.write("el mío")
            rodillo.preparar_datos(origen, destino)
            self.assertTrue(os.path.isfile(os.path.join(destino, "entrenos", "a.txt")))
            self.assertTrue(os.path.isfile(os.path.join(destino, "rutas", "r.gpx")))
            self.assertTrue(os.path.isdir(os.path.join(destino, "salidas")))
            with open(os.path.join(destino, "entrenos", "mio.txt"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "el mío")

if __name__ == "__main__":
    unittest.main()
