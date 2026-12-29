import pytest
from vks_api import graph_read_qos


def test_override_is_scoped_to_an_explicit_local_launcher(monkeypatch):
    events = []

    def start(thread, qos, priority):
        events.append((thread, qos, priority))
        return 42

    monkeypatch.setattr(graph_read_qos, "_pthread", lambda: (lambda: 7, start, events.append))
    monkeypatch.delenv("VKS_LAUNCHER_INSTANCE", raising=False)
    monkeypatch.delenv("VKS_STUDIO_GRAPH_QOS", raising=False)
    with graph_read_qos.foreground_graph_read():
        assert not events
    monkeypatch.setenv("VKS_LAUNCHER_INSTANCE", "test")
    with graph_read_qos.foreground_graph_read():
        assert events == [(7, 0x19, 0)]
    with pytest.raises(ValueError), graph_read_qos.foreground_graph_read():
        raise ValueError("read aborted")
    monkeypatch.setenv("VKS_STUDIO_GRAPH_QOS", "0")
    with graph_read_qos.foreground_graph_read():
        pass
    assert events == [(7, 0x19, 0), 42] * 2


@pytest.mark.parametrize("api", [None, (lambda: 7, lambda *args: None, pytest.fail)])
def test_missing_system_support_or_denied_hint_does_not_change_the_read(monkeypatch, api):
    monkeypatch.setenv("VKS_LAUNCHER_INSTANCE", "test")
    monkeypatch.setenv("VKS_STUDIO_GRAPH_QOS", "1")
    monkeypatch.setattr(graph_read_qos, "_pthread", lambda: api)
    with graph_read_qos.foreground_graph_read():
        value = 1
    assert value == 1
