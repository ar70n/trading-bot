"""Lo que los bots con proceso propio hacen igual: guardar su estado, avisar una vez y no ejecutarse dos a la vez.

Aquí no hay ninguna regla de estrategia. Cada bot define su `State`, un dataclass con un campo `alerted`.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def load_state[S](kind: type[S], path: Path) -> S:
    return kind(**json.loads(path.read_text())) if path.exists() else kind()


def save_state(state: Any, path: Path) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(state)))
    temporary.replace(path)


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts/notify.py"), text], timeout=120, check=False)


def alert_once(state: Any, path: Path, when: str, text: str) -> None:
    """Cron reintenta cada pocos minutos: un aviso por motivo y por `when`, la noche o el día que se opera."""
    if state.alerted != f"{when} {text}":
        state.alerted = f"{when} {text}"
        save_state(state, path)
        notify(text)


@contextmanager
def single_process(folder: Path) -> Iterator[bool]:
    """False si otro proceso ya lleva este bot. El bloqueo se suelta solo, también si el proceso muere."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "bloqueo").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
