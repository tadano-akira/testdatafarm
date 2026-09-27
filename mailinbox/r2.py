"""R2(S3互換API)から受信メールを読み出すクライアント。キーは tdf-mail-inbox バケット限定のものを使う。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Protocol

from django.conf import settings

INBOX_PREFIX = "inbox/"


@dataclass(frozen=True)
class PendingObject:
    key: str
    size: int


@dataclass(frozen=True)
class FetchedObject:
    key: str
    body: bytes
    metadata: dict[str, str]  # Worker が付けたメタデータ(receipt_id, envelope_from, envelope_to, received_at, raw_size)


class InboxStore(Protocol):
    def list_pending(self, limit: int) -> Iterator[PendingObject]: ...

    def fetch(self, key: str) -> FetchedObject: ...

    def delete(self, key: str) -> None: ...


class R2InboxStore:
    def __init__(self):
        import boto3
        from botocore.config import Config

        self.bucket = settings.R2_BUCKET
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.R2_ENDPOINT_URL,
            aws_access_key_id=settings.R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=10, read_timeout=60),
        )

    def list_pending(self, limit: int) -> Iterator[PendingObject]:
        token = None
        returned = 0
        while returned < limit:
            kwargs = {"Bucket": self.bucket, "Prefix": INBOX_PREFIX, "MaxKeys": min(1000, limit - returned)}
            if token:
                kwargs["ContinuationToken"] = token
            resp = self.client.list_objects_v2(**kwargs)
            for item in resp.get("Contents", []):
                returned += 1
                yield PendingObject(key=item["Key"], size=item["Size"])
            if not resp.get("IsTruncated"):
                return
            token = resp["NextContinuationToken"]

    def fetch(self, key: str) -> FetchedObject:
        resp = self.client.get_object(Bucket=self.bucket, Key=key)
        return FetchedObject(key=key, body=resp["Body"].read(), metadata={k.lower(): v for k, v in resp.get("Metadata", {}).items()})

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def is_configured() -> bool:
    return bool(settings.R2_ENDPOINT_URL and settings.R2_ACCESS_KEY_ID and settings.R2_SECRET_ACCESS_KEY and settings.R2_BUCKET)


def get_store() -> InboxStore:
    return R2InboxStore()
