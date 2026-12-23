"""Lanzador del bot diario de acciones, el que ejecuta cron. El código está en acciones/bot.py."""

import sys

from acciones.bot import main

if __name__ == "__main__":
    sys.exit(main())
