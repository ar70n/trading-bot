"""Lanzador del bot del dólar/yen. El código está en dolar_yen/usdjpy.py."""

import sys

from dolar_yen.usdjpy import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
