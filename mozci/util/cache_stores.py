# -*- coding: utf-8 -*-
import email.utils
import os
import pickle
import re
import shutil
import tarfile
import tempfile
import threading
from compression import zstd
from datetime import datetime, timezone

import taskcluster
from cachy.contracts.store import Store
from cachy.serializers import Serializer
from cachy.stores import FileStore, NullStore  # noqa
from loguru import logger

from mozci.util.req import get_session
from mozci.util.taskcluster import get_taskcluster_options


def extract_tar_zst(path, dest):
    with zstd.ZstdFile(path) as reader:
        with tarfile.open(mode="r|", fileobj=reader) as tar:
            tar.extractall(dest)


class SeededFileStore(FileStore):
    RESEED_KEY = "mozci:SeededFileStore:reseed"

    def __init__(self, config):
        """A FileStore instance that allows pre-seeding the cache from an archive
        downloaded from a URL.

        Example configuration:

            file = {
                driver = "seeded-file",
                path = "/path/to/cache",
                url = "https://example.com/cache.tar.gz"
            }

        Configuration can include:

            path: Path on the local file system to store the cache.
            url: Where to download the preseed data from.
            archive_relpath: Path within the archive pointing to the root of the cache data.
            reseed_interval: Time in minutes after which the data will be
                              seeded again (defaults to no reseeding).

        Supported archive formats include `.zip`, `.tar`, `.tar.gz`, `.tar.bz2` or `.tar.zst`.
        """
        self._url = config["url"]
        self._reseed_interval = config.get("reseed_interval", 0)
        self._archive_relpath = config.get("archive_relpath")

        kwargs = {
            "directory": config["path"],
        }
        if "hash_type" in config:
            kwargs["hash_type"] = config["hash_type"]

        super(SeededFileStore, self).__init__(**kwargs)

    def seed(self):
        """Download and extract the seed data to the cache directory."""
        logger.info(
            f"Seeding mozci cache at {self._directory} with contents from {self._url}"
        )
        self._create_cache_directory(self._directory)

        filename = self._url.split("/")[-1]
        with get_session().get(self._url, stream=True) as r:
            r.raise_for_status()

            with tempfile.TemporaryDirectory() as tempdir:
                with tempfile.NamedTemporaryFile(suffix=filename) as fh:
                    shutil.copyfileobj(r.raw, fh)
                    fh.flush()

                    if filename.endswith(".tar.zst"):
                        extract_tar_zst(fh.name, tempdir)
                    else:
                        shutil.unpack_archive(fh.name, tempdir)

                path = tempdir
                if self._archive_relpath:
                    path = os.path.join(tempdir, self._archive_relpath)

                shutil.copytree(path, self._directory, dirs_exist_ok=True)

        # Make sure we don't reseed again for another 'reseed_interval' minutes.
        self.put(self.RESEED_KEY, False, self._reseed_interval)

    def get(self, key):
        reseed = super(SeededFileStore, self).get(self.RESEED_KEY)
        if reseed is None:
            self.seed()

        return super(SeededFileStore, self).get(key)


class RenewingFileStore(FileStore):
    def __init__(self, config, retention):
        """A FileStore instance that renews items in the cache when they are
        accessed again.
        """
        kwargs = {
            "directory": config["path"],
        }
        if "hash_type" in config:
            kwargs["hash_type"] = config["hash_type"]

        self.retention = retention

        super(RenewingFileStore, self).__init__(**kwargs)

    def get(self, key):
        value = super(RenewingFileStore, self).get(key)
        if value is None:
            return None

        self.put(key, value, self.retention)
        return value


def get_s3_credentials(bucket, prefix):
    auth = taskcluster.Auth(get_taskcluster_options())
    response = auth.awsS3Credentials("read-write", bucket, prefix)
    return response["credentials"]


# The expiry date in the x-amz-expiration header, e.g.
# 'expiry-date="Tue, 02 Mar 2027 00:00:00 GMT", rule-id="cleanup"'.
EXPIRY_DATE_RE = re.compile(r'expiry-date="([^"]+)"')

S3_CLIENTS_LOCK = threading.Lock()
S3_CLIENTS = {}


def get_s3_client(bucket, prefix):
    import boto3

    with S3_CLIENTS_LOCK:
        if (bucket, prefix) not in S3_CLIENTS:
            credentials = get_s3_credentials(bucket, prefix)
            S3_CLIENTS[(bucket, prefix)] = boto3.client(
                "s3",
                aws_access_key_id=credentials["accessKeyId"],
                aws_secret_access_key=credentials["secretAccessKey"],
                aws_session_token=credentials["sessionToken"],
            )

        return S3_CLIENTS[(bucket, prefix)]


def destroy_s3_client(bucket, prefix):
    with S3_CLIENTS_LOCK:
        del S3_CLIENTS[(bucket, prefix)]


class S3Store(Store):
    def __init__(self, config):
        """A Store instance that stores items in S3."""
        self._bucket = config["bucket"]
        self._prefix = config["prefix"]

    @property
    def _client(self):
        return get_s3_client(self._bucket, self._prefix)

    def _key(self, key):
        return os.path.join(self._prefix, key)

    def _retry_if_expired(self, op):
        import botocore

        try:
            return op()
        except botocore.exceptions.ClientError:
            destroy_s3_client(self._bucket, self._prefix)
            return op()

    def _forget(self, key):
        self._client.delete_object(Bucket=self._bucket, Key=self._key(key))
        # Should return False if the item was not present in the cache, but we
        # don't care.
        return True

    def forget(self, key):
        return self._retry_if_expired(lambda: self._forget(key))

    def _get(self, key):
        import botocore

        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self._key(key))
        except botocore.exceptions.ClientError as ex:
            if ex.response["Error"]["Code"] in ("404", "NoSuchKey"):
                return None
            raise

        try:
            value = self.unserialize(response["Body"].read())
        except Exception:
            # The object is broken, let's delete it.
            self.forget(key)
            return None

        if self._expires_soon(response):
            self._renew(key, response.get("Metadata", {}))

        return value

    @staticmethod
    def _expires_soon(response):
        """Whether less than half of the lifetime of an object is left, according to
        the expiration rule of the bucket that applies to it (objects without one
        never expire)."""
        match = EXPIRY_DATE_RE.search(response.get("Expiration", ""))
        if match is None:
            return False
        expiry_date = email.utils.parsedate_to_datetime(match.group(1))
        last_modified = response["LastModified"]
        renewal_date = last_modified + (expiry_date - last_modified) / 2
        return datetime.now(timezone.utc) >= renewal_date

    def _renew(self, key, metadata):
        """Copy the object onto itself to extend its expiration."""
        # Change its metadata, or Amazon will complain.
        metadata["id"] = "1" if metadata.get("id") == "0" else "0"

        self._client.copy_object(
            Bucket=self._bucket,
            CopySource={"Bucket": self._bucket, "Key": self._key(key)},
            Key=self._key(key),
            Metadata=metadata,
            MetadataDirective="REPLACE",
        )

    def get(self, key):
        return self._retry_if_expired(lambda: self._get(key))

    def _put(self, key, value):
        self._client.put_object(
            Body=self.serialize(value), Bucket=self._bucket, Key=self._key(key)
        )

    def put(self, key, value, minutes):
        self._retry_if_expired(lambda: self._put(key, value))


class CompressedPickleSerializer(Serializer):
    # Compressing with higher levels is several times slower (e.g. 6x for 22), for
    # data which is less than 10% smaller.
    DEFAULT_LEVEL = 15

    def __init__(self, level=DEFAULT_LEVEL):
        self.level = level

    def serialize(self, data):
        return zstd.compress(pickle.dumps(data), level=self.level)

    def unserialize(self, data):
        return pickle.loads(zstd.decompress(data))
