# -*- coding: utf-8 -*-
"""腾讯云函数（SCF）入口。

每天定时跑一次：拉估值+行情 -> 生成看板 -> 上传 COS -> 推送微信。
云函数只有 /tmp 可写，历史快照存在 COS 的 _state/history.json 里，用来做缓冲带判断。
"""
import os
import sys
import json
import time
import hmac
import hashlib
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import thermometer as T  # noqa: E402

TMP = "/tmp"
T.CONFIG_PATH = os.path.join(BASE, "config.json")
T.DATA_PATH = os.path.join(TMP, "data.json")
T.HISTORY_PATH = os.path.join(TMP, "history.json")
T.HTML_PATH = os.path.join(TMP, "dashboard.html")

STATE_KEY = "_state/history.json"


def _host():
    return "%s.cos.%s.myqcloud.com" % (os.environ["COS_BUCKET"], os.environ["COS_REGION"])


def cos_put(key, data, content_type):
    """用 COS v5 签名直传，不依赖 SDK。"""
    sid = os.environ["COS_SECRET_ID"]
    skey = os.environ["COS_SECRET_KEY"]
    host = _host()
    now = int(time.time())
    sign_time = "%d;%d" % (now - 60, now + 3600)
    key_time = sign_time
    sign_key = hmac.new(skey.encode(), key_time.encode(), hashlib.sha1).hexdigest()
    http_string = "put\n/%s\n\nhost=%s\n" % (key, host)
    string_to_sign = "sha1\n%s\n%s\n" % (key_time, hashlib.sha1(http_string.encode()).hexdigest())
    signature = hmac.new(sign_key.encode(), string_to_sign.encode(), hashlib.sha1).hexdigest()
    auth = ("q-sign-algorithm=sha1&q-ak=%s&q-sign-time=%s&q-key-time=%s"
            "&q-header-list=host&q-url-param-list=&q-signature=%s"
            % (sid, sign_time, key_time, signature))
    req = urllib.request.Request(
        "https://%s/%s" % (host, key), data=data, method="PUT",
        headers={"Authorization": auth, "Content-Type": content_type,
                 "Content-Disposition": "inline", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def cos_get_public(key):
    """桶是公有读，直接下载；没有就返回 None。"""
    try:
        with urllib.request.urlopen("https://%s/%s" % (_host(), key), timeout=20) as r:
            return r.read()
    except Exception:
        return None


def main_handler(event, context):
    log = []
    # 1. 取回上次的快照（缓冲带要用「上一次的档位」）
    raw = cos_get_public(STATE_KEY)
    if raw:
        with open(T.HISTORY_PATH, "wb") as f:
            f.write(raw)
        log.append("已取回历史快照")
    else:
        log.append("无历史快照，首次运行")

    # 2. 跑主流程（不带 --no-push 就会推送微信）
    sys.argv = ["thermometer.py"]
    try:
        T.main()
        log.append("生成完成")
    except SystemExit as e:
        return {"ok": False, "log": log + ["主流程退出：%s" % e]}
    except Exception as e:
        return {"ok": False, "log": log + ["异常：%r" % e]}

    # 3. 上传看板 + 快照
    upload_ok = True
    try:
        with open(T.HTML_PATH, "rb") as f:
            cos_put("index.html", f.read(), "text/html; charset=utf-8")
        log.append("已上传 index.html")
    except Exception as e:
        upload_ok = False
        log.append("上传看板失败：%r" % e)

    # 上传失败时直接推微信告警，避免网站悄悄挂掉没人知道
    if not upload_ok:
        try:
            T.push_wechat(
                T.load_config(),
                "⚠️ 网站更新失败\n"
                "看板没能上传到腾讯云 COS，网站现在是旧数据或打不开。\n\n"
                "常见原因：账户欠费、密钥失效、网络异常。\n"
                "请到 https://console.cloud.tencent.com/expense 查看余额。\n\n"
                "错误信息：%s" % str(log[-1])[:200],
                "告警")
        except Exception:
            pass

    try:
        with open(T.HISTORY_PATH, "rb") as f:
            cos_put(STATE_KEY, f.read(), "application/json")
        log.append("已保存历史快照")
    except Exception as e:
        log.append("保存快照失败：%r" % e)

    return {"ok": True, "log": log}
