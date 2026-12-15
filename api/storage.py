"""Private Cloudflare R2 storage adapter. Render remains the processing host."""
import os
import mimetypes
from functools import lru_cache

def is_configured():
    required = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
    return all(os.environ.get(k) for k in required)

@lru_cache(maxsize=1)
def _client():
    import boto3
    account = os.environ["R2_ACCOUNT_ID"]
    endpoint = os.environ.get("R2_ENDPOINT_URL") or f"https://{account}.r2.cloudflarestorage.com"
    return boto3.client(
        "s3", endpoint_url=endpoint,
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )

def upload_and_sign(path, job_id, filename):
    if not is_configured():
        raise RuntimeError("R2 is not configured")
    bucket = os.environ["R2_BUCKET_NAME"]
    key = f"jobs/{job_id}/{filename}"
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    client = _client()
    client.upload_file(path, bucket, key, ExtraArgs={"ContentType": content_type})
    # HEAD verifies that the uploaded object exists and has the expected size.
    local_size = os.path.getsize(path)
    head = client.head_object(Bucket=bucket, Key=key)
    if int(head.get("ContentLength", -1)) != local_size:
        raise RuntimeError("R2 object size verification failed")
    expiry = int(os.environ.get("R2_PRESIGNED_URL_EXPIRY", "3600"))
    expiry = min(max(expiry, 60), 604800)
    return client.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key,
        "ResponseContentDisposition": f'attachment; filename="{filename.replace(chr(34), "")}"'},
        ExpiresIn=expiry,
    )
