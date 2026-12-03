# Rodillo — potencia, FC y entrenos con ERG por ANT+

Programa sencillo para entrenar en el rodillo inteligente desde el portátil:

- **Números grandes**: potencia (media 3 s), objetivo, frecuencia cardiaca y cadencia.
- **Pantalla solo de datos**: números grandes que llenan la pantalla, sin gráficas de potencia ni mapas; en ruta, un perfil de desnivel. La página no carga nada de internet.
- **Entrenos por intervalos**: intervalo actual con sus vatios, cuenta atrás, el siguiente cambio y pitidos 3-2-1.
- **El rodillo se ajusta solo** (modo ERG, ANT+ FE-C página 49). Intensidad ±5 %, saltar tramo, ERG on/off.
- **Modo libre**: vatios fijos (ERG), pendiente o resistencia.
- **Grabación**: al terminar guarda `.tcx` (para subir a Garmin Connect o Strava) y `.csv` en `salidas/`.
- Solo usa la **biblioteca estándar de Python** (nada que instalar). La interfaz es una página web local.

## Descargar el ejecutable (sin instalar Python)

En [Releases](https://github.com/RobertoCifre/Rodillo-trainer/releases) hay un ejecutable por sistema, generado por
GitHub Actions (`.github/workflows/compilar.yml`) a partir de este código. No están firmados, así que el sistema avisa:

- **Windows** (`Rodillo-windows-x64.exe`): SmartScreen → «Más información» → «Ejecutar de todas formas».
  El stick necesita una vez el driver WinUSB con Zadig (ver más abajo).
- **macOS** (`Rodillo-macos-arm64`, Mac con chip Apple): `chmod +x Rodillo-macos-arm64` y
  `xattr -d com.apple.quarantine Rodillo-macos-arm64`; se abre desde el Terminal.
- **Linux** (`Rodillo-linux-x64`): `chmod +x Rodillo-linux-x64` y tu usuario en el grupo `dialout`.

El ejecutable acepta las mismas opciones que `rodillo.py` (`--demo`, `scan`, `--ftp`…) y guarda tus entrenos, rutas,
sesiones y ajustes en la carpeta `Rodillo` de tu usuario (`C:\Users\<tú>\Rodillo` en Windows, `~/Rodillo` en Mac y Linux).
Los ejecutables solo se prueban en modo demo y sin stick; con el stick real están **sin probar**.

## Requisitos

- Stick USB ANT+ de Garmin/Dynastream. En Linux aparece como `/dev/ttyUSB0` (driver `usb_serial_simple`).
  Tu usuario tiene que estar en el grupo `dialout` (en el Fedora ya lo está).
- Rodillo con **ANT+ FE-C** para que se ajuste. Banda de pecho ANT+ para la FC.

## Windows y Mac (o Linux por USB directo)

Fuera de Linux la app habla con el stick por **USB directo con pyusb** (como openant). Solo hace falta
Python 3.10+ y:

```
pip install pyusb libusb-package
python rodillo.py            # o:  python rodillo.py --demo  para probar sin stick
```

- **Windows**: el stick necesita una vez el driver **WinUSB**: [Zadig](https://zadig.akeo.ie) → Options →
  List All Devices → «ANT USB-m Stick» (o «ANT USB Stick 2») → WinUSB → Replace Driver. Cierra Garmin Express,
  Zwift u otras apps que usen el stick. *(Sin probar en Windows.)*
- **Mac**: con `libusb-package` debería bastar. *(Sin probar en Mac.)*
- **Linux**: por defecto sigue usando `/dev/ttyUSB*` (biblioteca estándar, grupo `dialout`). `--usb` fuerza
  pyusb; entonces hace falta permiso sobre el USB, p. ej. `/etc/udev/rules.d/99-ant.rules` con
  `SUBSYSTEM=="usb", ATTR{idVendor}=="0fcf", MODE="0666"`.
- El icono de escritorio (`lanzador.py`) y el llavero (`secret-tool`) son de Linux; fuera, los tokens de
  Strava se guardan en un fichero de tu usuario.

## Primer paso: diagnóstico

Enchufa el stick, enciende el rodillo, ponte la banda (humedecida) y pedalea un poco:

```bash
python3 rodillo.py scan
```

Durante 30 s dice qué oye: rodillo FE-C (con fabricante, versión y si admite ERG/pendiente),
medidor de potencia ANT+ y banda de FC. Así se sabe qué podrá hacer la app:

| Resultado del scan | Qué hace la app |
|---|---|
| Rodillo FE-C: SÍ | Lee potencia/cadencia y **ajusta el rodillo** (ERG, pendiente, resistencia) |
| Solo medidor de potencia | Enseña la potencia, pero el rodillo **no se ajusta** (sigue los vatios a mano) |
| Nada | El rodillo habla un protocolo propio: hay que actualizar su firmware a FE-C (ver abajo) |

### Bkool Smart Pro 1 y FE-C

Es el rodillo de Roberto: de rueda (wheel-on), máx. 1200 W y 20 % según
[Zwift Insider](https://zwiftinsider.com/smart-trainer/bkool-smart-pro/), que también dice que
**no se puede controlar por Bluetooth**: el control es solo por **ANT+ FE-C**, que es lo que usa esta app.
FE-C no venía de fábrica: se activa actualizando el firmware (Bkool pedía tener la 3.06 para poder
actualizar; en foros se cita la 3.25 como la que activa FE-C) con el software de Bkool en Windows, y
no todas las placas se pueden actualizar
([DC Rainmaker](https://www.dcrainmaker.com/2015/08/announces-software-available.html),
[foro de Zwift](https://forums.zwift.com/t/bkool-smart-pro-1/527188?page=5)).
**Si Zwift u otra app que no sea de Bkool ya le cambia la resistencia por ANT+, tiene FE-C** y esta app
también podrá. Al ser de rueda, la precisión del ERG depende de la presión del neumático y de calibrarlo
(la calibración se hace con la app de Bkool; esta app avisa si el rodillo la pide).

## Icono en el escritorio (GNOME)

```bash
./instalar_icono.sh
```

Aparece «Rodillo» en Actividades (clic derecho → «Añadir a favoritos» para tenerlo en el dock).
Al pulsarlo arranca el programa en segundo plano y abre el navegador; si ya estaba en marcha, solo abre
el navegador. Con clic derecho en el icono: **Modo demo** y **Parar y guardar**. También se cierra con
«⏻ Salir del programa» en el menú de la web. El registro queda en `~/.local/state/rodillo/rodillo.log`.

No hace falta enchufar el stick antes: la web avisa «No encuentro el stick» y lo conecta en cuanto
lo enchufas. Si se desenchufa a mitad de sesión, se reconecta solo al volver a enchufarlo.

## Zonas con decimal

En las tarjetas de potencia y FC sale la zona con decimal, como en los Garmin: **Z2.5** = mitad de la
zona 2 (se trunca: 2.97 sale como 2.9). Potencia: 7 zonas por % del FTP (55/76/91/106/121/151 %).
FC: tus zonas de Garmin Connect (las de ciclismo si las tienes), que se traen con el botón
«Traer mis zonas de FC y FTP de Garmin» (que también aplica tu FTP de ciclismo) y se guardan en `config.json`.

## Garmin Connect y Strava

Al guardar una sesión se crea un `.fit`; en el menú, «Sesiones guardadas» tiene botones **↑ Garmin** y
**↑ Strava**, y cada cuenta tiene «Subir automáticamente al terminar». En modo demo nunca se sube nada.

- **Strava** (API oficial): crea una aplicación en <https://www.strava.com/settings/api> con Website
  `http://localhost` y Authorization Callback Domain `localhost`, pega Client ID y Client Secret en el menú
  y pulsa «Conectar con Strava» **desde el portátil**. Credenciales y tokens van al llavero de GNOME
  (`secret-tool`; si no hay llavero, a `~/.config/rodillo/secretos.json` con permisos 600).
- **Garmin Connect** (vía **no oficial**: Garmin no ofrece subida de actividades a particulares; su API
  personal de 2026 es de solo lectura). Usa la librería `garminconnect`: los ejecutables de Releases ya la llevan;
  desde el código hace falta Python 3.12+ y `pip install garminconnect` (o la del MCP de Garmin, que se busca sola).
  Inicia sesión una vez en la terminal con `Rodillo garmin-login` (ejecutable) o `python3 rodillo.py garmin-login`:
  pide email, contraseña y el código de verificación, y guarda la sesión en `~/.garminconnect`; tu contraseña no se
  guarda. «Traer mis zonas de FC y FTP de Garmin» aplica tus zonas de FC y tu FTP de ciclismo de Garmin.
  Sube como «importación», que Garmin no reenvía a Strava, para no duplicar si también subes a Strava.
  Como es una vía no oficial, puede dejar de funcionar si Garmin cambia su login (ya pasó en marzo de 2026).

## Uso desde la terminal

```bash
python3 rodillo.py                 # abre http://localhost:8088/ en el navegador
python3 rodillo.py --demo          # sin hardware: rodillo y banda simulados
python3 rodillo.py --ftp 230 --peso 72
python3 rodillo.py --host 0.0.0.0  # para verlo desde la tablet/tele (firewalld debe abrir 8088/tcp)
python3 rodillo.py --rodillo-id 12345 --fc-id 54321   # fijar aparatos si hay otros cerca
```

`Ctrl+C` sale, guarda la sesión y deja el rodillo suelto (resistencia 0).

Teclas: `Espacio` empezar/pausa · `→` saltar · `←` atrás · `↑`/`↓` intensidad · `E` ERG · `V` perfil (en ruta) · `M` menú · `P` personalizar.

El reloj del entreno solo avanza mientras pedaleas. En pausa, el rodillo queda en resistencia 0.

## Entrenos

Mete ficheros en `entrenos/`: `.zwo` (Zwift), `.erg` (vatios), `.mrc` (% FTP) o `.txt` con este formato:

```text
nombre: Sweet spot 3x10
10m 45-70%            # rampa del 45 al 70 % del FTP
3x(10m 90%, 5m 55%)   # repeticiones (se pueden anidar)
30s 400w              # vatios absolutos
1m30s 120%            # duraciones: 1h, 10m, 90s, 1m30s, 1:30
5m libre              # sin objetivo (rodillo en modo pendiente)
40m fc 135-145        # ERG por pulsaciones: ajusta los vatios para mantener esa FC
20m fcZ2              # igual, con tu zona 2 de FC (las de Garmin)
```

También se puede escribir uno en el panel «Entrenos y ajustes» de la web, **importar un fichero**
(«📂 Importar fichero») o **traer tus entrenos de Garmin Connect** («⬇ Importar de Garmin»: los pasos
por FC pasan a ERG por pulsaciones; los que no acaban por tiempo, a tramos libres con aviso).

- **ERG por FC**: cada 5 s corrige como mucho 6 W (12 W si te pasas mucho de pulsaciones) y no baja del
  35 % ni sube del 105 % del FTP. La FC tarda en responder: cuenta con unos minutos para estabilizarse.
- **Protección de cadencia baja**: en ERG, si bajas de 50 rpm durante 2 s, suelta el rodillo a la mitad
  y vuelve al objetivo en rampa al pasar de 70 rpm (desactivable en Ajustes).
- **Arranque suave del ERG** (Ajustes: 3, 5 u 8 s o no): al empezar, reanudar o volver a pedalear tras
  pararte, el objetivo sube desde el 30 % en rampa, para que la rueda no patine.
- **Avisos por voz** (botón 🗣): cambio de serie, último minuto, «en diez segundos…», final.
- **Resumen** al terminar (zonas, tramos, comparación con las veces anteriores) e **historial** (menú).
- **Pantalla personalizable** (✎ o tecla P): mover, ocultar y añadir paneles; se guarda en cada dispositivo.

## Rutas GPX

En el menú, «Rutas (GPX)» → «📂 Importar GPX» (el GPX necesita altitudes). El rodillo simula la
pendiente del trazado (página FE-C 51) multiplicada por la **dificultad** (50 % por defecto, como el
«trainer difficulty» de Zwift); la velocidad es **virtual**: sale de tu potencia, tu peso + bici, la
pendiente y el aire. Se ve la pendiente actual (y la que llega al rodillo), velocidad, km hechos y que quedan,
desnivel, altitud y el **% completado**, y un **perfil de desnivel estilo etapa** (salida ▶ y meta a cuadros con su
altitud; cada cima con nombre si el GPX trae un waypoint cerca, altitud, **categoría estimada** HC/1ª–4ª y línea
punteada hasta su km; lo recorrido en dorado y un punto en tu posición con el km, la pendiente y lo que falta a la
próxima cima). `V` o «🔍» alterna el perfil completo y los 5 km alrededor de ti; el fondo (blanco, negro o según el
sistema) se elige en Ajustes. El FIT de
la ruta lleva posición y altitud (actividad virtual). `rutas/puerto_de_ejemplo.gpx` es una ruta inventada.

`00_prueba_erg.txt` sirve para comprobar en 3 minutos que el rodillo cambia de resistencia.

## Ficheros

| Fichero | Qué es |
|---|---|
| `rodillo.py` | Programa: sesión, control ERG, grabación, servidor web, `scan` |
| `lanzador.py`, `icono.svg`, `instalar_icono.sh` | Icono del escritorio y su lanzador |
| `ant.py` | Driver ANT (tramas, canales) y perfiles FE-C, potencia y FC |
| `entrenos.py` | Lectura de `.zwo`, `.erg`, `.mrc`, `.txt` y entrenos de Garmin |
| `control.py` | ERG por FC y protección de cadencia |
| `rutas.py` | GPX: perfil, pendiente, cimas, velocidad virtual |
| `resumen.py` | Resumen de sesión e historial |
| `zonas.py`, `cuentas.py`, `fit.py`, `garmin_ayudante.py` | Zonas, Garmin/Strava, formato FIT |
| `simulador.py` | Stick ANT simulado (modo `--demo` y pruebas) |
| `web/index.html` | Interfaz |
| `test_*.py` | Pruebas: `python3 -m unittest test_rodillo test_cuentas test_mejoras` |
| `config.json` | FTP y pesos (se crea al guardar ajustes; no va al repo) |
| `salidas/` | Sesiones grabadas (no van al repo) |

## Qué está comprobado y qué no

- **Comprobado** (pruebas y demo): tramas y checksum ANT, decodificación de páginas con vectores
  hechos a mano, lectura de entrenos, control ERG/pausa contra el stick simulado, interfaz y TCX.
- **Contrastado con openant** pero no con hardware: clave ANT+, periodos, páginas FE-C 16/25/48/49/70/71,
  pulsómetro y potencia.
- **Según la especificación FE-C, sin probar con un rodillo real**: páginas 51 (pendiente),
  54 (capacidades) y 55 (peso del ciclista).
- **Sin probar con hardware**: que el stick funcione como `/dev/ttyUSB*` en este portátil, y el Bkool.
- **USB directo (pyusb)**: probado con un `usb` falso (timeouts, desenchufar, sin pyusb) y con pyusb 1.3.1 +
  libusb-package real en Linux sin stick (carga y busca). **Sin probar con el stick, ni en Windows ni en Mac.**

Si algún día se activa ModemManager y el stick se comporta raro al enchufarlo, puede que lo esté
sondeando como si fuera un módem.
