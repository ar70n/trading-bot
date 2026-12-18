"""Interfaz de una estrategia: las reglas que cambian de una estrategia a otra, separadas del motor de órdenes.

El motor (`strategy.run_once`, con `sync_positions` y `submit_entry_bracket`) se encarga de todo lo que es común:
la guarda de demo, el calendario, la persistencia, el tamaño de las posiciones, el bracket de entrada y la
renovación diaria de las salidas. Una estrategia solo decide:

- qué valores mira y con cuánto histórico (`universe`, `history_duration`),
- si hoy se permiten entradas (`entries_allowed`, el filtro de régimen: el VIX en la actual),
- qué valor da señal y a qué distancia va el stop (`entry_signal`),
- en qué orden se compran las señales (`rank`),
- a qué precio se vende (`exit_threshold`),
- cuántas posiciones y de qué tamaño (`max_positions`, `position_size_pct`).

Modelo de ejecución fijo por ahora, que toda estrategia comparte: solo largos, compra a la apertura (MOO), stop GTC a
una distancia fija del cierre de la señal y venta con un límite que solo se activa en el último minuto. Una
estrategia que necesite otra salida (stop dinámico, salida por tiempo, cortos) requiere ampliar el motor.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any, NamedTuple, Protocol, runtime_checkable


class Signal(NamedTuple):
    """Una señal de compra: el contrato, sus barras diarias hasta ayer y la distancia del stop al cierre."""

    contract: Any
    bars: Sequence[Any]
    stop_distance: float


@runtime_checkable
class Strategy(Protocol):
    # Solo lectura: valen atributos de clase o propiedades.
    @property
    def name(self) -> str: ...

    @property
    def max_positions(self) -> int: ...

    @property
    def position_size_pct(self) -> float:
        """% del equity por posición."""
        ...

    @property
    def history_duration(self) -> str:
        """Histórico diario que recibe `entry_signal`, en formato de IB ("2 Y")."""
        ...

    @property
    def exit_history_duration(self) -> str:
        """Histórico diario que recibe `exit_threshold` ("5 D")."""
        ...

    @property
    def reject_reasons(self) -> tuple[str, ...]:
        """Claves del embudo de `scanner.result`, en orden. Solo para el log."""
        ...

    def universe(self) -> list[str]: ...

    async def entries_allowed(self, ib: Any) -> bool: ...

    def entry_signal(self, bars: Sequence[Any], rejected: Counter | None = None) -> float | None:
        """Distancia del stop si la última barra da señal de compra; si no, None. Si se pasa `rejected`, anota en él
        por qué no la da (solo para el log)."""
        ...

    def rank(self, signals: list[Signal]) -> list[Signal]:
        """Las señales en orden de preferencia; puede descartar las que no se puedan clasificar."""
        ...

    def exit_threshold(self, bars: Sequence[Any]) -> float:
        """Precio del take profit de hoy para una posición abierta, a partir de sus últimas barras diarias."""
        ...
