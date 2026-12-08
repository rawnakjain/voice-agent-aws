"""Verify the AWS S3 configuration used for call recordings.

Run:
    python check_s3.py

This checks credentials, bucket access, and PutObject permission by writing
and deleting a small object under the configured prefix. It never prints
credentials.
"""

from __future__ import annotations

import sys
import uuid

from recorder import S3Config


def main() -> int:
    try:
        config = S3Config.from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: {exc}")
        return 1

    print(f"bucket: {config.bucket}")
    print(f"region: {config.region}")
    print(f"prefix: {config.prefix or '(none)'}")
    print(f"endpoint: {config.endpoint_url or 'AWS default'}")
    print(f"path-style: {config.force_path_style}")
    print("credentials: configured")

    client = config.client()
    try:
        client.head_bucket(Bucket=config.bucket)
        print("head_bucket: ok")
    except Exception as exc:  # noqa: BLE001
        print(f"head_bucket: FAIL ({type(exc).__name__}: {exc})")
        print(
            "Check that the bucket name and region are correct and the IAM "
            "principal has s3:ListBucket."
        )
        return 1

    key = f"{config.prefix}_healthcheck/{uuid.uuid4()}.txt"
    body = b"livekit call recorder healthcheck"
    try:
        client.put_object(
            Bucket=config.bucket,
            Key=key,
            Body=body,
            ContentType="text/plain",
        )
        print("put_object: ok")
    except Exception as exc:  # noqa: BLE001
        print(f"put_object: FAIL ({type(exc).__name__}: {exc})")
        print(
            "The IAM principal needs s3:PutObject on "
            f"arn:aws:s3:::{config.bucket}/{config.prefix}*"
        )
        return 1

    try:
        received = client.get_object(Bucket=config.bucket, Key=key)["Body"].read()
        if received != body:
            print("get_object: FAIL (body mismatch)")
            return 1
        print("get_object: ok")
    except Exception as exc:  # noqa: BLE001
        print(f"get_object: FAIL ({type(exc).__name__}: {exc})")
        return 1
    finally:
        try:
            client.delete_object(Bucket=config.bucket, Key=key)
            print("delete_object: ok")
        except Exception as exc:  # noqa: BLE001
            print(f"delete_object: warning ({type(exc).__name__}: {exc})")

    print("S3 recording configuration is ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
