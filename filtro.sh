#!/usr/bin/env bash
# Instala e roda o filtro de IA direto do código, sem Docker.
# O código é instalado em modo editável: mudou um arquivo, basta reiniciar.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DADOS="${FILTRO_DADOS:-$(cat .filtro-dados 2>/dev/null || echo "$PWD/dados")}"
APP=".venv/bin/iSponsorBlockTV"

precisa_instalar() { [ -x "$APP" ] || { echo "Rode antes: ./filtro.sh instalar"; exit 1; }; }

case "${1:-ajuda}" in
  instalar)
    PY=""
    for p in python3.13 python3.12 python3.11 python3; do
      if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then PY=$p; break; fi
    done
    [ -n "$PY" ] || { echo "Preciso do Python 3.11 ou mais novo."; exit 1; }
    "$PY" -m venv .venv || { echo "Falta o módulo venv. No Mint/Ubuntu: sudo apt install python3-venv"; exit 1; }
    .venv/bin/python -m pip install -q --upgrade pip
    .venv/bin/python -m pip install -q -e .
    mkdir -p "$DADOS"
    [ -z "${FILTRO_DADOS:-}" ] || echo "$DADOS" > .filtro-dados
    echo "Instalado (dados em $DADOS). Próximo passo: ./filtro.sh parear"
    ;;
  parear)
    precisa_instalar
    CODIGO="${2:-}"
    [ -n "$CODIGO" ] || read -rp "Código da TV (YouTube > Configurações > Vincular com código da TV): " CODIGO
    .venv/bin/python - "$DADOS" "$CODIGO" <<'PY'
import asyncio, json, pathlib, sys
import aiohttp
from iSponsorBlockTV.api_helpers import ApiHelper
from iSponsorBlockTV.helpers import Config

pasta, codigo = sys.argv[1:]
config = Config(pasta)

async def parear():
    async with aiohttp.ClientSession() as s:
        return await ApiHelper(config, s).pair_with_code(codigo)

tv = asyncio.run(parear())
if not tv:
    sys.exit("A TV não aceitou o código. Gere outro e tente de novo.")
arq = pathlib.Path(pasta) / "config.json"
c = json.loads(arq.read_text("utf-8")) if arq.exists() else {
    "devices": [], "skip_categories": [], "mute_ads": False, "skip_ads": False,
    "auto_play": False, "join_name": "Filtro IA"}
c["devices"] = [d for d in c["devices"] if d["screen_id"] != tv["screen_id"]]
c["devices"].append({"screen_id": tv["screen_id"], "name": tv["name"] or "TV", "offset": 0})
arq.write_text(json.dumps(c, indent=4, ensure_ascii=False), "utf-8")
print(f"Pareado com: {tv['name']}. Agora: ./filtro.sh rodar")
PY
    ;;
  testar) precisa_instalar; shift; exec "$APP" --data "$DADOS" check -- "$@" ;;
  bloquear) precisa_instalar; shift; exec "$APP" --data "$DADOS" channel block -- "$@" ;;
  permitir) precisa_instalar; shift; exec "$APP" --data "$DADOS" channel allow -- "$@" ;;
  rodar) precisa_instalar; shift; exec "$APP" --data "$DADOS" "$@" ;;
  servico)
    precisa_instalar
    U="$HOME/.config/systemd/user"; mkdir -p "$U"
    printf '[Unit]\nDescription=Filtro de IA do YouTube na TV\n\n[Service]\nExecStart="%s" --data "%s"\nRestart=always\nRestartSec=10\nTimeoutStopSec=10\n\n[Install]\nWantedBy=default.target\n' "$PWD/$APP" "$DADOS" > "$U/filtro-youtube.service"
    systemctl --user daemon-reload
    systemctl --user enable --now filtro-youtube
    if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
      echo "Para rodar sem ninguém logado e iniciar com a máquina: sudo loginctl enable-linger $USER"
    fi
    echo "Logs: journalctl --user -u filtro-youtube -f"
    ;;
  *)
    echo "Uso: ./filtro.sh instalar | parear [código] | testar LINK... | bloquear LINK... | permitir LINK... | rodar [--debug] | servico"
    ;;
esac
