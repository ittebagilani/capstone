"""CXRA_ACTUATOR=sim: real-gantry dry runs before Akil's actuator is attached."""
import pytest

from motion.actuator import ActuatorLink
from motion.factory import build_executor
from motion.transport import SimActuatorTransport


@pytest.mark.asyncio
async def test_sim_actuator_acks_every_command():
    link = ActuatorLink(SimActuatorTransport())
    await link.open()
    for cmd in ("UP", "DOWN", "MAG_ON", "UP", "MAG_OFF", "DROP"):
        await link.send(cmd)
    assert link.magnet_on is False


def test_factory_selects_sim_actuator(monkeypatch):
    monkeypatch.setenv("CXRA_GANTRY", "/dev/null")
    monkeypatch.setenv("CXRA_ACTUATOR", "sim")
    ex = build_executor("real")
    assert isinstance(ex.actuator.transport, SimActuatorTransport)


@pytest.mark.asyncio
async def test_down_with_a_height_class_is_sent_and_bad_ones_are_not():
    from motion.actuator import ActuatorFault
    from motion.transport import FakeTransport

    transport = FakeTransport(lambda line: ["OK"])
    link = ActuatorLink(transport)
    for cmd in ("DOWN 1", "DOWN 2", "DOWN 3"):
        await link.send(cmd)
    for bad in ("DOWN 0", "DOWN 4", "DOWN two", "UP 1", "MAG_ON 2"):
        with pytest.raises(ActuatorFault):
            await link.send(bad)
    assert transport.written == ["DOWN 1", "DOWN 2", "DOWN 3"]


@pytest.mark.parametrize("target, kind, where", [
    ("172.20.10.11", "TelnetLineTransport", ("172.20.10.11", 23)),
    ("172.20.10.11:2323", "TelnetLineTransport", ("172.20.10.11", 2323)),
    ("/dev/ttyACM0", "SerialLineTransport", None),
])
def test_factory_actuator_over_wifi_or_serial(monkeypatch, target, kind, where):
    monkeypatch.setenv("CXRA_GANTRY", "/dev/null")
    monkeypatch.setenv("CXRA_ACTUATOR", target)
    transport = build_executor("real").actuator.transport
    assert type(transport).__name__ == kind
    if where:
        assert (transport.host, transport.port) == where
