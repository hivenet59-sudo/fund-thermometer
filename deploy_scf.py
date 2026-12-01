# -*- coding: utf-8 -*-
"""把基金温度计部署成腾讯云函数（SCF），并加上每天 18:20 的定时触发器。

凭证读自 cos_env.txt（本地文件，不进 git）。
用法：python deploy_scf.py
"""
import base64
import json
import os
import sys

from tencentcloud.common import credential
from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException
from tencentcloud.scf.v20180416 import models, scf_client

REGION = os.environ.get("SCF_REGION", "ap-hongkong")
FUNC = "fund-thermometer"
HANDLER = "scf_main.main_handler"
RUNTIMES = ["Python3.10", "Python3.9", "Python3.7"]


def load_env():
    env = {}
    with open("cos_env.txt", "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def main():
    env = load_env()
    cred = credential.Credential(env["COS_SECRET_ID"], env["COS_SECRET_KEY"])
    client = scf_client.ScfClient(cred, REGION)

    push = ""
    if os.path.exists("push_token.txt"):
        with open("push_token.txt", "r", encoding="utf-8") as f:
            push = f.read().strip()

    variables = {
        "COS_SECRET_ID": env["COS_SECRET_ID"],
        "COS_SECRET_KEY": env["COS_SECRET_KEY"],
        "COS_REGION": env.get("COS_REGION", "ap-hongkong"),
        "COS_BUCKET": env["COS_BUCKET"],
    }
    if push:
        variables["PUSH_TOKEN"] = push

    with open("scf_package.zip", "rb") as f:
        zip_b64 = base64.b64encode(f.read()).decode()

    # 1. 建函数（已存在则更新代码与配置）
    created = False
    for rt in RUNTIMES:
        req = models.CreateFunctionRequest()
        req.from_json_string(json.dumps({
            "FunctionName": FUNC,
            "Runtime": rt,
            "Handler": HANDLER,
            "Code": {"ZipFile": zip_b64},
            "MemorySize": 256,
            "Timeout": 300,
            "Description": "基金温度计：每日刷新数据并上传网站",
            "Environment": {"Variables": [{"Key": k, "Value": v} for k, v in variables.items()]},
        }))
        try:
            client.CreateFunction(req)
            print("已创建函数（运行时 %s）" % rt)
            created = True
            break
        except TencentCloudSDKException as e:
            msg = str(e)
            if ("exist" in msg.lower()) or ("已存在" in msg) or (getattr(e, "code", "") or "").startswith("ResourceInUse"):
                print("函数已存在，更新代码与配置")
                break
            print("创建失败（%s）：%s" % (rt, msg))
    else:
        print("所有运行时都创建失败")
        sys.exit(1)

    if not created:
        upd = models.UpdateFunctionCodeRequest()
        upd.from_json_string(json.dumps({"FunctionName": FUNC, "ZipFile": zip_b64}))
        client.UpdateFunctionCode(upd)
        cfg = models.UpdateFunctionConfigurationRequest()
        cfg.from_json_string(json.dumps({
            "FunctionName": FUNC,
            "MemorySize": 256,
            "Timeout": 300,
            "Environment": {"Variables": [{"Key": k, "Value": v} for k, v in variables.items()]},
        }))
        client.UpdateFunctionConfiguration(cfg)
        print("代码与配置已更新")

    # 2. 定时触发器（每天 18:20，SCF cron 7 段：秒 分 时 日 月 周 年）
    trig = models.CreateTriggerRequest()
    trig.from_json_string(json.dumps({
        "FunctionName": FUNC,
        "TriggerName": "daily-refresh",
        "Type": "timer",
        "TriggerDesc": "0 20 18 * * * *",
    }))
    try:
        client.CreateTrigger(trig)
        print("已添加定时触发器：每天 18:20")
    except TencentCloudSDKException as e:
        print("触发器：%s" % e)

    # 3. 立刻跑一次验证
    inv = models.InvokeRequest()
    inv.from_json_string(json.dumps({"FunctionName": FUNC, "InvocationType": "RequestResponse"}))
    r = client.Invoke(inv)
    try:
        res = json.loads(r.Result.Ret)
        print("调用结果：%s" % json.dumps(res, ensure_ascii=False)[:600])
    except Exception:
        print("调用返回：%s" % str(r.Result.Ret)[:600])


if __name__ == "__main__":
    main()
