"""Self-check: "power off when the queue is done" (app._maybe_shutdown + countdown). Never powers off: the command is faked.
Run: python test_shutdown.py"""
import time

import app

calls = []
app.subprocess.run = lambda cmd, **kw: calls.append(cmd)
app._save_jobs = lambda: None
app.SHUTDOWN_DELAY = 2


def wait_for(cond, timeout=8):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.1)
    return cond()


def test_off_does_nothing():
    app._maybe_shutdown()
    assert app._shutdown_state() == {"armed": False, "seconds_left": None, "error": None}


def test_fires_when_idle():
    assert app.set_shutdown(armed=True)["armed"]
    app._maybe_shutdown()
    assert app._shutdown_state()["seconds_left"] in (1, 2)
    assert wait_for(lambda: calls)
    assert calls == [app._poweroff_cmd()] and not app._shutdown_state()["armed"]  # one shot: off again
    calls.clear()


def test_cancel_and_new_job():
    app.set_shutdown(armed=True)
    app.QUEUE_PENDING.append("x")  # a job still waiting: no countdown
    app._maybe_shutdown()
    assert app._shutdown_state()["seconds_left"] is None
    app.QUEUE_PENDING.clear()
    app._maybe_shutdown()
    app.QUEUE_PENDING.append("y")  # a job arrives during the countdown: postponed, still armed
    assert wait_for(lambda: app._shutdown_state()["seconds_left"] is None)
    assert app._shutdown_state()["armed"]
    app.QUEUE_PENDING.clear()
    app._maybe_shutdown()
    app.set_shutdown(armed=False)  # switched off during the countdown
    time.sleep(3)
    assert not calls and app._shutdown_state() == {"armed": False, "seconds_left": None, "error": None}


def test_failure_reported():
    def boom(cmd, **kw):
        raise app.subprocess.CalledProcessError(1, cmd, stderr=b"Access denied")
    app.subprocess.run = boom
    app.set_shutdown(armed=True)
    app._maybe_shutdown()
    assert wait_for(lambda: app._shutdown_state()["error"])
    assert "Access denied" in app._shutdown_state()["error"]



def test_http():
    from fastapi.testclient import TestClient
    client = TestClient(app.app, base_url="http://localhost")  # no `with`: lifespan would start the queue worker
    assert client.post("/api/shutdown", json={"armed": True}).json()["armed"]
    assert client.get("/api/queue").json()["shutdown"]["armed"]
    assert client.post("/api/shutdown", json={"armed": False}).json() == {"armed": False, "seconds_left": None, "error": None}
    assert client.post("/api/shutdown", json={}).status_code == 422


if __name__ == "__main__":
    test_off_does_nothing()
    test_fires_when_idle()
    test_cancel_and_new_job()
    test_failure_reported()
    test_http()
    print("ok")
