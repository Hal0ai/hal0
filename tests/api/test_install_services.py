"""GET /api/install/services + repair — FirstRun v2 services step (design D5)."""

from __future__ import annotations


def test_services_reports_units(isolated_client, monkeypatch):
    import hal0.api.routes.installer as inst

    monkeypatch.setattr(inst, "_unit_active", lambda u: u == "hal0-openwebui.service")
    r = isolated_client.get("/api/install/services")
    assert r.status_code == 200, r.text
    body = r.json()
    names = {s["unit"]: s for s in body["services"]}
    assert names["hal0-openwebui.service"]["active"] is True
    assert "hermes" in names or any("hermes" in k for k in names)


def test_services_counts_hermes_reachable_when_its_address_is_a_network_setting(
    isolated_client, monkeypatch, tmp_path
):
    """The first-run services step reads the declared Hermes address through the one reader
    (#4185): ``[network].hermes_public_url`` counts, not only the variable that used to hold it."""
    import hal0.api.routes.installer as inst

    monkeypatch.delenv("HAL0_HERMES_PUBLIC_URL", raising=False)
    monkeypatch.setattr(inst, "_unit_active", lambda u: False)

    def hermes_active() -> bool:
        body = isolated_client.get("/api/install/services").json()
        return next(s for s in body["services"] if "hermes" in s["unit"])["active"]

    assert hermes_active() is False
    etc = tmp_path / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text(
        '[network]\nhermes_public_url = "https://hermes.example.com"\n', encoding="utf-8"
    )
    assert hermes_active() is True


def test_repair_unknown_unit_400(isolated_client):
    r = isolated_client.post("/api/install/services/bogus/repair")
    assert r.status_code == 400


def test_repair_known_unit_restarts(isolated_client, monkeypatch):
    import hal0.api.routes.installer as inst

    # Repairs route through the hal0-systemctl seam (P3-perms: hal0-api runs
    # as User=hal0, a bare systemctl dies on polkit) — assert at that boundary.
    restarted = []
    monkeypatch.setattr(inst, "_seam_restart", lambda unit: restarted.append(unit))
    monkeypatch.setattr(inst, "_unit_active", lambda u: True)
    r = isolated_client.post("/api/install/services/hal0-openwebui.service/repair")
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True
    assert restarted == ["hal0-openwebui.service"]
