"""Run full local historical acceptance through Flask, in a disposable copy."""
import argparse
import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from zipfile import ZipFile

from industry_store import Store
from industry_store.trudvsem import page_name
from industry_web.app import create_app

EXPECTED = {
    "SRC-OSM": 5765, "SRC-005": 4003, "SRC-002": 79,
    "SRC-001": 52, "SRC-004": 216, "SRC-093": 1235,
}


def await_run(client, run):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        job = client.get("/api/runs/" + run).json
        if job["state"] != "running":
            return job
        time.sleep(.025)
    raise AssertionError("Истекло ожидание задания " + run)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path)
    args = parser.parse_args()
    root = args.work_dir.resolve()
    root.mkdir()
    packages = root / "var" / "packages"
    packages.mkdir(parents=True)
    for source in EXPECTED:
        shutil.copyfile(args.packages / f"{source}.zip", packages / f"{source}.zip")
    run_ids, proofs = {}, {}
    moved = root.with_name(root.name + " moved")
    with create_app(root).test_client() as client:
        cards = client.get("/api/sources").json
        assert len(cards) == 97 and all(card["records"] == 0 for card in cards)
        assert b'id="total">0</b>' in client.get("/").data
        token = re.search(rb'data-token="([^"]+)', client.get("/load").data)[1].decode()
        headers = {"X-Import-Token": token}

        def submit(source, mode="local", data=None, **options):
            result = client.post("/api/runs", headers=headers, data=data,
                                 query_string=dict(source=source, mode=mode, **options))
            assert result.status_code == 202, result.data[:400]
            return await_run(client, result.json["id"])

        for source, count in EXPECTED.items():
            state = submit(source)
            run_ids[source] = state["id"]
            assert state["state"] == "completed" and state["selected"] == count, state
            result = client.get("/", query_string={"run": state["id"]}).data
            assert f'id="total">{count}</b>'.encode() in result
            print(f"{source}: {state['selected']}, new={state['added']}")
        with (packages / "SRC-001.zip").open("rb") as stream:
            repeat = submit("SRC-001", "file", stream)
        assert repeat["state"] == "completed" and repeat["added"] == 0 and repeat["selected"] == 52
        bad = submit("SRC-005", "file", b"invalid ZIP")
        assert bad["state"] == "failed"
        with client.get(f"/api/runs/{bad['id']}/log") as response:
            assert response.status_code == 200 and "Ошибка".encode() in response.data
        empty = submit("SRC-OSM", kind="без совпадений")
        assert empty["state"] == "completed" and empty["selected"] == 0
        assert b'id="total">0</b>' in client.get("/", query_string={"run": empty["id"]}).data
        html = client.get("/").data
        assert all(f'id="{key}">{count}</b>'.encode() in html
                   for key, count in {"total": 11350, "mapped": 5844, "unmapped": 5506}.items())
        assert len(client.get("/api/map").json) == 5844
        msp = {"source": "SRC-005"}
        assert client.get("/api/map", query_string=msp).json == []
        assert b'id="total">4003</b>' in client.get("/", query_string=msp).data
        candidates = {"source": "SRC-OSM", "candidate": "1"}
        assert len(client.get("/api/map", query_string=candidates).json) == 262
        coords = client.get("/api/map", query_string=candidates).json
        version, run, longitude, latitude = coords[0]
        scope = candidates | {"bounds": f"{longitude-.05},{latitude-.05},{longitude+.05},{latitude+.05}"}
        points = client.get("/api/map", query_string=scope).json
        assert 0 < len(points) < 262
        assert client.get("/api/records", query_string=scope).json["total"] == len(points)
        assert client.get(f"/api/map/{version}", query_string={"run": run}).json["geometry"]
        with ZipFile(packages / "SRC-093.zip") as archive:
            store = Store(root)
            run = store.collect_trudvsem(categories=["Производство"], pause=lambda _: None,
                                         fetch=lambda i: (200, archive.read(page_name(i))))
            assert (store.run(run)["received"], store.run(run)["selected"]) == (6288, 390)
            assert all((root / "var" / "runs" / run / "raw" / page_name(i)).is_file() for i in range(64))
        for source, run in run_ids.items():
            result = client.get("/", query_string={"run": run}).data
            version = int(re.search(rb'/record/(\d+)\?run=', result)[1])
            link = f"/evidence/{version}?run={run}"
            with client.get(link) as response:
                assert response.status_code == 200
                proofs[source] = (version, run, hashlib.sha256(response.data).hexdigest())
        print("Обзор: 11350 / 5844 / 5506. Фильтры МСП, 262 кандидата, границы, повтор, сбой и нулевой отбор прошли.")
    # Eliminate every input ZIP from the browser's package directory before relocation.
    shutil.rmtree(packages)
    root.rename(moved)
    with create_app(moved).test_client() as client:
        for source, (version, run, digest) in proofs.items():
            query = {"run": run}
            card = client.get(f"/record/{version}", query_string=query)
            detail = client.get(f"/api/versions/{version}", query_string=query).json
            assert card.status_code == 200 and detail["source"] == source
            with client.get(f"/evidence/{version}", query_string=query) as proof:
                assert proof.status_code == 200 and hashlib.sha256(proof.data).hexdigest() == digest
            if detail["originals"] or source == "SRC-093":
                with client.get(f"/api/artifacts/{version}/0", query_string=query) as artifact:
                    assert artifact.status_code == 200
                    expected = detail["originals"][0]["hash"] if detail["originals"] else detail["hash"]
                    assert hashlib.sha256(artifact.data).hexdigest() == expected
            with client.get(f"/api/runs/{run}/log") as log:
                assert log.status_code == 200
            print(f"{source}: {detail['payload']['key']} · {detail['locator']} · SHA-256 ответа {digest}")
    print("Перенос, шесть доказательств, оригиналы и журналы прошли.")


if __name__ == "__main__":
    main()
