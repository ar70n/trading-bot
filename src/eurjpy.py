"""Lanzador del bot de gotobi, el euro contra el yen en días de pago. El código está en gotobi/eurjpy.py."""

import sys

from gotobi.eurjpy import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
