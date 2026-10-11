"""Репликация в настоящее S3-совместимое хранилище (контейнер adobe/s3mock) — раздел 24, п. 4. Нужен Docker: pytest -m docker."""
import hashlib
import os
import subprocess
import time
from pathlib import Path

import boto3
import httpx
import pytest
from sqlalchemy.orm import Session

from lc_agent import replicator
from lc_coordinator import models as m
from tests.conftest import _free_port
from tests.integration.conftest import wait_for
from tests.integration.test_agent_runner import completed, conf_mock
from tests.integration.test_extensions_e2e import fleet_factory  # noqa: F401

pytestmark = pytest.mark.docker
BUCKET = "lc-archive"


def docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.fixture(scope="module")
def s3():
    if not docker_ok():
        pytest.skip("Docker недоступен")
    port = _free_port()
    name = f"lc-s3-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"{port}:9090", "adobe/s3mock"], check=True,
                   capture_output=True, timeout=300)
    url = f"http://127.0.0.1:{port}"
    client = boto3.client("s3", endpoint_url=url, region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b")
    for _ in range(60):
        try:
            client.create_bucket(Bucket=BUCKET)
            break
        except Exception:  # noqa: BLE001
            time.sleep(1)
    else:
        pytest.fail("хранилище не запустилось")
    yield url, client
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


@pytest.fixture()
def keys(tmp_path):
    (tmp_path / "ak").write_text("access", encoding="utf-8")
    (tmp_path / "sk").write_text("secret", encoding="utf-8")
    return str(tmp_path / "ak"), str(tmp_path / "sk")


def test_large_file_goes_through_multipart_with_checksum_metadata(s3, keys, tmp_path):
    url, client = s3
    store = replicator.build_store({"kind": "s3", "endpoint_url": url, "bucket": BUCKET, "prefix": "big",
                                    "access_key_ref": keys[0], "secret_key_ref": keys[1], "max_concurrency": 4})
    p = tmp_path / "huge.bin"
    p.write_bytes(os.urandom(70 * 1024 * 1024))                                    # больше порога многочастной загрузки (64 МБ)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    info = store.put_file(p, store.key_for("a/huge.bin"), sha)
    assert info["size"] == p.stat().st_size and info["uri"] == f"s3://{BUCKET}/big/a/huge.bin" and "-" in info["etag"]
    head = client.head_object(Bucket=BUCKET, Key="big/a/huge.bin")
    assert head["Metadata"]["sha256"] == sha and head["ContentLength"] == p.stat().st_size


def test_wrong_credentials_or_bucket_are_reported_per_file(s3, keys, tmp_path):
    url, _ = s3
    store = replicator.build_store({"kind": "s3", "endpoint_url": url, "bucket": "no-such-bucket", "access_key_ref": keys[0],
                                   "secret_key_ref": keys[1]})
    from lc_common.paths import item_dir

    d = item_dir(tmp_path / "st", 5)
    d.mkdir(parents=True)
    (d / "video.mp4").write_bytes(b"x" * 100)
    out = replicator.replicate_item_sync(store, tmp_path / "st", 5)
    assert out and all("error" in o for o in out)


async def test_agents_replicate_completed_files_to_s3_and_coordinator_knows_where(s3, keys, fleet_factory, mock, engine, tmp_path):
    url, client = s3
    f = fleet_factory()
    await conf_mock(mock, file_size=30_000)
    f.make_job(to=99, chunk=50, threads=(("w1", 4), ("w2", 4)),
               extra=f"  replication: {{enabled: true, kind: s3, endpoint_url: '{url}', bucket: {BUCKET}, prefix: job{f.live.port},"
                     f" access_key_ref: '{keys[0]}', secret_key_ref: '{keys[1]}'}}\n")
    a, b = await f.spawn("w1"), await f.spawn("w2")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")

    def done():
        with Session(engine) as s:
            return s.query(m.FileRec).filter(m.FileRec.replicated_at.is_not(None)).count()
    await wait_for(lambda: done() == 10, timeout=90, what="10 основных файлов реплицированы")
    prefix = f"job{f.live.port}/"
    objs = client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])
    videos = [o for o in objs if o["Key"].endswith("video.mp4")]
    assert len(videos) == 10 and len([o for o in objs if o["Key"].endswith("metadata.json")]) == 10
    with Session(engine) as s:
        for rec in s.query(m.FileRec).all():
            rel = rec.storage_path.replace("\\", "/").split("/storage/")[-1]
            assert rec.replica_uri == f"s3://{BUCKET}/{prefix}{rel}"
            body = client.get_object(Bucket=BUCKET, Key=rec.replica_uri.split(f"{BUCKET}/", 1)[1])["Body"].read()
            assert hashlib.sha256(body).hexdigest() == rec.checksum                  # в хранилище лежит ровно то, что скачано
    ins = f.clients["viewer"][0].get(f"/api/jobs/{f.job_id}/insights").json()
    assert ins["replication"]["replicated"] == 10 and ins["replication"]["errors"] == 0
    assert "access" not in str(ins) and "secret" not in str(ins["replication"]["config"])
