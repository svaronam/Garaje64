#!/usr/bin/env bash
# Instala Garaje64 como servicio systemd en la Raspberry (usuario sergio).
# Uso:  cd ~/garaje64 && bash instalar.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
USUARIO="${SUDO_USER:-$USER}"
mkdir -p "$DIR/datos/fotos"
[ -f "$DIR/datos/config.json" ] && chmod 600 "$DIR/datos/config.json"

sudo tee /etc/systemd/system/garaje64.service >/dev/null <<EOF
[Unit]
Description=Garaje64 - coleccion diecast
After=network-online.target
Wants=network-online.target

[Service]
User=$USUARIO
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/garaje64.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now garaje64
sleep 2
systemctl --no-pager status garaje64 | head -n 5
PUERTO=$(python3 -c "import json;print(json.load(open('$DIR/datos/config.json')).get('puerto',8796))" 2>/dev/null || echo 8796)
echo
echo "Listo. Panel en:  http://$(hostname):$PUERTO   (o la IP de Tailscale de esta Pi)"
