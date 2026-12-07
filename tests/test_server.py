"""Tests for the web server, on the simulated keypad and mainboard."""

import pytest
from fastapi.testclient import TestClient
from test_bridge import (
    empty_chuck_vacuum,
    fault_time,
    frame_period,
    keypad_body,
    keypad_idle,
    make_bench,
    reaction_seconds,
    scenario,
    sent_commands,
    wafer_vacuum,
)

from spincoater_midas import bridge as bridge_module
from spincoater_midas.server import (
    Controller,
    Settings,
    create_app,
    load_config,
)

run_body = {
    "rpm": scenario.target_rpm,
    "accel": scenario.acceleration_seconds,
    "hold": scenario.hold_seconds,
}
settle_seconds = 1.0


def make_server(**bench_options):
    """Build a controller and a test client on a simulated bench."""
    bench, clock, keypad_port, mainboard_port = make_bench(**bench_options)
    controller = Controller(bench, Settings())
    client = TestClient(create_app(controller))
    return controller, client, clock, mainboard_port


def drive(controller, clock, seconds, action_at=None):
    """Run the controller loop for a while on simulated time.

    Args:
        action_at: Optional ``(time, function)``; the function is called
            once when the simulated clock reaches that time, even in the
            middle of a run.
    """
    pending = [action_at] if action_at else []
    real_sleep = controller.bridge.sleep

    def sleep(step):
        real_sleep(step)
        if pending and clock.now >= pending[0][0]:
            pending.pop()[1]()

    controller.bridge.sleep = sleep
    end = clock.now + seconds
    while clock.now < end:
        controller.step()
        sleep(bridge_module.poll_seconds)
    controller.bridge.sleep = real_sleep


def test_page_is_served():
    _, client, _, _ = make_server()
    response = client.get("/")
    assert response.status_code == 200
    assert 'id="act-rpm"' in response.text


def test_status_while_forwarding():
    controller, client, clock, _ = make_server()
    drive(controller, clock, settle_seconds)
    status = client.get("/api/coaters/coater1/status").json()
    assert status["state"] == "forwarding"
    assert status["act_rpm"] == 0
    assert status["vacuum_reading"] == wafer_vacuum
    assert status["links"] == {"keypad": True, "mainboard": True}
    assert status["ready_problem"] == ""


def test_run_refused_on_empty_chuck():
    controller, client, clock, _ = make_server(
        vacuum_at=lambda t: empty_chuck_vacuum
    )
    drive(controller, clock, settle_seconds)
    response = client.post("/api/coaters/coater1/run", json=run_body)
    assert response.status_code == 409
    assert "below" in response.json()["detail"]


def test_run_refused_above_speed_limit():
    controller, client, clock, _ = make_server()
    drive(controller, clock, settle_seconds)
    body = dict(run_body, rpm=controller.settings.max_rpm + 1)
    response = client.post("/api/coaters/coater1/run", json=body)
    assert response.status_code == 409
    assert "limit" in response.json()["detail"]


def test_run_refused_for_out_of_range_times():
    _, client, _, _ = make_server()
    too_long = dict(run_body, hold=1000.0)
    assert (
        client.post("/api/coaters/coater1/run", json=too_long).status_code
        == 422
    )


def test_web_run_completes_after_countdown():
    controller, client, clock, mainboard_port = make_server()
    drive(controller, clock, settle_seconds)
    requested = clock.now
    assert (
        client.post("/api/coaters/coater1/run", json=run_body).status_code
        == 202
    )
    assert (
        client.post("/api/coaters/coater1/run", json=run_body).status_code
        == 409
    )

    statuses = []
    run_seconds = bridge_module.countdown_seconds + scenario.total_seconds
    middle = requested + bridge_module.countdown_seconds + fault_time
    drive(
        controller,
        clock,
        run_seconds + settle_seconds,
        action_at=(middle, lambda: statuses.append(controller.status())),
    )
    assert controller.status()["last_result"]["completed"]
    running = [(t, c) for t, c in sent_commands(mainboard_port) if c.run]
    first_run_time = running[0][0]
    assert first_run_time - requested >= bridge_module.countdown_seconds
    assert max(c.speed_rpm for _, c in running) == scenario.target_rpm
    middle_status = statuses[0]
    assert middle_status["state"] == "running"
    assert middle_status["set_rpm"] > 0
    assert middle_status["act_rpm"] > 0


def test_stop_during_countdown_sends_no_run():
    controller, client, clock, mainboard_port = make_server()
    drive(controller, clock, settle_seconds)
    client.post("/api/coaters/coater1/run", json=run_body)
    drive(controller, clock, settle_seconds)
    client.post("/api/coaters/coater1/stop")
    drive(controller, clock, bridge_module.countdown_seconds)
    status = controller.status()
    assert status["state"] == "forwarding"
    assert "cancelled" in status["last_result"]["reason"]
    assert not any(c.run for _, c in sent_commands(mainboard_port))


def test_stop_during_run_stops_the_spindle():
    controller, client, clock, mainboard_port = make_server()
    drive(controller, clock, settle_seconds)
    client.post("/api/coaters/coater1/run", json=run_body)
    stop_time = clock.now + bridge_module.countdown_seconds + fault_time
    drive(
        controller,
        clock,
        bridge_module.countdown_seconds + scenario.total_seconds,
        action_at=(stop_time, controller.request_stop),
    )
    status = controller.status()
    assert not status["last_result"]["completed"]
    assert "PC" in status["last_result"]["reason"]
    commands = sent_commands(mainboard_port)
    last_running = max(t for t, c in commands if c.run)
    assert last_running - stop_time < reaction_seconds
    after = [c for t, c in commands if t > last_running + frame_period]
    assert after and all(c.speed_rpm == 0 and not c.run for c in after)


def test_vacuum_from_the_page():
    controller, client, clock, mainboard_port = make_server(
        keypad_source=lambda t: keypad_body(keypad_idle)
    )
    drive(controller, clock, settle_seconds)
    assert (
        client.get("/api/coaters/coater1/status").json()["vacuum_on"] is False
    )
    assert (
        client.post("/api/coaters/coater1/run", json=run_body).status_code
        == 409
    )

    response = client.post("/api/coaters/coater1/vacuum", json={"on": True})
    assert response.status_code == 200
    assert response.json()["vacuum_on"] is True
    switched = clock.now
    drive(controller, clock, settle_seconds)
    sent = sent_commands(mainboard_port, since=switched + frame_period)
    assert sent and all(c.vacuum for _, c in sent)
    assert (
        client.post("/api/coaters/coater1/run", json=run_body).status_code
        == 202
    )
    assert (
        client.post(
            "/api/coaters/coater1/vacuum", json={"on": False}
        ).status_code
        == 409
    )


def make_pair():
    """Two coaters, each on its own simulated bench, behind one app."""
    first, first_clock, _, first_mainboard = make_bench()
    second, second_clock, _, second_mainboard = make_bench()
    controllers = {
        "coater1": Controller(first, Settings(), name="Coater 1"),
        "coater2": Controller(second, Settings(), name="Coater 2"),
    }
    client = TestClient(create_app(controllers))
    benches = {
        "coater1": (first_clock, first_mainboard),
        "coater2": (second_clock, second_mainboard),
    }
    return controllers, client, benches


def test_coaters_are_listed_with_their_state():
    controllers, client, benches = make_pair()
    for coater_id, controller in controllers.items():
        drive(controller, benches[coater_id][0], settle_seconds)
    listed = client.get("/api/coaters").json()
    assert [c["id"] for c in listed] == ["coater1", "coater2"]
    assert [c["name"] for c in listed] == ["Coater 1", "Coater 2"]
    assert all(c["state"] == "forwarding" for c in listed)
    assert all(c["connected"]["keypad"] for c in listed)


def test_unknown_coater_is_404():
    _, client, _ = make_pair()
    assert client.get("/api/coaters/coater9/status").status_code == 404
    assert client.post("/api/coaters/coater9/stop").status_code == 404


def test_run_on_one_coater_leaves_the_other_forwarding():
    controllers, client, benches = make_pair()
    for coater_id, controller in controllers.items():
        drive(controller, benches[coater_id][0], settle_seconds)
    assert (
        client.post("/api/coaters/coater2/run", json=run_body).status_code
        == 202
    )
    second_clock, second_mainboard = benches["coater2"]
    first_clock, first_mainboard = benches["coater1"]
    start = first_clock.now
    drive(controllers["coater2"], second_clock, scenario.total_seconds + 5.0)
    drive(controllers["coater1"], first_clock, 2.0)

    second = client.get("/api/coaters/coater2/status").json()
    assert second["last_result"]["completed"]
    assert any(c.run for _, c in sent_commands(second_mainboard))
    first = client.get("/api/coaters/coater1/status").json()
    assert first["state"] == "forwarding" and first["last_result"] is None
    assert not any(c.run for _, c in sent_commands(first_mainboard, start))


def test_stop_all_cancels_every_countdown():
    controllers, client, benches = make_pair()
    for coater_id, controller in controllers.items():
        drive(controller, benches[coater_id][0], settle_seconds)
    for coater_id in controllers:
        client.post(f"/api/coaters/{coater_id}/run", json=run_body)
    assert client.post("/api/stop").status_code == 200
    for coater_id, controller in controllers.items():
        clock, mainboard_port = benches[coater_id]
        since = clock.now
        drive(controller, clock, bridge_module.countdown_seconds + 1.0)
        assert controller.state == "forwarding"
        assert "stopped from the PC" in controller.last_result.reason
        assert not any(c.run for _, c in sent_commands(mainboard_port, since))


def test_config_lists_coaters_by_host(tmp_path):
    config = tmp_path / "coaters.toml"
    config.write_text(
        "[limits]\n"
        "max_rpm = 2500\n"
        "[[coater]]\n"
        'id = "coater1"\n'
        'name = "Coater 1"\n'
        'host = "192.168.1.111"\n'
        "[[coater]]\n"
        'id = "coater2"\n'
        'host = "192.168.1.112"\n'
        "max_rpm = 2000\n"
        "start_vacuum = 450\n",
        encoding="utf-8",
    )
    first, second = load_config(config, Settings())
    assert first.keypad_port == "socket://192.168.1.111:5001"
    assert first.mainboard_port == "socket://192.168.1.111:5000"
    assert first.settings.max_rpm == 2500
    assert second.name == "coater2"
    assert second.settings.max_rpm == 2000
    assert second.settings.start_vacuum == 450
    assert second.settings.min_vacuum == bridge_module.default_min_vacuum


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("", r"no \[\[coater\]\]"),
        ('[[coater]]\nid = "Coater 1"\nhost = "h"\n', "lower-case"),
        (
            '[[coater]]\nid = "a"\nhost = "h"\n[[coater]]\nid = "a"\nhost = "g"\n',
            "twice",
        ),
        ('[[coater]]\nid = "a"\n', "needs host"),
        (
            '[[coater]]\nid = "a"\nhost = "h"\nmin_vacuum = 500\n'
            "start_vacuum = 400\n",
            "below",
        ),
    ],
)
def test_bad_config_is_refused(tmp_path, body, message):
    config = tmp_path / "coaters.toml"
    config.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_config(config, Settings())


def test_repository_config_loads():
    """The coaters.toml in the repository is valid."""
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "coaters.toml"
    ids = [c.id for c in load_config(path, Settings())]
    assert ids == ["coater1", "coater2"]


def test_config_with_byte_order_mark_loads(tmp_path):
    """Notepad on Windows may save the file with a BOM."""
    config = tmp_path / "coaters.toml"
    config.write_text(
        '[[coater]]\nid = "a"\nhost = "h"\n', encoding="utf-8-sig"
    )
    assert load_config(config, Settings())[0].id == "a"
