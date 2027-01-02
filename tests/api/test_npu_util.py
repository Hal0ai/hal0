"""Tests for npu_util field added to /api/stats/hardware.

Covers:
- Case1: first call returns None (no prev sample, need 2 reads).
- Case2: two valid reads -> correct delta fraction (0.1).
- Case3: missing sysfs files -> None.
- Case4: counter reset (active decreases) -> None, baseline restarts.
- A device that never suspends -> None, one that has suspended can read 1.0.
- Two meters (route, sampler) keep independent intervals.
- Endpoint: npu_util present when valid delta available.
- Endpoint: npu_util absent when helper returns None.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import hal0.api.routes.hardware as hw_mod
from hal0.hardware.npu_residency import NpuResidencyMeter

# ── fixture helpers (mirrors test_cpu_util.py pattern) ───────────────────────


class _MinimalStatsStub:
    """HardwareStats stand-in returning a minimal snapshot (no GPU fields)."""

    def snapshot(self) -> dict:
        return {"ram_used_gb": 2.0}

    def gpu_sample(self) -> None:
        return None


def _wire_stats(client: TestClient) -> None:
    """Attach the minimal stats stub to the app so _local_live_stats runs."""
    client.app.state.hardware_stats = _MinimalStatsStub()


# ── NpuResidencyMeter unit tests ─────────────────────────────────────────────


def _write_counters(root, active: int, suspended: int) -> None:
    (root / "runtime_active_time").write_text(str(active))
    (root / "runtime_suspended_time").write_text(str(suspended))


class TestNpuResidencyMeter:
    """Direct tests of the meter — no HTTP layer."""

    def test_first_call_returns_none(self, tmp_path) -> None:
        """Case1: the first read only sets the baseline (a delta needs two reads)."""
        _write_counters(tmp_path, active=1000, suspended=0)
        assert NpuResidencyMeter(tmp_path).read() is None

    def test_second_call_returns_fraction(self, tmp_path) -> None:
        """Case2: da=100, ds=900, denom=1000 -> 0.1."""
        meter = NpuResidencyMeter(tmp_path)
        _write_counters(tmp_path, active=1000, suspended=0)
        assert meter.read() is None
        _write_counters(tmp_path, active=1100, suspended=900)
        assert meter.read() == pytest.approx(0.1)

    def test_missing_files_returns_none(self, tmp_path) -> None:
        """Case3: sysfs files absent -> None, no exception raised."""
        assert NpuResidencyMeter(tmp_path).read() is None

    def test_counter_reset_returns_none_and_restarts_baseline(self, tmp_path) -> None:
        """Case4: active decreases (driver reload) -> None; the next read measures from the reset."""
        meter = NpuResidencyMeter(tmp_path)
        _write_counters(tmp_path, active=5000, suspended=1000)
        meter.read()
        _write_counters(tmp_path, active=10, suspended=0)
        assert meter.read() is None
        _write_counters(tmp_path, active=60, suspended=50)
        assert meter.read() == pytest.approx(0.5)

    def test_zero_denom_returns_none(self, tmp_path) -> None:
        """When active+suspended don't change between reads, denom=0 -> None."""
        meter = NpuResidencyMeter(tmp_path)
        _write_counters(tmp_path, active=500, suspended=500)
        meter.read()
        assert meter.read() is None

    def test_device_that_never_suspends_has_no_figure(self, tmp_path) -> None:
        """#4550: suspended time stands still -> None, not 100%, whatever its starting value."""
        for suspended in (0, 700):
            meter = NpuResidencyMeter(tmp_path)
            for active in (1000, 61000, 121000):
                _write_counters(tmp_path, active=active, suspended=suspended)
                assert meter.read() is None

    def test_busy_interval_reads_full_once_the_device_has_suspended(self, tmp_path) -> None:
        """A device that does suspend still reads 1.0 over an interval it was awake throughout."""
        meter = NpuResidencyMeter(tmp_path)
        for active, suspended, want in ((0, 0, None), (100, 900, 0.1), (1100, 900, 1.0)):
            _write_counters(tmp_path, active=active, suspended=suspended)
            assert meter.read() == (want if want is None else pytest.approx(want))

    def test_counter_reset_forgets_that_the_device_suspended(self, tmp_path) -> None:
        """After a driver reload the device has to be seen suspending again."""
        meter = NpuResidencyMeter(tmp_path)
        for active, suspended in ((0, 0), (100, 900), (10, 0), (1010, 0)):
            _write_counters(tmp_path, active=active, suspended=suspended)
            reading = meter.read()
        assert reading is None

    def test_two_meters_keep_their_own_interval(self, tmp_path) -> None:
        """The route and the sampler each own a meter; one reading never shortens the other's delta."""
        route, sampler = NpuResidencyMeter(tmp_path), NpuResidencyMeter(tmp_path)
        _write_counters(tmp_path, active=0, suspended=0)
        route.read()
        sampler.read()
        _write_counters(tmp_path, active=100, suspended=100)
        assert route.read() == pytest.approx(0.5)
        _write_counters(tmp_path, active=500, suspended=100)
        # The sampler's delta spans both changes: 500 active of 600.
        assert sampler.read() == pytest.approx(500 / 600)


# ── endpoint integration tests ────────────────────────────────────────────────


class TestNpuUtilEndpoint:
    def _write_counters(self, root, active: int, suspended: int) -> None:
        (root / "runtime_active_time").write_text(str(active))
        (root / "runtime_suspended_time").write_text(str(suspended))

    def test_npu_util_present_on_valid_delta(
        self,
        tmp_path: pytest.fixture,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When two reads have elapsed, npu_util appears in the response."""
        _wire_stats(client)
        monkeypatch.setattr(hw_mod, "_NPU_METER", NpuResidencyMeter(tmp_path))

        # Pre-seed the cache with a first sample (skips the None-first-call path).
        self._write_counters(tmp_path, active=2000, suspended=0)
        hw_mod._npu_residency_util()  # prime cache directly

        # Now point counters at the second sample.
        self._write_counters(tmp_path, active=2200, suspended=800)

        resp = client.get("/api/stats/hardware")
        assert resp.status_code == 200
        data = resp.json()
        assert "npu_util" in data
        assert data["npu_util"] == pytest.approx(0.2)  # da=200, ds=800 -> 0.2

    def test_npu_util_absent_when_no_prev_sample(
        self,
        tmp_path: pytest.fixture,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """First call returns None -> npu_util key absent from response."""
        _wire_stats(client)
        monkeypatch.setattr(hw_mod, "_NPU_METER", NpuResidencyMeter(tmp_path))

        self._write_counters(tmp_path, active=1000, suspended=0)

        resp = client.get("/api/stats/hardware")
        assert resp.status_code == 200
        assert "npu_util" not in resp.json()

    def test_npu_util_absent_when_files_missing(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pytest.fixture,
    ) -> None:
        """Missing sysfs files -> helper returns None -> key absent, 200 OK."""
        _wire_stats(client)
        monkeypatch.setattr(hw_mod, "_NPU_METER", NpuResidencyMeter(tmp_path))

        # tmp_path is empty.
        resp = client.get("/api/stats/hardware")
        assert resp.status_code == 200
        assert "npu_util" not in resp.json()


# ── GET /api/stats/activity ───────────────────────────────────────────────────


class TestStatsActivityEndpoint:
    def test_returns_buckets_for_the_window(self, client: TestClient, monkeypatch) -> None:
        captured: dict = {}

        def _fake(path, *, window):
            captured["window"] = window
            return {"window": window, "buckets": 60, "slots": {}, "fleet": {}}

        monkeypatch.setattr("hal0.metrics.read.slot_activity", _fake)
        resp = client.get("/api/stats/activity?window=5m")
        assert resp.status_code == 200
        assert resp.json()["window"] == "5m"
        assert captured["window"] == "5m"

    def test_is_a_client_read(self) -> None:
        from hal0.security.exposure import AuthClass, classify

        assert classify("GET", "/api/stats/activity") is AuthClass.CLIENT


class TestStatsUsageEndpoint:
    def test_passes_the_window_through(self, client: TestClient, monkeypatch) -> None:
        captured: dict = {}

        def _fake(path, *, window):
            captured["window"] = window
            return {"window": window, "buckets": [], "totals": {}, "by_slot": [], "by_model": []}

        monkeypatch.setattr("hal0.metrics.read.usage_rollup", _fake)
        resp = client.get("/api/stats/usage?window=30d")
        assert resp.status_code == 200
        assert captured["window"] == "30d"

    def test_is_a_client_read(self) -> None:
        from hal0.security.exposure import AuthClass, classify

        assert classify("GET", "/api/stats/usage") is AuthClass.CLIENT
        assert classify("POST", "/api/stats/usage") is AuthClass.ADMIN


class TestStatsHardwareDiskIsLive:
    def test_old_stored_probe_without_total_still_answers_a_real_total(
        self, client: TestClient, monkeypatch
    ) -> None:
        """A probe stored before disk_total_mb existed must not answer 0."""
        import hal0.api.routes.hardware as hw

        monkeypatch.setattr(hw.hardware_probe, "_disk_usage_mb", lambda _p: (300, 1000))
        flat = hw._with_live_disk({"disk_free_mb": 12, "disk_total_mb": 0})
        assert flat["disk_total_mb"] == 1000
        assert flat["disk_free_mb"] == 300

    def test_unreadable_disk_keeps_stored_figures(self, monkeypatch) -> None:
        import hal0.api.routes.hardware as hw

        def boom(_p):
            raise OSError("gone")

        monkeypatch.setattr(hw.hardware_probe, "_disk_usage_mb", boom)
        flat = hw._with_live_disk({"disk_free_mb": 12, "disk_total_mb": 0})
        assert flat == {"disk_free_mb": 12, "disk_total_mb": 0}

    def test_stats_hardware_route_carries_the_live_total(
        self, client: TestClient, monkeypatch
    ) -> None:
        import hal0.api.routes.hardware as hw

        monkeypatch.setattr(hw.hardware_probe, "_disk_usage_mb", lambda _p: (300, 1000))
        body = client.get("/api/stats/hardware").json()
        assert body["disk_total_mb"] == 1000
