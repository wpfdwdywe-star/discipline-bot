"""提醒：Mac 系统弹窗/语音 + 手机推送。按账号隔离，提醒永远只发给当前账号自己：
主控台用 config.json 里的设置，面板里填的（主控台数据目录的 settings.json）优先；
分控台用自己在面板里填的（tenants/<账号>/settings.json）。

手机推送：Bark（iPhone 的推送 App）或者微信（PushPlus、Server酱）。填了 Bark 就只走 Bark——
2026-12 起服务器连不上 PushPlus 和 Server酱，再去试只会每条白等 10 秒、面板里多挂一条失败。

level:
  info      普通通知
  warn      通知 + 提示音；Bark 用"时效性通知"，专注模式下也会显示
  critical  强提醒：弹窗一直挂着直到你点掉 + 警报音 + 语音播报 + 手机推送；Bark 用"重要警告"，静音也会响
"""
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

import store
import tenants

CONFIG = Path(__file__).parent / "config.json"
BARK_SERVER = "https://api.day.app"
BARK_LEVEL = {"info": "active", "warn": "timeSensitive", "critical": "critical"}
BARK_MAX_BODY = 3000  # 字节。苹果推送一条最多 4KB，超了 Bark 会拒收；全文在面板里

# 页面轮询这个来显示最近的提醒，按账号分开
_recent: dict[str, list[dict]] = {}


def recent() -> list[dict]:
    return _recent.get(store.tenant(), [])


def _config() -> dict:
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else {}


def settings() -> dict:
    """当前账号的推送设置。主控台：config.json 打底，面板里填的覆盖；分控台：只有自己面板里填的。"""
    if store.tenant() == store.MAIN:
        return {**_config(), **tenants.settings(store.MAIN)}
    return tenants.settings(store.tenant())


def bark_target(raw: str) -> tuple[str, str] | None:
    """面板里填的 Bark：key 本身、整条网址（https://api.day.app/<key>/推送内容），
    或者 Bark App 首页「使用示例」点「复制」得到的整行 curl 命令（2026-12 版 Bark 复制出来就是这个）。
    返回 (服务器, key)；认不出来返回 None。"""
    raw = (raw or "").strip()
    if body_key := re.search(r'"device_key"\s*:\s*"([A-Za-z0-9_-]{6,64})"', raw):  # JSON 示例：key 在请求体里
        host = re.search(r"https?://[^/\s'\"<>]+", raw)
        return (host.group(0) if host else BARK_SERVER), body_key.group(1)
    if url := re.search(r"https?://[^\s'\"<>]+", raw):  # 一段文字里有网址就只看网址：curl 命令、带引号都行
        raw = url.group(0)
    if "/" not in raw:
        server, key = BARK_SERVER, raw
    else:
        u = urlsplit(raw if "://" in raw else "https://" + raw)
        if u.scheme not in ("http", "https") or not u.netloc:
            return None
        server, key = f"{u.scheme}://{u.netloc}", u.path.strip("/").split("/")[0]
    return (server, key) if re.fullmatch(r"[A-Za-z0-9_-]{6,64}", key) else None


def _clip(text: str, limit: int) -> str:
    b = text.encode()
    if len(b) <= limit:
        return text
    return b[:limit].decode(errors="ignore").rstrip() + "\n……（太长，全文在纪律机器人面板里）"


def _osa(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _mac(title: str, body: str, level: str) -> None:
    if sys.platform != "darwin":
        return
    try:
        if level == "critical":
            subprocess.Popen(["afplay", "/System/Library/Sounds/Sosumi.aiff"])
            subprocess.Popen(["say", title.lstrip("🔴⚠️ℹ️🟢🟠 ")])
            subprocess.Popen(["osascript", "-e", "tell me to activate", "-e",
                              f'display alert "{_osa(title)}" message "{_osa(body)}" as critical '
                              f'buttons {{"知道了，马上去卖"}} default button 1'])
        else:
            sound = ' sound name "Glass"' if level == "warn" else ""
            subprocess.Popen(["osascript", "-e",
                              f'display notification "{_osa(body[:200])}" with title "{_osa(title)}"{sound}'])
    except Exception as e:
        print(f"[系统提醒失败] {e}")


def _send(channel: str, title: str, url: str, ok_code: int, secret: str = "", dest: str = "微信",
          fix: str = "", **kw) -> None:
    """推送平台拒收时不一定报 HTTP 错误（PushPlus token 不对照样回 200），要看返回里的 code。
    没发出去就记日志、在面板提醒里挂一条，不然 token 失效了谁都不知道。"""
    try:
        r = requests.post(url, timeout=10, **kw)
        try:
            j = r.json()
        except ValueError:  # 网关出错时回的是网页
            j = {}
        if r.status_code == 200 and j.get("code") == ok_code:
            return
        why = f"{j.get('code')} {j.get('msg') or j.get('message')}" if j else f"HTTP {r.status_code}"
    except Exception as e:
        why = str(e)
    if secret:  # Server酱的 key 在网址里、Bark 的 key 在报错里，都会被带出来
        why = why.replace(secret, "***")
    print(f"[推送失败] {store.tenant()} {channel}「{title}」：{why}")
    _remember(f"⚠️ {dest}推送失败", f"「{title}」没有送到{dest}。\n{channel} 返回：{why}\n"
              + (fix or f"检查 {channel} 的 token 是否正确、账号是否正常，修好后发一条测试提醒确认。"), "warn")


def _phone(title: str, body: str, level: str) -> None:
    cfg = settings()
    if target := bark_target(cfg.get("bark_key", "")):
        server, key = target
        _send("Bark", title, f"{server}/push", 200, secret=key, dest="手机",
              fix="检查面板里填的 Bark 地址对不对、手机上的 Bark 还在不在，修好后点「测试强提醒」确认。",
              json={"device_key": key, "title": title, "body": _clip(body, BARK_MAX_BODY),
                    "level": BARK_LEVEL.get(level, "active"), "group": "纪律机器人"})
        return  # 填了 Bark 就只走 Bark（见文件开头）
    if cfg.get("pushplus_token"):
        _send("PushPlus", title, "https://www.pushplus.plus/send", 200, json={
            "token": cfg["pushplus_token"], "title": title,
            "content": body.replace("\n", "<br>"), "template": "html"})
    if key := cfg.get("serverchan_key"):
        _send("Server酱", title, f"https://sctapi.ftqq.com/{key}.send", 0, secret=key,
              data={"title": title, "desp": body.replace("\n", "\n\n")})


def _remember(title: str, body: str, level: str) -> None:
    from data import now
    items = _recent.setdefault(store.tenant(), [])
    items.insert(0, {"time": f"{now():%m-%d %H:%M:%S}", "title": title, "body": body, "level": level})
    del items[50:]


def push(title: str, body: str, level: str = "info") -> None:
    print(f"\n==== {title} ====\n{body}\n")
    _remember(title, body, level)
    if store.tenant() == store.MAIN:
        _mac(title, body, level)  # Mac 弹窗只给本机主人
    _phone(title, body, level)
