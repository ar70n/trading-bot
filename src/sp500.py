"""Lanzador del bot de cierres débiles del S&P 500. El código está en cierres_debiles/sp500.py."""

import sys

from cierres_debiles.sp500 import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
