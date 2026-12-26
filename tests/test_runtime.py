"""Lo común de los bots: el estado, un aviso por motivo y un solo proceso."""

from dataclasses import dataclass

import runtime


@dataclass
class State:
    alerted: str = ""


def test_alerts_once_per_reason_and_day_even_after_a_restart(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(runtime, "notify", sent.append)
    path = tmp_path / "estado.json"
    for when, text in (("lunes", "a"), ("lunes", "a"), ("lunes", "b"), ("martes", "b")):
        runtime.alert_once(runtime.load_state(State, path), path, when, text)
    assert sent == ["a", "b", "b"]


def test_only_one_process_per_bot(tmp_path):
    with runtime.single_process(tmp_path / "bot") as first, runtime.single_process(tmp_path / "bot") as second:
        assert first and not second
    with runtime.single_process(tmp_path / "bot") as again:
        assert again
