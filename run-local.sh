#!/usr/bin/env bash
# Lance l'agent sur ce poste avec .env.local, depuis n'importe quel dossier.
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env.local ] || { echo ".env.local manquant (voir .env.example)" >&2; exit 1; }
set -a; . ./.env.local; set +a
export PYTHONPATH="$PWD/agent/src"
exec python3 -m pchome_agent
