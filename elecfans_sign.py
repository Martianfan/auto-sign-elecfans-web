#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电子技术论坛 (bbs.elecfans.com) 每日自动签到
插件：Discuz! dsu_paulsign（每日签到）

设计要点：
- 只用 Python 标准库，零第三方依赖。本机有 WDAC 代码完整性策略会拦截未签名的
  .pyd（之前 jiter 就踩过），requests / charset_normalizer 带 C 扩展，故改用 urllib。
- 每次运行先 GET 签到页拿真实 formhash，再从页面表单提取参数提交，
  避免硬编码参数与论坛版本不一致。
- 自动识别：未登录 / 今日已签到 / 签到成功 / 其他失败。

用法：
  1. 登录论坛后，把浏览器里该站点的整行 Cookie 填到同目录 config.json 的 "cookie"，
     或设置环境变量 ELECFANS_COOKIE（优先级更高）。
  2. python elecfans_sign.py
  3. 配合 Windows 任务计划程序每天定时运行即可。

仅用于自己账号的每日签到，请勿高频请求或用于批量账号。
"""

import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE = "https://bbs.elecfans.com"
SIGN_PAGE = BASE + "/plugin.php?id=dsu_paulsign:sign"
SIGN_API = BASE + "/plugin.php?id=dsu_paulsign:sign&operation=qiandao&infloat=1&inajax=1"
# 登录后返回当前各积分项（未登录会 302）。失败不影响签到主流程。
CREDIT_API = (BASE + "/home.php?mod=spacecp&ac=credit&showcredit=1"
              "&inajax=1&ajaxtarget=extcreditmenu_menu")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
LOG = os.path.join(HERE, "sign.log")

OK_WORDS = ("签到成功", "恭喜", "获得", "积分", "奖励", "连续签到")
ALREADY_WORDS = ("今日已签到", "已经签到", "您今天已经", "今天已经签", "明天再来",
                 "已签到", "签过到", "请勿重复")
LOGIN_WORDS = ("请登录", "登录后", "没有登录", "未登录", "请先登录")
FAIL_WORDS = ("非法字符", "formhash", "请求无效", "验证失败", "操作失败", "拒绝")


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_cookie():
    ck = os.environ.get("ELECFANS_COOKIE", "").strip()
    if ck:
        return ck
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                ck = (json.load(f).get("cookie") or "").strip()
        except (OSError, ValueError) as e:
            log("读取 config.json 失败: %s" % e)
    return ck


def request(url, cookie, data=None):
    headers = {
        "User-Agent": UA,
        "Cookie": cookie,
        "Referer": SIGN_PAGE,
        "Accept": "text/html,application/xhtml+xml,application/xml,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    body = None
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        headers["X-Requested-With"] = "XMLHttpRequest"
        body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers=headers,
        method="POST" if body is not None else "GET",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def is_logged_in(page):
    m = re.search(r"discuz_uid\s*=\s*['\"](\d+)['\"]", page)
    if m:
        return m.group(1) != "0"
    return not any(w in page for w in LOGIN_WORDS)


def looks_signed(page):
    for w in ALREADY_WORDS:
        if w in page:
            return w
    return None


def strip_tags(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def extract_formhash(page):
    pats = [
        r'name=["\']formhash["\'][^>]*value=["\']([0-9a-zA-Z]{6,})["\']',
        r'value=["\']([0-9a-zA-Z]{6,})["\'][^>]*name=["\']formhash["\']',
        r'formhash\s*[=:]\s*["\']?([0-9a-fA-F]{6,})',
        r'formhash=([0-9a-zA-Z]{6,})',
    ]
    for p in pats:
        m = re.search(p, page, re.I)
        if m:
            return m.group(1)
    return None


def extract_sign_params(page, formhash):
    """从含 formhash 的表单里提取参数，尽量贴合论坛实际版本。"""
    params = {"formhash": formhash}
    form_block = None
    for m in re.finditer(r"<form\b[^>]*>.*?</form>", page, re.S | re.I):
        if "formhash" in m.group(0):
            form_block = m.group(0)
            break

    if form_block:
        for im in re.finditer(r"<input\b[^>]*>", form_block, re.I):
            tag = im.group(0)
            nm = re.search(r'name=["\']([^"\']+)["\']', tag)
            if not nm:
                continue
            name = nm.group(1)
            typ = (re.search(r'type=["\']([^"\']+)["\']', tag) or [None, ""])[1]
            typ = typ.lower() if isinstance(typ, str) else ""
            vm = re.search(r'value=["\']([^"\']*)["\']', tag)
            value = html.unescape(vm.group(1)) if vm else ""
            if typ in ("radio", "checkbox") and "checked" not in tag.lower():
                continue
            if typ == "submit":
                params.setdefault(name, value or "1")
                continue
            if name not in params:
                params[name] = value
        for tm in re.finditer(r"<textarea\b[^>]*name=[\"']([^\"']+)[\"'][^>]*>(.*?)</textarea>",
                              form_block, re.S | re.I):
            params.setdefault(tm.group(1), "")

    params.setdefault("submit", "1")
    params.setdefault("targerurl", "")
    params.setdefault("todaysay", "")
    params.setdefault("qdxq", "kx")
    return params


def parse_result(body):
    text = strip_tags(body)
    cd = re.search(r"<!\[CDATA\[(.*?)\]\]>", body, re.S)
    if cd:
        text = strip_tags(cd.group(1)) or text
    if any(w in text for w in ALREADY_WORDS):
        return "already", text[:200]
    if any(w in text for w in LOGIN_WORDS):
        return "need_login", text[:200]
    if any(w in text for w in FAIL_WORDS):
        return "fail", text[:200]
    if any(w in text for w in OK_WORDS):
        return "ok", text[:200]
    return "unknown", text[:200]


def extract_total_credit(cookie):
    """取当前账户总积分。多种模式尝试，取不到返回 None（不影响签到）。"""
    try:
        body = request(CREDIT_API, cookie)
    except (urllib.error.URLError, OSError) as e:
        log("获取积分失败（网络）：%s" % e)
        return None

    text = strip_tags(body)
    # 记原始片段，便于结构变化时定位
    log("积分接口原始片段：%s" % text[:300])

    # 模式 1：明确的"总积分/当前积分/积分：1234"
    for pat in [r"(?:总积分|当前积分|我的积分|积分)\s*[:：]?\s*([0-9][0-9,]*)",
                r"([0-9][0-9,]*)\s*(?:分|点)\s*(?:积分)"]:
        m = re.search(pat, text)
        if m:
            return m.group(1).replace(",", "")

    # 模式 2：Discuz 扩展积分字段 extcredit3 / credit3（本站 creditnotice 里 3=积分）
    for pat in [r"(?:extcredit|credit)[_\"'\s]*3[^0-9]{0,30}([0-9][0-9,]*)",
                r"(?:extcredits3|credit3)[\"']?\s*[:=]\s*[\"']?([0-9][0-9,]*)"]:
        m = re.search(pat, body, re.I)
        if m:
            return m.group(1).replace(",", "")

    # 模式 3：JSON 形式 {"credit": 123} / "credits":{"3":123}
    try:
        parsed = json.loads(text)
        for key in ("credit", "total", "credit3", "extcredits"):
            if key in parsed:
                v = parsed[key]
                if isinstance(v, dict):
                    v = v.get("3") or v.get(3)
                if str(v).isdigit():
                    return str(v)
    except (ValueError, TypeError):
        pass
    return None


def write_credit(credit):
    """把积分写入结果文件，供 GitHub Actions 推送读取。"""
    path = os.environ.get("CREDIT_OUTPUT") or os.path.join(HERE, "sign_credit.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(credit) if credit is not None else "")
    except OSError as e:
        log("写入积分文件失败：%s" % e)


def main():
    cookie = load_cookie()
    if not cookie:
        log("未配置 Cookie。请把登录后整行 Cookie 填入 config.json 的 \"cookie\"，"
            "或设置环境变量 ELECFANS_COOKIE。")
        return 2

    try:
        page = request(SIGN_PAGE, cookie)
    except (urllib.error.URLError, OSError) as e:
        log("访问签到页失败: %s" % e)
        return 1

    if not is_logged_in(page):
        log("Cookie 已失效或未登录（页面显示请登录）。请重新复制 Cookie。")
        return 3

    already = looks_signed(page)
    if already:
        log("今日无需签到：页面提示「%s」" % already)
        credit = extract_total_credit(cookie)
        write_credit(credit)
        log("当前账户积分：%s" % (credit if credit is not None else "未获取到"))
        return 0

    formhash = extract_formhash(page)
    if not formhash:
        log("未能从页面提取 formhash，可能页面结构已改版。原始片段：%s"
            % strip_tags(page)[:200])
        return 1
    log("取得 formhash: %s" % formhash)

    params = extract_sign_params(page, formhash)
    try:
        body = request(SIGN_API, cookie, params)
    except (urllib.error.URLError, OSError) as e:
        log("提交签到失败: %s" % e)
        return 1

    status, msg = parse_result(body)
    if status == "ok":
        log("签到成功：%s" % msg)
        credit = extract_total_credit(cookie)
        write_credit(credit)
        log("当前账户积分：%s" % (credit if credit is not None else "未获取到"))
        return 0
    if status == "already":
        log("今日已签到：%s" % msg)
        credit = extract_total_credit(cookie)
        write_credit(credit)
        log("当前账户积分：%s" % (credit if credit is not None else "未获取到"))
        return 0
    if status == "need_login":
        log("提交后被要求登录，Cookie 可能失效：%s" % msg)
        return 3
    log("签到结果未确认（%s）：%s" % (status, msg))
    log("原始响应（前 500 字符）：%s" % body[:500])
    return 1


if __name__ == "__main__":
    sys.exit(main())
