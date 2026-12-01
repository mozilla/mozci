# -*- coding: utf-8 -*-

import copy
import email.utils
import pickle
import platform
import time
from compression import zstd
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import botocore
import pytest
import responses

import mozci
from mozci.configuration import CustomCacheManager
from mozci.util.cache_stores import (
    CompressedPickleSerializer,
    RenewingFileStore,
    S3Store,
    SeededFileStore,
)

here = Path(__file__).resolve().parent
IS_WINDOWS = "windows" in platform.system().lower()


@pytest.fixture
def archive_response():
    archive_dir = here / "files" / "cache_archives"

    def callback(resp):
        resp.callback_processd = True

        name = resp.url.split("/")[-1]
        fh = open(archive_dir / name, "rb")
        resp.raw = fh

        return resp

    with responses.RequestsMock(response_callback=callback) as rsps:
        yield rsps


@pytest.mark.parametrize("archive_name", ["cache.tar"])
@pytest.mark.skipif(IS_WINDOWS, reason="Does not pass on windows")
def test_seeded_file_store_download_and_extract(tmpdir, archive_response, archive_name):
    archive_response.add(responses.GET, f"https://example.com/{archive_name}")

    path = tmpdir.mkdir("cache")
    config = {
        "path": path.strpath,
        "url": f"https://example.com/{archive_name}",
        "reseed_interval": 1440,
        "archive_relpath": "cache",
    }
    fs = SeededFileStore(config)
    assert fs.get("foo") is None
    assert path.join("foo").check()
    assert path.join("bar").check()


def test_renewing_file_store(tmpdir, monkeypatch):
    path = tmpdir.mkdir("cache")
    config = {
        "path": path.strpath,
    }
    fs = RenewingFileStore(config, 1)

    cur_time = time.time()

    def mock_time():
        return cur_time

    monkeypatch.setattr(time, "time", mock_time)

    # The cache is empty at first.
    assert fs.get("foo") is None

    # Store an element in the cache with a retention of one minute.
    fs.put("foo", "bar", 1)
    assert fs.get("foo") == "bar"

    # Mock time to make the cache think one minute has passed.
    cur_time += 60

    # The item expired, so it won't be in the cache anymore.
    assert fs.get("foo") is None

    # Store an element in the cache with a retention of one minute.
    fs.put("foo", "bar", 1)
    assert fs.get("foo") == "bar"

    # Mock time to make the cache think thirty seconds have passed.
    cur_time += 30

    # The item is still in the cache, since only thirty seconds have passed.
    assert fs.get("foo") == "bar"

    # Mock time to make the cache think fourty-five seconds have passed.
    cur_time += 45

    # The item is still in the cache, as we renewed its expiration when we
    # accessed it after 30 seconds.
    assert fs.get("foo") == "bar"

    # Mock time to make the cache think one minute has passed.
    cur_time += 60

    # The item expired, so it won't be in the cache anymore.
    assert fs.get("foo") is None


@pytest.mark.parametrize("lifecycle", [True, False])
def test_s3_store(monkeypatch, lifecycle):
    s3_data = {}
    s3_metadata = {}
    s3_last_modified = {}
    copy_calls = 0
    get_credentials_calls = 0
    delete_calls = 0
    expire_token = False
    # The lifetime of objects in the bucket, when it has an expiration rule.
    lifetime = timedelta(days=90)

    def mock_client(t, aws_access_key_id, aws_secret_access_key, aws_session_token):
        assert t == "s3"
        assert aws_access_key_id == "aws_access_key_id"
        assert aws_secret_access_key == "aws_secret_access_key"
        assert aws_session_token == "aws_session_token"

        class Response:
            def __init__(self, data):
                self.data = data

            def read(self):
                return self.data

        class Client:
            def put_object(self, Body, Bucket, Key):
                assert Bucket == "myBucket"
                assert Key == "data/mozci_cache/foo"
                s3_data[(Bucket, Key)] = Body
                s3_last_modified[(Bucket, Key)] = datetime.now(timezone.utc)

            def copy_object(self, Bucket, CopySource, Key, Metadata, MetadataDirective):
                nonlocal copy_calls
                assert Bucket == "myBucket"
                assert Key == "data/mozci_cache/foo"
                assert CopySource["Bucket"] == "myBucket"
                assert CopySource["Key"] == "data/mozci_cache/foo"
                if (Bucket, Key) in s3_metadata:
                    assert Metadata != s3_metadata[(Bucket, Key)]
                assert MetadataDirective == "REPLACE"
                s3_metadata[(Bucket, Key)] = copy.deepcopy(Metadata)
                s3_last_modified[(Bucket, Key)] = datetime.now(timezone.utc)

                copy_calls += 1

            def get_object(self, Bucket, Key):
                nonlocal expire_token
                assert Bucket == "myBucket"
                assert Key == "data/mozci_cache/foo"

                if expire_token:
                    expire_token = False
                    raise botocore.exceptions.ClientError(
                        {"Error": {"Code": "ExpiredToken"}}, "GetObject"
                    )

                if (Bucket, Key) not in s3_data:
                    raise botocore.exceptions.ClientError(
                        {"Error": {"Code": "NoSuchKey"}}, "GetObject"
                    )

                last_modified = s3_last_modified[(Bucket, Key)]
                response = {
                    "Body": Response(s3_data[(Bucket, Key)]),
                    "Metadata": copy.deepcopy(s3_metadata.get((Bucket, Key), {})),
                    "LastModified": last_modified,
                }
                if lifecycle:
                    expiry_date = email.utils.format_datetime(
                        last_modified + lifetime, usegmt=True
                    )
                    response["Expiration"] = (
                        f'expiry-date="{expiry_date}", rule-id="cleanup"'
                    )
                return response

            def delete_object(self, Bucket, Key):
                nonlocal delete_calls
                assert Bucket == "myBucket"
                assert Key == "data/mozci_cache/foo"

                del s3_data[(Bucket, Key)]
                s3_metadata.pop((Bucket, Key), None)

                delete_calls += 1

                return {}

        return Client()

    monkeypatch.setattr(boto3, "client", mock_client)
    # Don't reuse the clients created by other tests.
    monkeypatch.setattr(mozci.util.cache_stores, "S3_CLIENTS", {})

    def mock_get_s3_credentials(bucket, prefix):
        nonlocal get_credentials_calls
        get_credentials_calls += 1

        assert bucket == "myBucket"
        assert prefix == "data/mozci_cache/"
        return {
            "accessKeyId": "aws_access_key_id",
            "secretAccessKey": "aws_secret_access_key",
            "sessionToken": "aws_session_token",
        }

    monkeypatch.setattr(
        mozci.util.cache_stores, "get_s3_credentials", mock_get_s3_credentials
    )

    def age(days):
        """Make the object look like it was last modified `days` days ago."""
        s3_last_modified[("myBucket", "data/mozci_cache/foo")] = datetime.now(
            timezone.utc
        ) - timedelta(days=days)

    config = {
        "bucket": "myBucket",
        "prefix": "data/mozci_cache/",
    }
    fs = S3Store(config)

    assert get_credentials_calls == 0

    # The cache is empty at first.
    assert fs.get("foo") is None
    assert get_credentials_calls == 1

    # Store an element in the cache. It is not renewed while more than half of its
    # lifetime is left.
    fs.put("foo", "bar", 1)
    assert fs.get("foo") == "bar"
    age(44)
    assert fs.get("foo") == "bar"
    assert copy_calls == 0
    assert get_credentials_calls == 1

    # It is renewed when less than half of its lifetime is left, if it expires.
    age(46)
    assert fs.get("foo") == "bar"
    assert copy_calls == (1 if lifecycle else 0)
    assert fs.get("foo") == "bar"
    assert copy_calls == (1 if lifecycle else 0)

    # Renew it again, to check that its metadata changes each time.
    age(46)
    assert fs.get("foo") == "bar"
    assert copy_calls == (2 if lifecycle else 0)

    # Re-request AWS credentials if they expired.
    expire_token = True
    assert fs.get("foo") == "bar"
    assert get_credentials_calls == 2

    # Delete object if the stored data is broken.
    s3_data[("myBucket", "data/mozci_cache/foo")] = "goo"
    assert fs.get("foo") is None
    assert delete_calls == 1
    assert copy_calls == (2 if lifecycle else 0)

    # Store an element in the cache.
    fs.put("foo", "bar", 1)
    assert fs.get("foo") == "bar"
    assert get_credentials_calls == 2

    # Forget an element.
    fs.forget("foo")
    assert delete_calls == 2
    assert fs.get("foo") is None


@pytest.mark.parametrize("level", [None, 3])
def test_compressed_pickle_serializer_level(level):
    cache_config = {"serializer": "compressedpickle"}
    if level is not None:
        cache_config["compression_level"] = level
    manager = CustomCacheManager(cache_config)
    serializer = manager._serializer
    assert isinstance(serializer, CompressedPickleSerializer)
    assert serializer.level == (15 if level is None else level)

    value = {"a": list(range(1000))}
    data = serializer.serialize(value)
    assert data == zstd.compress(pickle.dumps(value), level=serializer.level)
    assert serializer.unserialize(data) == value
