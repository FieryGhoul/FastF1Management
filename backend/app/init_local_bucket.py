"""Create the local S3-compatible development bucket if it is absent."""
import time

from botocore.exceptions import ClientError, EndpointConnectionError

from .object_store import ObjectStore


def main():
    store = ObjectStore()
    for attempt in range(30):
        try:
            try:
                store.client.head_bucket(Bucket=store.bucket)
            except ClientError as error:
                code = str(error.response.get("Error", {}).get("Code", ""))
                if code not in {"404", "NoSuchBucket", "NotFound"}:
                    raise
                params = {"Bucket": store.bucket}
                region = store.client.meta.region_name
                if region != "us-east-1":
                    params["CreateBucketConfiguration"] = {"LocationConstraint": region}
                store.client.create_bucket(**params)
            print("Local object bucket is ready")
            return
        except EndpointConnectionError:
            if attempt == 29:
                raise
            time.sleep(1)
        except ClientError as error:
            code = str(error.response.get("Error", {}).get("Code", ""))
            if code not in {"500", "503", "InternalError", "ServiceUnavailable"} or attempt == 29:
                raise
            time.sleep(1)


if __name__ == "__main__":
    main()
