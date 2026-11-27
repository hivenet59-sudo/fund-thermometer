# -*- coding: utf-8 -*-
"""把 dashboard.html 作为 index.html 上传到腾讯云 COS 静态网站。

需要环境变量（在 GitHub Secrets 配置）：
  COS_SECRET_ID   —— 腾讯云 API 密钥 SecretId
  COS_SECRET_KEY  —— 腾讯云 API 密钥 SecretKey
  COS_REGION      —— 存储桶地域，如 ap-guangzhou
  COS_BUCKET      —— 存储桶名，形如 fund-dashboard-1250000000
"""
import os
import sys


def main():
    secret_id = os.environ.get("COS_SECRET_ID", "").strip()
    secret_key = os.environ.get("COS_SECRET_KEY", "").strip()
    region = os.environ.get("COS_REGION", "").strip()
    bucket = os.environ.get("COS_BUCKET", "").strip()

    missing = [k for k, v in [("COS_SECRET_ID", secret_id), ("COS_SECRET_KEY", secret_key),
                              ("COS_REGION", region), ("COS_BUCKET", bucket)] if not v]
    if missing:
        print("缺少环境变量: %s" % ", ".join(missing))
        sys.exit(1)

    from qcloud_cos import CosConfig, CosS3Client
    config = CosConfig(Region=region, SecretId=secret_id, SecretKey=secret_key)
    client = CosS3Client(config)

    with open("dashboard.html", "rb") as fp:
        data = fp.read()

    client.put_object(
        Bucket=bucket,
        Body=data,
        Key="index.html",
        ContentType="text/html; charset=utf-8",
        ContentDisposition="inline",
        CacheControl="no-cache",
    )
    print("已上传 dashboard.html -> cos://%s/index.html (%s)" % (bucket, region))


if __name__ == "__main__":
    main()
