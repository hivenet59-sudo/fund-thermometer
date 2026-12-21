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


def wait_active(client, tries=45):
    """等函数状态变成 Active（正常）。创建/更新后立刻发下一个请求会失败。"""
    import time
    for _ in range(tries):
        try:
            q = models.GetFunctionRequest()
            q.from_json_string(json.dumps({"FunctionName": FUNC}))
            st = client.GetFunction(q).Status
            if st == "Active":
                return True
            if _ % 5 == 0:
                print("等待函数就绪（当前 %s）..." % st)
        except TencentCloudSDKException:
            pass
        time.sleep(3)
    print("等待超时，继续尝试")
    return False


def _retry(fn, label, tries=10):
    """操作撞上「函数忙」时自动重试。"""
    import time
    for i in range(tries):
        try:
            return fn()
        except TencentCloudSDKException as e:
            msg = str(e)
            if "Updating" in msg or "Creating" in msg or "Running" in msg or "无法进行此操作" in msg:
                time.sleep(4)
                continue
            raise
    print("%s：多次重试仍失败" % label)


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
        tokens = []
        with open("push_token.txt", "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):   # 跳过模板注释行
                    continue
                tokens.extend(t.strip() for t in line.split(",") if t.strip())
        push = ",".join(tokens)
        print("解析到 %d 个推送 token" % len(tokens))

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

    wait_active(client)

    if not created:
        upd = models.UpdateFunctionCodeRequest()
        upd.from_json_string(json.dumps({"FunctionName": FUNC, "ZipFile": zip_b64}))
        _retry(lambda: client.UpdateFunctionCode(upd), "更新代码")
        wait_active(client)

        cfg = models.UpdateFunctionConfigurationRequest()
        cfg.from_json_string(json.dumps({
            "FunctionName": FUNC,
            "MemorySize": 256,
            "Timeout": 300,
            "Environment": {"Variables": [{"Key": k, "Value": v} for k, v in variables.items()]},
        }))
        _retry(lambda: client.UpdateFunctionConfiguration(cfg), "更新配置")
        wait_active(client)
        print("代码与配置已更新")

    wait_active(client)

    # 3. 定时触发器（SCF cron 7 段：秒 分 时 日 月 周 年）
    # 蛋卷的估值数据有时晚上才更新，所以一天排三场：18:20、21:20、22:40
    triggers = [
        ("daily-refresh", "0 20 18 * * * *"),
        ("daily-refresh-2120", "0 20 21 * * * *"),
        ("daily-refresh-2240", "0 40 22 * * * *"),
    ]
    for tname, tcron in triggers:
        trig = models.CreateTriggerRequest()
        trig.from_json_string(json.dumps({
            "FunctionName": FUNC,
            "TriggerName": tname,
            "Type": "timer",
            "TriggerDesc": tcron,
        }))
        wait_active(client)
        try:
            _retry(lambda: client.CreateTrigger(trig), "添加触发器")
            print("已添加定时触发器：%s (%s)" % (tname, tcron))
        except TencentCloudSDKException as e:
            msg = str(e)
            if "exist" in msg.lower() or "已存在" in msg:
                print("定时触发器已存在，跳过：%s" % tname)
            else:
                print("触发器 %s：%s" % (tname, e))

    # 4. 立刻跑一次验证
    wait_active(client)
    inv = models.InvokeRequest()
    inv.from_json_string(json.dumps({"FunctionName": FUNC, "InvocationType": "RequestResponse"}))
    r = _retry(lambda: client.Invoke(inv), "调用函数")
    if r is None:
        print("调用失败，请稍后在控制台手动测试")
        return
    print("调用返回：%s" % r.to_json_string()[:800])


if __name__ == "__main__":
    main()
