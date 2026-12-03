#!/usr/bin/env bash
# Instala el icono «Rodillo» en el menú de aplicaciones de GNOME (solo para tu usuario).
# Vuelve a ejecutarlo si mueves la carpeta. Para quitarlo: rm ~/.local/share/applications/rodillo.desktop
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESTINO="${XDG_DATA_HOME:-$HOME/.local/share}/applications/rodillo.desktop"
PY="$(command -v python3)"
mkdir -p "$(dirname "$DESTINO")"
cat > "$DESTINO" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Rodillo
GenericName=Entreno en rodillo
Comment=Potencia, FC y entrenos por intervalos con ERG (ANT+)
Exec=$PY $DIR/lanzador.py
Icon=$DIR/icono.svg
Terminal=false
Categories=Sports;Utility;
Keywords=bkool;ant;erg;bici;rodillo;zwift;entreno;
StartupNotify=false
Actions=demo;parar;

[Desktop Action demo]
Name=Modo demo (sin rodillo)
Exec=$PY $DIR/lanzador.py --demo

[Desktop Action parar]
Name=Parar y guardar
Exec=$PY $DIR/lanzador.py --parar
EOF
chmod +x "$DIR/lanzador.py"
command -v desktop-file-validate >/dev/null && desktop-file-validate "$DESTINO"
command -v update-desktop-database >/dev/null && update-desktop-database "$(dirname "$DESTINO")" || true
echo "Icono instalado: $DESTINO"
echo "Búscalo como «Rodillo» en Actividades (clic derecho → «Añadir a favoritos» para tenerlo en el dock)."
