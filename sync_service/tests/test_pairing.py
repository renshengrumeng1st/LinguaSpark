from hashlib import sha256
import hmac
import json
import os
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine

from sync_service.app import create_app
from sync_service.store import metadata


ORIGIN = "https://preview.example/linguaspark"


@pytest.fixture
def client(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'pairing.sqlite3'}")
    engine = create_engine(url)
    metadata.create_all(engine)
    clock = [1000]
    try:
        with TestClient(create_app(engine, lambda code: code, now=lambda: clock[0],
                                   allowed_origins=(ORIGIN,))) as api:
            yield api, clock
    finally:
        engine.dispose()


def authenticate(api):
    return bearer(api.post("/v1/login", json={"code": str(uuid4())}).raise_for_status().json()["token"])


def bearer(credential):
    return {"Authorization": "Bearer " + credential}


def start(api, device=None, *, mode="bind"):
    device = device or str(uuid4())
    pair = api.post("/v1/pairs", json={"installation_id": device, "mode": mode}).raise_for_status().json()
    return device, pair


def claim(api, pair, phone, *, confirm=False):
    return api.post("/v1/pairs/claim", headers=phone, json={"code": pair["code"], "confirm_replace": confirm})


def finish(api, pair, code):
    return api.post("/v1/pairs/finish", headers=bearer(pair["secret"]), json={"verification_code": code})


def test_pairing_requires_the_phone_comparison_code_online(client):
    api, _ = client
    phone, other = authenticate(api), authenticate(api)
    _, pair = start(api)
    desktop = bearer(pair["secret"])
    pending = api.post("/v1/pairs/status", headers=desktop).raise_for_status().json()
    assert (pending["claimed"], pending["verification_code"]) == (False, None)
    preview = api.post("/v1/pairs/inspect", headers=phone, json={"code": pair["code"]})
    assert preview.raise_for_status().json() == {"mode": "bind", "replaces_desktop": False}
    response = claim(api, pair, phone).raise_for_status().json()
    verification = response["verification_code"]
    assert len(verification) == 6 and verification.isdecimal()
    assert claim(api, pair, phone).json() == response
    assert claim(api, pair, other).status_code == 409
    confirmed = api.post("/v1/pairs/status", headers=desktop).raise_for_status().json()
    assert (confirmed["claimed"], confirmed["verification_code"]) == (True, verification)

    assert api.post("/v1/pairs/finish", headers=desktop).status_code == 422
    wrong = "999999" if verification == "000000" else "000000"
    assert finish(api, pair, wrong).status_code == 409
    assert api.post("/v1/sync", headers=desktop, json={"operations": [], "cursor": 0}).status_code == 401
    mismatch = api.post("/v1/pairs/finish", headers=desktop, json={
        "verification_code": verification, "expected_profile_id": str(uuid4()),
    })
    assert mismatch.status_code == 409
    assert api.post("/v1/sync", headers=desktop, json={"operations": [], "cursor": 0}).status_code == 401
    complete = finish(api, pair, verification)
    assert complete.status_code == 200
    assert finish(api, pair, verification).json() == complete.json()


def test_restore_requires_confirmation_and_rejects_stale_takeover(client):
    api, _ = client
    phone = authenticate(api)
    _, original = start(api)
    profile = finish(api, original, claim(api, original, phone).json()["verification_code"]).json()["profile_id"]
    original_session = bearer(original["secret"])
    _, regular = start(api)
    assert claim(api, regular, phone, confirm=True).status_code == 409
    _, replacement = start(api, mode="restore")
    preview = api.post("/v1/pairs/inspect", headers=phone, json={"code": replacement["code"]})
    assert preview.raise_for_status().json() == {"mode": "restore", "replaces_desktop": True}
    assert claim(api, replacement, phone).status_code == 409
    verified = claim(api, replacement, phone, confirm=True).raise_for_status().json()["verification_code"]

    _, stale = start(api, mode="restore")
    stale_code = claim(api, stale, phone, confirm=True).raise_for_status().json()["verification_code"]
    assert api.post("/v1/sync", headers=original_session, json={"operations": [], "cursor": 0}).status_code == 200
    assert finish(api, replacement, verified).raise_for_status().json()["profile_id"] == profile
    assert api.post("/v1/sync", headers=original_session, json={"operations": [], "cursor": 0}).status_code == 401
    assert finish(api, stale, stale_code).status_code == 409


def test_pair_expiry_does_not_revoke_current_device(client):
    api, clock = client
    phone = authenticate(api)
    _, original = start(api)
    finish(api, original, claim(api, original, phone).json()["verification_code"]).raise_for_status()
    _, replacement = start(api, mode="restore")
    verification = claim(api, replacement, phone, confirm=True).json()["verification_code"]
    clock[0] += 300
    assert finish(api, replacement, verification).status_code == 410
    assert api.post("/v1/pairs/status", headers=bearer(replacement["secret"])).status_code == 410
    assert api.post("/v1/sync", headers=bearer(original["secret"]), json={"operations": [], "cursor": 0}).status_code == 200


def test_address_proof_is_scoped_to_whitelisted_origin_and_current_installation(client):
    api, _ = client
    phone = authenticate(api)
    device, pair = start(api)
    profile = finish(api, pair, claim(api, pair, phone).json()["verification_code"]).json()["profile_id"]
    nonce = uuid4().hex + uuid4().hex
    request = {"profile_id": profile, "installation_id": device, "origin": ORIGIN, "nonce": nonce}
    proof = api.post("/v1/desktop/address-proof", json=request).raise_for_status().json()["proof"]
    body = json.dumps(["linguaspark-origin-v1", profile, device, ORIGIN, nonce],
                      ensure_ascii=True, separators=(",", ":")).encode("ascii")
    expected = hmac.digest(sha256(pair["secret"].encode()).digest(), body, "sha256").hex()
    assert hmac.compare_digest(proof, expected)
    assert api.post("/v1/desktop/address-proof", json={**request, "origin": ORIGIN + "/evil"}).status_code == 403
    assert api.post("/v1/desktop/address-proof",
                    json={**request, "installation_id": str(uuid4())}).status_code == 404
    api.delete("/v1/desktop", headers=phone).raise_for_status()
    assert api.post("/v1/desktop/address-proof", json=request).status_code == 404


def test_new_desktop_restores_active_cards_and_their_schedules_in_pages(client):
    api, _ = client
    phone = authenticate(api)
    _, original = start(api)
    finish(api, original, claim(api, original, phone).json()["verification_code"]).raise_for_status()
    operations = [{
        "kind": "put", "event_id": str(uuid4()), "instance_id": str(UUID(int=index)),
        "round_id": str(uuid4()),
        "card": {"word": f"word{index}", "meanings": ["释义"], "explanation": "", "sentence": "", "translation": ""},
        "schedule": {"due_at": index + 1000, "interval_days": 7, "streak": 2, "lapses": 1, "last_reviewed_at": 901},
    } for index in range(1, 34)]
    operations.append({"kind": "remove", "event_id": str(uuid4()), "instance_id": str(UUID(int=2))})
    api.post("/v1/sync", headers=bearer(original["secret"]),
             json={"operations": operations, "cursor": 0}).raise_for_status()

    _, replacement = start(api, mode="restore")
    verification = claim(api, replacement, phone, confirm=True).json()["verification_code"]
    finish(api, replacement, verification).raise_for_status()
    old = api.post("/v1/desktop/restore", headers=bearer(original["secret"]), json={"after": None})
    assert old.status_code == 401
    cursor, restored, page_count = None, [], 0
    while True:
        page = api.post("/v1/desktop/restore", headers=bearer(replacement["secret"]),
                        json={"after": cursor}).raise_for_status().json()
        restored.extend(page["cards"])
        cursor = page["next_after"]
        page_count += 1
        if cursor is None:
            break
        assert page_count <= 3
    assert page_count >= 2
    assert [card["content"]["word"] for card in restored] == ["word1", *[f"word{i}" for i in range(3, 34)]]
    assert restored[-1]["state"]["schedule"] == operations[-2]["schedule"]
    assert restored[-1]["state"]["round_id"] == operations[-2]["round_id"]
