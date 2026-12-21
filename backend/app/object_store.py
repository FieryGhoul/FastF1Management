"""Private S3 storage with immutable, checksum-addressed writes."""
from __future__ import annotations

import hashlib
from datetime import datetime
from io import BytesIO

import boto3
from botocore.config import Config

from .config import get_settings
from .database import S3Object


class ObjectStore:
    def __init__(self) -> None:
        settings = get_settings()
        self.bucket, self.prefix, self.expiry = settings.s3_bucket, settings.s3_prefix.strip("/"), settings.s3_presign_seconds
        self.client = boto3.client("s3", region_name=settings.s3_region, endpoint_url=settings.s3_endpoint_url, config=Config(signature_version="s3v4"))

    def put(self, db, *, namespace: str, data: bytes, content_type: str, source_updated_at: datetime | None = None, schema_version: int = 1) -> S3Object:
        digest = hashlib.sha256(data).hexdigest()
        key = f"{self.prefix}/{namespace.strip('/')}/{digest[:2]}/{digest}"
        existing = db.query(S3Object).filter_by(object_key=key).one_or_none()
        if existing:
            return existing
        self.client.put_object(Bucket=self.bucket, Key=key, Body=BytesIO(data), ContentType=content_type, ServerSideEncryption="AES256", Metadata={"sha256": digest})
        row = S3Object(bucket=self.bucket, object_key=key, sha256=digest, byte_size=len(data), content_type=content_type, source_updated_at=source_updated_at, schema_version=schema_version)
        db.add(row)
        db.flush()
        return row

    def read(self, row: S3Object) -> bytes:
        data = self.client.get_object(Bucket=row.bucket, Key=row.object_key)["Body"].read()
        if len(data) != row.byte_size or hashlib.sha256(data).hexdigest() != row.sha256:
            raise ValueError(f"Object integrity check failed for {row.object_key}")
        return data

    def presigned_get_url(self, row: S3Object) -> str:
        return self.client.generate_presigned_url("get_object", Params={"Bucket": row.bucket, "Key": row.object_key}, ExpiresIn=self.expiry)
