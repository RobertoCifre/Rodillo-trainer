"""Pruebas de zonas, Strava (contra un servidor falso), llavero, subidas y Garmin (sin red)."""
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse

import cuentas
import rodillo
import zonas


class Zonas(unittest.TestCase):
    Z = {"suelos": [110, 135, 152, 159, 168], "max": 183, "reposo": 45}

    def test_potencia(self):
        self.assertEqual(zonas.zona_potencia(0.655 * 200, 200), 2.5)
        self.assertEqual(zonas.zona_potencia(100, 200), 1.9)     # 50 %: casi al final de Z1
        self.assertEqual(zonas.zona_potencia(1.0 * 200, 200), 4.6)
        self.assertEqual(zonas.zona_potencia(500, 200), 7.9)     # tope
        self.assertIsNone(zonas.zona_potencia(None, 200))
        self.assertEqual(zonas.zona_potencia(0.759 * 200, 200), 2.9)   # trunca, no redondea a 3.0

    def test_fc(self):
        self.assertEqual(zonas.zona_fc(143.5, self.Z), 2.5)
        self.assertEqual(zonas.zona_fc(152, self.Z), 3.0)
        self.assertEqual(zonas.zona_fc(190, self.Z), 5.9)
        self.assertEqual(zonas.zona_fc(80, self.Z), 0.5)       # por debajo de Z1, respecto al reposo
        self.assertIsNone(zonas.zona_fc(150, None))

    def test_garmin_ciclismo(self):
        lista = [{"sport": "DEFAULT", "zone1Floor": 109, "zone2Floor": 145, "zone3Floor": 152, "zone4Floor": 161,
                  "zone5Floor": 168, "maxHeartRateUsed": 181, "restingHeartRateUsed": 45},
                 {"sport": "CYCLING", "zone1Floor": 110, "zone2Floor": 135, "zone3Floor": 152, "zone4Floor": 159,
                  "zone5Floor": 168, "maxHeartRateUsed": 183, "restingHeartRateUsed": None,
                  "lactateThresholdHeartRateUsed": 165}]
        z = zonas.zonas_fc_de_garmin(lista)
        self.assertEqual(z["suelos"], [110, 135, 152, 159, 168])
        self.assertEqual((z["max"], z["reposo"], z["umbral"]), (183, 45, 165))   # reposo de DEFAULT
        self.assertEqual(z["origen"], "Garmin (ciclismo)")
        self.assertIsNone(zonas.zonas_fc_de_garmin([]))


class StravaFalso:
    """Imita las respuestas de Strava que usa la app."""

    def __init__(self):
        self.llamadas = []
        self.consultas = 0
        self.error_subida = None

    def __call__(self, metodo, url, datos=None, cabeceras=None, espera=30):
        self.llamadas.append((metodo, url, datos, cabeceras or {}))
        if url.endswith("/oauth/token"):
            q = urllib.parse.parse_qs(datos.decode())
            if q["grant_type"] == ["authorization_code"]:
                if q["code"] != ["buen-codigo"]:
                    return 400, {"message": "Bad Request"}
                return 200, {"access_token": "acc1", "refresh_token": "ref1", "expires_at": time.time() + 3600,
                             "athlete": {"id": 7, "firstname": "Rob", "lastname": "C"}}
            return 200, {"access_token": "acc2", "refresh_token": "ref2", "expires_at": time.time() + 3600}
        if url.endswith("/uploads") and metodo == "POST":
            return 201, {"id": 99, "status": "Your activity is still being processed.", "error": None,
                         "activity_id": None}
        if "/uploads/99" in url:
            self.consultas += 1
            if self.error_subida:
                return 200, {"id": 99, "error": self.error_subida, "activity_id": None}
            return 200, {"id": 99, "error": None, "activity_id": 555 if self.consultas >= 2 else None}
        if url.endswith("/deauthorize"):
            return 200, {}
        return 404, {"message": "no"}


class Strava(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.llavero = cuentas.Llavero(os.path.join(self.tmp.name, "s.json"), usar_secret_tool=False)
        self.falso = StravaFalso()
        self.s = cuentas.Strava(self.llavero, self.falso, dormir=lambda _: None)

    def tearDown(self):
        self.tmp.cleanup()

    def conectar(self):
        self.s.configurar("12345", "x" * 40)
        url = self.s.url_autorizar("http://localhost:8088/strava/callback")
        estado = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        return self.s.canjear("buen-codigo", estado, "read,activity:write")

    def test_flujo_oauth(self):
        self.assertEqual(self.s.estado(), {"configurado": False, "conectado": False, "atleta": None})
        with self.assertRaises(ValueError):
            self.s.configurar("abc", "corto")
        self.s.configurar("12345", "x" * 40)
        url = self.s.url_autorizar("http://localhost:8088/strava/callback")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["scope"], ["activity:write"])
        self.assertEqual(q["redirect_uri"], ["http://localhost:8088/strava/callback"])
        with self.assertRaises(ValueError):                       # «state» falso: se rechaza
            self.s.canjear("buen-codigo", "otro", "activity:write")
        est = self.conectar()
        self.assertEqual(est, {"configurado": True, "conectado": True, "atleta": "Rob C"})
        with open(os.path.join(self.tmp.name, "s.json")) as fh:
            guardado = json.load(fh)["strava"]
        self.assertEqual(guardado["refresh_token"], "ref1")
        if os.name == "posix":                                   # Windows no tiene permisos POSIX (chmod no aplica)
            self.assertEqual(os.stat(os.path.join(self.tmp.name, "s.json")).st_mode & 0o777, 0o600)

    def test_sin_permiso_de_subir(self):
        self.s.configurar("12345", "x" * 40)
        url = self.s.url_autorizar("http://localhost:8088/strava/callback")
        estado = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        with self.assertRaises(ValueError):
            self.s.canjear("buen-codigo", estado, "read")

    def test_subida_y_renovacion(self):
        self.conectar()
        d = self.llavero.leer("strava")
        d["expires_at"] = 0                                      # caducado: debe renovarse
        self.llavero.guardar("strava", d)
        fit_ = self.fit_temporal(b"datos-fit")                   # Windows no deja reabrir un NamedTemporaryFile
        r = self.s.subir(fit_, "Sweet spot", "Rodillo · 60 min")
        self.assertEqual(r, {"ok": True, "id": 555, "url": "https://www.strava.com/activities/555"})
        post = [c for c in self.falso.llamadas if c[1].endswith("/uploads")][0]
        self.assertEqual(post[3]["Authorization"], "Bearer acc2")   # el token renovado
        self.assertIn(b'name="data_type"\r\n\r\nfit', post[2])
        self.assertIn(b'name="trainer"\r\n\r\n1', post[2])
        self.assertIn(b"datos-fit", post[2])

    def test_duplicada(self):
        self.conectar()
        self.falso.error_subida = "x.fit duplicate of activity 4242"
        r = self.s.subir(self.fit_temporal(b""), "a", "b")
        self.assertTrue(r["ok"] and r["duplicada"])
        self.assertEqual(r["url"], "https://www.strava.com/activities/4242")

    def fit_temporal(self, datos: bytes) -> str:
        ruta = os.path.join(self.tmp.name, "sesion.fit")
        with open(ruta, "wb") as f:
            f.write(datos)
        return ruta

    def test_desconectar(self):
        self.conectar()
        self.s.desconectar()
        self.assertEqual(self.s.estado(), {"configurado": True, "conectado": False, "atleta": None})


class Subidas(unittest.TestCase):
    def test_registro_y_no_repetir(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = os.path.join(d, "2026-11-13_1905_Sweet_spot_3x10.fit")
            with open(ruta, "wb") as fh:
                fh.write(b"x")
            llamadas = []

            def falso(ruta_, nombre, desc):
                llamadas.append(nombre)
                return {"ok": True, "url": "https://ejemplo/1"}
            sub = cuentas.Subidor(d, {"garmin": falso, "strava": lambda *a: {"ok": False, "error": "mal"}})
            self.assertTrue(sub.lanzar("garmin", ruta, "Sweet spot", ""))
            self.assertTrue(sub.lanzar("strava", ruta, "Sweet spot", ""))
            sub.esperar(5)
            self.assertFalse(sub.lanzar("garmin", ruta, "Sweet spot", ""))   # ya subida
            self.assertEqual(llamadas, ["Sweet spot"])
            ses = sub.sesiones()
            self.assertEqual((ses[0]["fecha"], ses[0]["hora"], ses[0]["nombre"]),
                             ("2026-11-13", "19:05", "Sweet spot 3x10"))
            self.assertEqual(ses[0]["subidas"]["garmin"]["estado"], "ok")
            self.assertEqual(ses[0]["subidas"]["strava"], {"estado": "error", "t": ses[0]["subidas"]["strava"]["t"],
                                                           "error": "mal"})
            otro = cuentas.Subidor(d, {})                        # el registro sobrevive al reinicio
            self.assertEqual(otro.estado(os.path.basename(ruta), "garmin")["url"], "https://ejemplo/1")


class Garmin(unittest.TestCase):
    def test_respuesta_del_ayudante(self):
        class R:
            stdout = 'aviso suelto\n{"ok": true, "nombre": "Roberto"}\n'
            stderr = ""
        g = cuentas.Garmin({"garmin_python": "/bin/sh"}, ejecutar=lambda *a, **k: R())
        self.assertEqual(g.estado(), {"disponible": True, "conectado": True, "nombre": "Roberto", "error": None})

    def test_sin_libreria(self):
        g = cuentas.Garmin({"garmin_python": "/no/existe"})
        g.python = lambda: None
        self.assertEqual(g.estado()["disponible"], False)


class Demo(unittest.TestCase):
    def test_en_demo_no_se_sube_nada(self):
        with tempfile.TemporaryDirectory() as d:
            llamadas = []
            con = rodillo.Conexiones({}, 8088, demo=True,
                                     llavero=cuentas.Llavero(os.path.join(d, "s.json"), usar_secret_tool=False))
            con.subidor.servicios = {"garmin": lambda *a: llamadas.append(a), "strava": lambda *a: llamadas.append(a)}
            con.auto("/tmp/x.fit", "a", "b", {"auto_garmin": True, "auto_strava": True})
            self.assertEqual(llamadas, [])
            r = con.comando({"accion": "subir", "servicio": "garmin", "archivo": "x.fit"}, None)
            self.assertIn("demo", r["error"])



class FtpGarmin(unittest.TestCase):
    def test_formatos(self):
        f = rodillo.ftp_de_garmin
        self.assertEqual(f({"functionalThresholdPower": 251.4, "calendarDate": "2026-11-02T00:00:00"}),
                         {"vatios": 251, "fecha": "2026-11-02"})
        lista = [{"functionalThresholdPower": 230, "calendarDate": "2026-05-01"},
                 {"functionalThresholdPower": 245, "calendarDate": "2026-10-01"}]
        self.assertEqual(f(lista)["vatios"], 245)                  # el más reciente
        for malo in (None, {}, [], {"functionalThresholdPower": 20}, {"functionalThresholdPower": "x"}):
            self.assertIsNone(f(malo)["vatios"], malo)

    def test_sync_aplica_ftp_y_zonas(self):
        import threading
        from types import SimpleNamespace
        from unittest import mock

        class GarminFalso:
            def perfil(self):
                return {"ok": True, "zonas_fc": [], "ftp": {"functionalThresholdPower": 262, "calendarDate": "2026-11-20"}}

        ses = SimpleNamespace(lock=threading.Lock(), cfg={"ftp": 220}, rodillo=None, version=3)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rodillo, "guardar_config") as guardar:
            con = rodillo.Conexiones({}, 8088, garmin=GarminFalso(),
                                     llavero=cuentas.Llavero(os.path.join(d, "s.json"), usar_secret_tool=False))
            r = con.comando({"accion": "garmin_sync"}, ses)
        self.assertEqual((r["ftp_anterior"], r["ftp"], r["ftp_fecha"]), (220, 262, "2026-11-20"))
        self.assertEqual(ses.cfg["ftp"], 262)
        self.assertEqual(ses.version, 4)                              # el entreno se recalcula con el FTP nuevo
        guardar.assert_called_once()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rodillo, "guardar_config") as guardar:
            con = rodillo.Conexiones({}, 8088, garmin=GarminFalso(),
                                     llavero=cuentas.Llavero(os.path.join(d, "s.json"), usar_secret_tool=False))
            r = con.comando({"accion": "garmin_sync"}, ses)       # mismo FTP: no cambia nada
        self.assertIsNone(r["ftp_anterior"])
        guardar.assert_not_called()


class Ayudante(unittest.TestCase):
    def test_orden_desde_codigo_y_empaquetado(self):
        from unittest import mock
        self.assertEqual(cuentas.orden_ayudante("/usr/bin/python3"), ["/usr/bin/python3", "-I", cuentas.Garmin.AYUDANTE])
        with mock.patch.object(cuentas, "EMPAQUETADO", True):
            self.assertEqual(cuentas.buscar_python_garmin(), sys.executable)
            self.assertEqual(cuentas.orden_ayudante(sys.executable), [sys.executable, "garmin-ayudante"])

    def test_busca_el_python_del_mcp_en_windows(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            raiz = os.path.join(d, "uv", "cache", "archive-v0", "abc")
            os.makedirs(os.path.join(raiz, "Lib", "site-packages", "garminconnect"))
            os.makedirs(os.path.join(raiz, "Scripts"))
            open(os.path.join(raiz, "Lib", "site-packages", "garminconnect", "__init__.py"), "w").close()
            open(os.path.join(raiz, "Scripts", "python.exe"), "w").close()
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": d}), \
                    mock.patch("importlib.util.find_spec", return_value=None):
                self.assertEqual(os.path.normcase(cuentas.buscar_python_garmin()),
                                 os.path.normcase(os.path.join(raiz, "Scripts", "python.exe")))

if __name__ == "__main__":
    unittest.main()
