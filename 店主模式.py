# -*- coding: utf-8 -*-
"""
电脑版“店主模式”：
  用电脑当服务器开店，头显里的人随时进来逛，店主不用戴头显。
  - 网页后台  http://127.0.0.1:8765/admin   改店名、加商品（可传 glb/obj/fbx/ply/spz…）、改价、删除
  - HTTP     8765  把 店/catalog.json 和 店/models/ 发给访客
  - UDP      8766  回答头显的“发现小店”广播
  - UDP      8767  语音中转，把一个人的声音转发给房间里其他所有人
只依赖 Python 标准库。
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if getattr(sys, "frozen", False):          # 打包成 exe 时，数据目录跟着 exe 走
    BASE = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
SHOP_DIR = os.path.join(BASE, "店")
CATALOG = os.path.join(SHOP_DIR, "catalog.json")
MODELS = os.path.join(SHOP_DIR, "models")
ICONS = os.path.join(SHOP_DIR, "icons")      # 每套店铺自己的图标（头像）
NAME_FILE = os.path.join(SHOP_DIR, "店名.txt")
WEB_DIR = os.path.join(BASE, "web")

HTTP_PORT = 8765
UDP_PORT = 8766
VOICE_PORT = 8767
MAGIC = "ITEMSHP1"
TOKEN = b"SHOPVOICE"
# 头显里商品模型的落地目录（推回头显时就放这里）
DEV_SHOP = "/sdcard/Android/data/com.itemshop.app/files/shop/"
LOCK = threading.Lock()

# ---------- 动作（和官方样例后台共用同一个动作库） ----------
PROJ = os.path.dirname(BASE)                                    # ...\乐铺 软件

# ---- 歌词：做歌词页 + 立体效果页（和官方样例后台共用 tools/lyric_*.py）----
sys.path.insert(0, os.path.join(PROJ, "tools"))
LYRIC = None
try:
    import lyric_web as LYRIC
except Exception as _e:
    print("歌词模块没加载：", _e)
TOOLS = os.path.join(PROJ, "tools")
DANCE_DIR = os.path.join(PROJ, "样例素材", "_动作")
GEN_MOTION = os.path.join(TOOLS, "gen_motion.py")
RETARGET = os.path.join(TOOLS, "retarget_fbx.py")
BAKE = os.path.join(TOOLS, "bake_vmd.py")
MOTION_STYLES = [("shuixiu", "水袖云手", 72, 16), ("jianwu", "剑舞", 78, 14),
                 ("pop", "现代律动", 96, 14), ("greet", "招手", 60, 10), ("idle", "呼吸待机", 50, 12)]


def list_motions() -> list:
    """动作库：程序编舞 + AI 文生动作（JSON）+ 自己上传的 VMD"""
    out = [{"id": "style:" + a, "label": b + " · 程序编舞", "kind": "style"}
           for a, b, c, d in MOTION_STYLES]
    if os.path.isdir(DANCE_DIR):
        for f in sorted(os.listdir(DANCE_DIR)):
            low = f.lower()
            if low.endswith(".json"):
                name, label, sec = f[:-5], f[:-5], 0.0
                try:
                    d = json.load(open(os.path.join(DANCE_DIR, f), encoding="utf-8"))
                    label = d.get("label") or name
                    sec = (len(d.get("frames") or []) - 1) / float(d.get("fps") or 30)
                except Exception:
                    pass
                out.append({"id": "dance:" + name, "kind": "ai",
                            "label": "%s · AI 动作 %.1fs" % (label, sec)})
            elif low.endswith(".vmd"):
                out.append({"id": "dance:" + f, "kind": "vmd", "label": f[:-4] + " · VMD"})
    return out


def motion_label(mid: str) -> str:
    for m in list_motions():
        if m["id"] == mid:
            return m["label"]
    return mid


def bake_motion(src: str, mid: str):
    """把一段动作烘进这个 .vrm，返回 (新文件名, 错误)；失败时文件名是 None"""
    if not (src and os.path.isfile(src) and src.lower().endswith(".vrm")):
        return None, "只有 .vrm 模型能套动作（这个模型是别的格式）"
    stem = os.path.splitext(os.path.basename(src))[0]
    out = os.path.join(MODELS, stem + "_dance.vrm")
    if mid.startswith("style:"):
        style = mid[len("style:"):]
        st = next((x for x in MOTION_STYLES if x[0] == style), None)
        if not st:
            return None, "没有这个舞种"
        cmd = [sys.executable, GEN_MOTION, src, out, "--style", style,
               "--bpm", str(st[2]), "--sec", str(st[3]), "--amp", "1"]
    elif mid.startswith("dance:"):
        d = mid[len("dance:"):]
        f = os.path.join(DANCE_DIR, d if d.lower().endswith(".vmd") else d + ".json")
        if not os.path.isfile(f):
            return None, "动作库里没有这段动作"
        cmd = ([sys.executable, BAKE, src, f, out] if f.lower().endswith(".vmd")
               else [sys.executable, RETARGET, f, src, out, "--scale", "1"])
    else:
        return None, "动作参数不对"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception as e:
        return None, "合成动作出错：%s" % e
    if not os.path.isfile(out):
        return None, ((r.stdout or "") + (r.stderr or ""))[-300:] or "合成失败"
    print("  ✦ 动作已烘进 %s（%s）" % (os.path.basename(out), motion_label(mid)), flush=True)
    return os.path.basename(out), ""


def bake_combo_member(src: str, mid: str, out_name: str):
    """组合里某一个人套动作，输出到指定文件名（同一个模型套不同动作不会互相覆盖）"""
    if not (src and os.path.isfile(src) and src.lower().endswith(".vrm")):
        return None, "只有 .vrm 能套动作"
    os.makedirs(MODELS, exist_ok=True)
    out = os.path.join(MODELS, out_name)
    if mid.startswith("style:"):
        style = mid[len("style:"):]
        st = next((x for x in MOTION_STYLES if x[0] == style), None)
        if not st:
            return None, "没有这个舞种"
        cmd = [sys.executable, GEN_MOTION, src, out, "--style", style,
               "--bpm", str(st[2]), "--sec", str(st[3]), "--amp", "1"]
    elif mid.startswith("dance:"):
        d = mid[len("dance:"):]
        f = os.path.join(DANCE_DIR, d if d.lower().endswith(".vmd") else d + ".json")
        if not os.path.isfile(f):
            return None, "动作库里没有这段动作"
        cmd = ([sys.executable, BAKE, src, f, out] if f.lower().endswith(".vmd")
               else [sys.executable, RETARGET, f, src, out, "--scale", "1"])
    else:
        return None, "动作参数不对"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception as e:
        return None, "合成动作出错：%s" % e
    if not os.path.isfile(out):
        return None, ((r.stdout or "") + (r.stderr or ""))[-300:] or "合成失败"
    print("  ✦ 组合第 %s 个人烘好 %s" % (out_name, motion_label(mid)), flush=True)
    return os.path.basename(out), ""


def shop_name() -> str:
    if os.path.isfile(NAME_FILE):
        try:
            n = open(NAME_FILE, encoding="utf-8-sig").read().strip()
            if n:
                return n
        except Exception:
            pass
    return "文竹的虚拟小铺"


def read_catalog() -> list:
    if not os.path.isfile(CATALOG):
        return []
    try:
        d = json.loads(open(CATALOG, encoding="utf-8").read())
        return d if isinstance(d, list) else d.get("items", [])
    except Exception:
        return []


def write_catalog(items: list):
    with LOCK:
        open(CATALOG, "w", encoding="utf-8").write(
            json.dumps(items, ensure_ascii=False, indent=1)
        )


LINKS = os.path.join(SHOP_DIR, "shop.json")

if LYRIC is not None:
    # 音频 / 歌词都存在 店/models 里，相对路径写进 catalog
    LYRIC.set_ctx(bank=MODELS,
                  load_index=lambda: {"items": read_catalog()},
                  save_index=lambda d: write_catalog(d.get("items") or []),
                  page_dir=BASE)


def shop_links() -> dict:
    d = {"name": shop_name(), "xianyu": "", "bili": "", "wechat": ""}
    if os.path.isfile(LINKS):
        try:
            o = json.loads(open(LINKS, encoding="utf-8").read())
            d["xianyu"] = o.get("xianyu", "") or ""
            d["bili"] = o.get("bili", "") or ""
            d["wechat"] = o.get("wechat", "") or ""
            d["name"] = shop_name()
        except Exception:
            pass
    return d


def write_links(xy: str, bl: str, wx: str = ""):
    os.makedirs(SHOP_DIR, exist_ok=True)
    open(LINKS, "w", encoding="utf-8").write(
        json.dumps({"name": shop_name(), "xianyu": xy, "bili": bl, "wechat": wx}, ensure_ascii=False, indent=1)
    )


AUDIO_EXTS = ("mp3", "wav", "m4a", "aac", "ogg", "opus")


# ---------- 店铺档案（多套：我的店 / 朋友的店 …） ----------
# 每套一份：店名 + 闲鱼首页 + B站首页 + 微信
# 商品里存 item["shop"]=档案 id；不填就用「当前店铺」
SHOPS = os.path.join(SHOP_DIR, "shops.json")


def _shop_new_id() -> str:
    return "s" + uuid.uuid4().hex[:6]


def _sync_legacy(cur: dict):
    """把当前店铺同步到老的两个文件（店名.txt / shop.json），老代码和头显继续能用"""
    try:
        os.makedirs(SHOP_DIR, exist_ok=True)
        open(NAME_FILE, "w", encoding="utf-8").write((cur.get("name") or "我的小店").strip())
    except Exception:
        pass
    try:
        write_links((cur.get("xianyu") or "").strip(), (cur.get("bili") or "").strip(),
                    (cur.get("wechat") or "").strip())
    except Exception:
        pass


def _write_shops(d: dict):
    os.makedirs(SHOP_DIR, exist_ok=True)
    with LOCK:
        open(SHOPS, "w", encoding="utf-8").write(json.dumps(d, ensure_ascii=False, indent=1))
    cur = None
    for s in d.get("shops") or []:
        if s.get("id") == d.get("current"):
            cur = s
            break
    if cur is None and (d.get("shops") or []):
        cur = d["shops"][0]
    if cur:
        _sync_legacy(cur)


def shops_data() -> dict:
    d = None
    if os.path.isfile(SHOPS):
        try:
            o = json.loads(open(SHOPS, encoding="utf-8-sig").read())
            if isinstance(o, dict) and isinstance(o.get("shops"), list) and o["shops"]:
                d = o
        except Exception:
            d = None
    if not d:
        # 第一次：把现有的店名 + 渠道链接迁成第一套档案
        lk = shop_links()
        d = {"current": "main", "shops": [{
            "id": "main", "name": shop_name(),
            "xianyu": lk.get("xianyu", ""), "bili": lk.get("bili", ""), "wechat": lk.get("wechat", ""),
        }]}
        try:
            _write_shops(d)
        except Exception:
            pass
    return d


def shops_list() -> list:
    return shops_data().get("shops") or []


def shop_by_id(sid: str):
    d = shops_data()
    if sid:
        for s in d.get("shops") or []:
            if s.get("id") == sid:
                return s
    for s in d.get("shops") or []:
        if s.get("id") == d.get("current"):
            return s
    return (d.get("shops") or [None])[0]


def current_shop() -> dict:
    return shop_by_id("") or {"id": "", "name": shop_name(), "xianyu": "", "bili": "", "wechat": ""}


def set_shop_current(sid: str) -> bool:
    d = shops_data()
    if not any(s.get("id") == sid for s in d["shops"]):
        return False
    d["current"] = sid
    _write_shops(d)
    return True


def save_shop(rec: dict) -> dict:
    """新建或改一套店铺档案，返回存好的那套"""
    d = shops_data()
    sid = (rec.get("id") or "").strip()
    old = {}
    for s in d.get("shops") or []:
        if sid and s.get("id") == sid:
            old = s
            break
    icon = rec.get("icon")
    # 传了 icon 字段就按传的来（空串=清掉）；没传这个字段（老调用）就保住原来的
    icon = (old.get("icon") or "") if icon is None else str(icon).strip()
    item = {
        "id": sid or _shop_new_id(),
        "name": (rec.get("name") or "").strip() or "未命名店铺",
        "xianyu": (rec.get("xianyu") or "").strip(),
        "bili": (rec.get("bili") or "").strip(),
        "wechat": (rec.get("wechat") or "").strip(),
        "icon": icon,
    }
    hit = False
    for i, s in enumerate(d["shops"]):
        if s.get("id") == item["id"]:
            d["shops"][i] = item
            hit = True
            break
    if not hit:
        d["shops"].append(item)
    _write_shops(d)
    return item


def del_shop(sid: str) -> bool:
    d = shops_data()
    if len(d["shops"]) <= 1:
        return False
    left = [s for s in d["shops"] if s.get("id") != sid]
    if len(left) == len(d["shops"]):
        return False
    d["shops"] = left
    if d.get("current") == sid:
        d["current"] = left[0]["id"]
    _write_shops(d)
    return True


def shop_of(item: dict) -> dict:
    """这件商品挂在哪个店：商品里写了 shop 就用那套，没写就用当前店"""
    return shop_by_id((item or {}).get("shop") or "")


def catalog_for_device() -> list:
    """给头显用的目录：每件附带它所属店铺的店名 / 首页地址（不写盘）"""
    out = []
    for it in read_catalog():
        # 下架的商品只留在电脑后台编辑，不发给头显，顾客看不到
        if it.get("off"):
            continue
        o = dict(it)
        o["spin"] = bool(o.get("spin", False))   # 每件商品自己决定进店要不要转
        s = shop_of(it)
        if s:
            o.setdefault("shop", s.get("id") or "")
            o["shopName"] = s.get("name") or ""
            o["shopIcon"] = s.get("icon") or ""
            o["homeXy"] = s.get("xianyu") or ""
            o["homeBl"] = s.get("bili") or ""
        out.append(o)
    return out


def is_audio_name(name: str) -> bool:
    n = (name or "").rsplit(".", 1)
    return len(n) == 2 and n[1].lower() in AUDIO_EXTS


def make_tts_wav_legacy(text: str) -> str:
    """用 Windows 自带语音把文字念出来存成 wav 放进 models/，成功返回文件名，失败返回空串。"""
    t = (text or "").strip()
    if not t:
        return ""
    os.makedirs(MODELS, exist_ok=True)
    name = "tts_%s.wav" % uuid.uuid4().hex[:8]
    out = os.path.join(MODELS, name)
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$s.SetOutputToWaveFile('%s');$s.Speak('%s');$s.Dispose()"
        % (out.replace("'", "''"), t.replace("'", "''"))
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=180)
    except Exception:
        return ""
    if r.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) < 2000:
        return ""
    return name

# ---------------- 文字生成语音：可以选引擎 ----------------
# 店/tts.json 里存设置：engine = sapi（Windows 自带）/ sovits（本机 GPT-SoVITS 接口，用我的音色）/ cmd（任意外部 TTS 程序）
TTS_CFG = os.path.join(SHOP_DIR, "tts.json")

TTS_DEFAULTS = {
    "engine": "sapi",                 # sapi / sovits / cmd
    "api": "http://127.0.0.1:9880",   # sovits：本机接口地址
    "ref": "",                        # sovits：参考音频（.wav，3~10 秒最像）
    "prompt": "",                     # sovits：参考音频里说的那句话（可空）
    "lang": "zh",                     # sovits：语言
    "sovits_dir": "",                 # 安装目录（没开服务时点「启动」用它拉起来）
    "exe": "",                        # cmd：外部 TTS 程序
    "args": "{text} {out}",           # cmd：参数模板，{text} 文字，{out} 输出 wav 路径
}

ENGINE_NAMES = {"sapi": "Windows 自带语音", "sovits": "GPT-SoVITS（我的音色）", "cmd": "外部 TTS 程序"}


def tts_cfg() -> dict:
    d = dict(TTS_DEFAULTS)
    if os.path.isfile(TTS_CFG):
        try:
            o = json.loads(open(TTS_CFG, encoding="utf-8-sig").read())
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in d and v is not None:
                        d[k] = v
        except Exception:
            pass
    return d


def save_tts_cfg(d: dict):
    os.makedirs(SHOP_DIR, exist_ok=True)
    out = dict(TTS_DEFAULTS)
    for k in out:
        if k in d:
            out[k] = d[k]
    open(TTS_CFG, "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=1))


def tts_engine() -> str:
    e = (tts_cfg().get("engine") or "sapi").strip().lower()
    return e if e in ENGINE_NAMES else "sapi"


def _tts_out_path() -> str:
    os.makedirs(MODELS, exist_ok=True)
    return os.path.join(MODELS, "tts_%s.wav" % uuid.uuid4().hex[:8])


def _tts_sapi(text: str, out: str) -> bool:
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$s.SetOutputToWaveFile('%s');$s.Speak('%s');$s.Dispose()"
        % (out.replace("'", "''"), text.replace("'", "''"))
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=300)
    except Exception:
        return False
    return r.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 2000


def _tts_sovits(text: str, out: str, cfg: dict) -> bool:
    """调本机 GPT-SoVITS 的 api_v2：GET /tts?...&ref_audio_path=参考音频"""
    api = (cfg.get("api") or TTS_DEFAULTS["api"]).strip().rstrip("/")
    if not api.lower().startswith("http"):
        api = "http://" + api
    ref = (cfg.get("ref") or "").strip()
    if not ref or not os.path.isfile(ref):
        print("  ！GPT-SoVITS 没有参考音频：%s" % ref, flush=True)
        return False
    q = urllib.parse.urlencode({
        "text": text,
        "text_lang": (cfg.get("lang") or "zh").strip() or "zh",
        "ref_audio_path": ref.replace("\\", "/"),
        "prompt_lang": (cfg.get("lang") or "zh").strip() or "zh",
        "prompt_text": (cfg.get("prompt") or "").strip(),
        "text_split_method": "cut5",
        "batch_size": 1,
        "media_type": "wav",
        "streaming_mode": "false",
    })
    url = "%s/tts?%s" % (api, q)
    try:
        data = urllib.request.urlopen(url, timeout=600).read()
    except Exception as e:
        print("  ！GPT-SoVITS 合成失败：%s" % e, flush=True)
        return False
    if len(data) < 2000:
        return False
    open(out, "wb").write(data)
    return True


def _tts_cmd(text: str, out: str, cfg: dict) -> bool:
    """调任意外部 TTS 程序：参数模板里 {text} 换成文字、{out} 换成输出 wav 路径"""
    exe = (cfg.get("exe") or "").strip()
    if not exe:
        return False
    tpl = (cfg.get("args") or "{text} {out}")
    line = tpl.replace("{exe}", '"%s"' % exe).replace("{text}", text).replace("{out}", '"%s"' % out)
    if '"%s"' % exe not in line and exe not in line:
        line = '"%s" %s' % (exe, line)
    try:
        subprocess.run(line, shell=True, timeout=600, cwd=os.path.dirname(exe) or None)
    except Exception as e:
        print("  ！外部 TTS 失败：%s" % e, flush=True)
        return False
    return os.path.isfile(out) and os.path.getsize(out) > 2000


def make_tts_wav(text: str) -> str:
    """文字 -> wav（按 店/tts.json 选好的引擎），成功返回 models 里的文件名，失败返回空串。"""
    t = (text or "").strip()
    if not t:
        return ""
    cfg = tts_cfg()
    out = _tts_out_path()
    eng = tts_engine()
    ok = False
    if eng == "sovits":
        ok = _tts_sovits(t, out, cfg)
        if not ok and cfg.get("engine") != "sapi":
            print("  ！GPT-SoVITS 没成，先不改设置（想退回系统语音就把引擎切回「Windows 自带语音」）", flush=True)
    elif eng == "cmd":
        ok = _tts_cmd(t, out, cfg)
    else:
        ok = _tts_sapi(t, out)
    if not ok:
        try:
            if os.path.isfile(out):
                os.remove(out)
        except Exception:
            pass
        return ""
    print("  ♪ 文字合成语音（%s）：%s" % (ENGINE_NAMES.get(eng, eng), os.path.basename(out)), flush=True)
    return os.path.basename(out)


ADMIN_HTML = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>乐铺XR · 电脑端后台</title><link rel="icon" href="/static/logo.png"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{margin:0;background:#0b111a;color:#dce6f2;font:16px/1.6 "Microsoft YaHei",system-ui}
.wrap{max-width:900px;margin:0 auto;padding:26px 18px 60px}
h1{font-size:22px;margin:0 0 6px} .sub{color:#8ea3bd;font-size:14px;margin-bottom:22px}
.card{background:#131c29;border:1px solid #23324a;border-radius:16px;padding:16px 18px;margin-bottom:16px}
label{display:block;color:#8ea3bd;font-size:13px;margin:10px 0 4px}
input[type=text],textarea{width:100%;box-sizing:border-box;background:#0d141f;border:1px solid #2a3a55;
color:#e8f0fa;border-radius:10px;padding:9px 11px;font-size:15px;font-family:inherit}
textarea{min-height:64px;resize:vertical}
.row{display:flex;gap:10px;flex-wrap:wrap} .row>div{flex:1;min-width:180px}
button{cursor:pointer;border:0;border-radius:10px;padding:9px 16px;font-size:15px;font-weight:600;
background:#2f6df6;color:#fff;margin-top:12px}
button.ghost{background:#22314a} button.red{background:#8c2436}
.item{border-top:1px solid #23324a;margin-top:14px;padding-top:14px}
.item:first-child{border:0;margin:0;padding:0}
.tag{display:inline-block;font-size:12px;color:#8cf0ce;background:#122a25;border-radius:6px;padding:1px 7px;margin-left:8px}
.ok{color:#8cf0ce} .bad{color:#ff9aa8}
.bar{position:sticky;bottom:0;background:linear-gradient(#0b111a00,#0b111a 60%);padding:14px 0;
display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.st{color:#8ea3bd;font-size:13px} .st.saved{color:#8cf0ce}
</style></head><body><div class="wrap">
<h1><img src="/static/logo.png" alt="乐铺XR" style="width:34px;height:34px;border-radius:9px;vertical-align:-8px;margin-right:8px"><span id="shop">店</span> · 电脑端后台</h1>
<div class="sub">在这里改店名、上架商品（传模型文件）、改价、删除。改完头显里的人进店就能看到；想让自己的头显也同步，双击 3_把电脑端商品推回头显.bat。</div>
<div style="margin:-6px 0 16px;display:flex;gap:10px;flex-wrap:wrap;align-items:center">
  <button onclick="window.open('/preview','_blank')">👁 预览：头显里长这样</button>
</div>

<div class="card">
  <b>卖货渠道 · 店铺档案（我的店 / 朋友的店）</b>
  <div class="sub">一套档案 = 店名 + 闲鱼首页 + B站首页。上商品时选「这件挂在」哪套，首页地址自动跟着走，不用每件重填。</div>
  <label>这套是哪家店</label>
  <div class="row"><div><select id="shopSel" onchange="pickShop(this.value)" style="width:100%"></select></div>
  <div style="flex:0 0 auto"><button class="ghost" onclick="newShop()" style="margin-top:0">＋新建</button>
  <button class="ghost" onclick="delShop()" style="margin-top:0">删除这套</button></div></div>
</div>

<div class="card">
  <b>当前选中档案的店名与首页</b>
  <label>店铺名</label>
  <div class="row"><div><input type="text" id="sname"></div>
  <div style="flex:0 0 auto"><button onclick="saveName()">保存店名</button></div></div>
  <label>闲鱼店铺链接</label><input type="text" id="s_xy" placeholder="https://www.goofish.com/personal?userId=...">
  <label>B站小店 / B站工坊链接</label><input type="text" id="s_bl" placeholder="https://mall.bilibili.com/neul-next/index.html?page=...">
<label>联系我 · 微信号（头显里点「微信」才弹）</label><input type="text" id="s_wx" placeholder="wxid_xxx / 手机号">
  <label>店铺图标（头显里找店时显示这张图，替代闲鱼头像）</label>
  <div class="row" style="align-items:center">
    <div style="flex:0 0 auto"><img id="s_icon_pv" src="" alt="" style="width:64px;height:64px;border-radius:12px;object-fit:cover;background:#0b111a;border:1px solid #23324a;display:block"></div>
    <div><label class="pick" style="display:inline-block;background:#22314a;border:1px solid #2c3d58;border-radius:10px;padding:8px 12px;cursor:pointer;font-size:13px;color:#dce6f2">🖼 选一张图标上传<input type="file" id="s_icon_file" accept="image/*" style="display:none" onchange="uploadShopIcon(this)"></label></div>
  </div>
  <div class="row" style="margin-top:10px"><div></div><div style="flex:0 0 auto"><button onclick="saveLinks()">保存这套</button></div></div>
</div>

<div class="card"><b>商品列表</b><div id="list"></div></div>

<div class="card"><b>文字生成语音 · 用哪个 TTS</b>
  <div class="sub">点「文字合成语音」时用它。装了 GPT-SoVITS 的选第二项，念出来的就是你自己的音色；本机没开服务可以填安装目录后点「启动」。</div>
  <label>引擎</label>
  <div class="row"><div><select id="tts_engine" onchange="ttsEngineUi()" style="width:100%">
    <option value="sapi">Windows 自带语音（最省事，机器人腔）</option>
    <option value="sovits">GPT-SoVITS 本机接口（我的音色）</option>
    <option value="cmd">外部 TTS 程序（填程序 + 参数）</option>
  </select></div>
  <div style="flex:0 0 auto"><button class="ghost" onclick="ttsSave()">保存引擎设置</button></div></div>
  <div id="tts_sovits">
    <label>接口地址</label><input type="text" id="tts_api" placeholder="http://127.0.0.1:9880">
    <label>参考音频（wav，3~10 秒最像；本机有 GPT-SoVITS 时会自动填）</label>
    <input type="text" id="tts_ref" placeholder="D:/.../文竹-参考.wav">
    <label>参考音频里说的那句话（可不填）</label><input type="text" id="tts_prompt" placeholder="留空也能合成">
    <label>GPT-SoVITS 安装目录（没开服务时点「启动」拉起来）</label>
    <div class="row"><div><input type="text" id="tts_dir" placeholder="D:/soft/AI_soft/.../GPT-SoVITS-..."></div>
    <div style="flex:0 0 auto"><button class="ghost" onclick="ttsStart()">启动</button></div></div>
  </div>
  <div id="tts_cmd" style="display:none">
    <label>外部 TTS 程序</label><input type="text" id="tts_exe" placeholder="D:/.../tts.exe">
    <label>参数模板（{text} 文字，{out} 输出 wav 路径）</label><input type="text" id="tts_args" placeholder="{text} {out}">
  </div>
  <div class="row" style="margin-top:10px"><div class="sub" id="ttsMsg" style="margin:0"></div>
    <div style="flex:0 0 auto"><button class="ghost" onclick="ttsTry()">试一句</button></div></div>
</div>

<div class="card"><b>＋ 添加新商品</b>
  <div class="row"><div><label>商品名</label><input type="text" id="n_title" placeholder="战损头盔"></div>
  <div style="flex:0 0 160px"><label>价格</label><input type="text" id="n_price" placeholder="128"></div></div>
  <label>商品介绍</label><textarea id="n_desc" placeholder="一句话介绍"></textarea>
  <label>闲鱼链接</label><input type="text" id="n_link" placeholder="https://www.goofish.com/item?id=...">
  <label>B站链接</label><input type="text" id="n_linkb" placeholder="https://shop.bilibili.com/item/...">
  <label>语音介绍（可选：直接传 mp3/wav 声音文件；或者点右边按钮，用上面「商品介绍」的文字合成语音）</label>
  <div class="row">
    <div><input type="file" id="n_audio" accept=".mp3,.wav,.m4a,.aac,.ogg"></div>
    <div style="flex:0 0 auto"><button class="ghost" onclick="ttsNew()" style="margin-top:10px">🎙 文字合成语音</button></div>
  </div>
  <div class="sub" id="ttsMsg" style="margin-top:4px"></div>
  <label>模型文件（glb / gltf / obj / fbx / vrm / ply / spz / spz4 / sog）</label>
  <input type="file" id="n_file" accept=".glb,.gltf,.obj,.fbx,.vrm,.ply,.spz,.spz4,.sog,.jpg,.jpeg,.png,.webp,.bmp">
  <label>可拼装零件（可选：把一件商品拆成几个零件传上来，头显里就能随手拼；多选，至少 2 个）</label>
  <input type="file" id="n_part" accept=".glb,.gltf,.obj,.fbx,.vrm" multiple>
  <div class="sub">传了零件就自动变成「可拼装」商品：头显里这件多一个「拼装」键，零件一次摊在面前，捏住拖、双手捏合放大缩小、点「固定」接头</div>
  <label>动作（可选：选一个就自动套在这个 .vrm 上，头显里它会动；别的格式套不了）</label>
  <div class="row">
    <div><select id="n_motion"></select></div>
    <div style="flex:0 0 auto"><label class="pick" style="display:inline-block;background:#262b34;border:1px solid #39404d;border-radius:6px;padding:6px 10px;cursor:pointer;font-size:12px;margin-top:6px">＋上传自己的动作<input type="file" id="n_motionFile" accept=".vmd,.json" style="display:none" onchange="uploadMotion()"></label></div>
  </div>
  <div><button onclick="addItem()">上架这件商品</button>
  <span id="msg" style="margin-left:12px"></span></div>
</div>

<div class="bar"><span id="foot" class="sub"></span><span id="st" class="st">改动会自动保存</span>
<button onclick="saveAll()">保存全部</button></div>
</div>
<script src="/web/lib/three.min.js"></script>
<script src="/web/lib/GLTFLoader.js"></script>
<script src="/web/lib/OrbitControls.js"></script>
<script>
let items=[],shops=[],curShop='';
const $=id=>document.getElementById(id);
function shopName(id){const s=shops.find(x=>x.id===id);return s?s.name:'（当前店）';}
function renderShopSel(sel){
  if(!sel) sel=curShop;
  $('shopSel').innerHTML=shops.map(s=>`<option value="${s.id}"${s.id===sel?' selected':''}>${esc(s.name)}${s.id===curShop?' · 当前店':''}</option>`).join('');
}
function fillShopForm(id){
  const s=shops.find(x=>x.id===id)||{};
  $('sname').value=s.name||''; $('s_xy').value=s.xianyu||''; $('s_bl').value=s.bili||''; $('s_wx').value=s.wechat||'';
  const pv=$('s_icon_pv');
  if(s.icon){ pv.src='/icon?f='+encodeURIComponent(s.icon); pv.style.display='block'; }
  else { pv.removeAttribute('src'); pv.style.opacity='.35'; }
}
async function uploadShopIcon(inp){
  const f=inp.files&&inp.files[0]; if(!f) return;
  const id=$('shopSel').value;
  const r=await fetch('/api/upload?kind=icon&name='+encodeURIComponent(f.name),{method:'PUT',body:f});
  const j=await r.json();
  if(!j.ok){ flash('图标上传失败'); return; }
  const body={op:'save',shop:{id,name:$('sname').value,xianyu:$('s_xy').value,bili:$('s_bl').value,wechat:$('s_wx').value,icon:j.icon}};
  await fetch('/api/shops',{method:'POST',body:JSON.stringify(body)});
  await reloadShops(id); await load();
  $('s_icon_pv').src='/icon?f='+encodeURIComponent(j.icon); $('s_icon_pv').style.opacity='1';
  flash('店铺图标已上传并保存');
}
function pickShop(id){fillShopForm(id);}
async function reloadShops(sel){
  const j=await (await fetch('/api/shops')).json();
  shops=j.shops||[]; curShop=j.current||''; renderShopSel(sel||curShop); fillShopForm($('shopSel').value);
}
async function newShop(){
  const r=await fetch('/api/shops',{method:'POST',body:JSON.stringify({op:'save',shop:{name:'新店铺',xianyu:'',bili:'',wechat:''}})});
  const j=await r.json();
  await reloadShops(j.shop?j.shop.id:''); await load();
  $('st').textContent='已新建一套档案，填好店名和首页后点「保存这套」';
}
async function delShop(){
  const id=$('shopSel').value; if(!id) return;
  if(!confirm('删掉「'+shopName(id)+'」这套档案？挂着它的商品会回落到当前店')) return;
  const r=await fetch('/api/shops',{method:'POST',body:JSON.stringify({op:'del',id})});
  const j=await r.json(); if(!j.ok){$('st').textContent='至少留一套，删不了';return;}
  await reloadShops(''); await load(); $('st').textContent='已删掉这套';
}
async function toggleOff(i){
  const it=items[i]; if(!it) return;
  it.off=!it.off;
  const r=await fetch('/api/save',{method:'POST',body:JSON.stringify(items)});
  const j=await r.json().catch(()=>({}));
  if(j&&j.ok===false){ $('st').textContent='保存失败：'+(j.msg||''); return }
  await load();
  $('st').textContent = it.off
    ? '已下架：头显里看不到这件（模型/介绍都还留着）。想给大家看时点「⬆ 上架这件」，再推回头显'
    : '已上架：推回头显（或双击 3_把电脑端商品推回头显）后，顾客就能看到这件';
}
async function load(){
  const r=await fetch('/api/catalog'); const d=await r.json();
  items=d.items||[]; $('shop').textContent=d.name;
  if(d.shops) shops=d.shops; curShop=d.currentShop||''; 
  renderShopSel(curShop); fillShopForm($('shopSel').value);
  $('list').innerHTML = items.length? items.map((it,i)=>`
   <div class="item">
     <div class="row" style="align-items:center;margin-bottom:6px">
       <div style="flex:1">
         ${it.off?'<span style="color:#ff9ea8;font-weight:600">⬇ 已下架</span> <span class="sub" style="display:inline">只留在后台编辑，头显里顾客看不到</span>'
                :'<span style="color:#63e6a3;font-weight:600">⬆ 上架中</span> <span class="sub" style="display:inline">顾客进店能看到这件</span>'}
       </div>
       <div style="flex:0 0 auto"><button class="ghost" style="margin:0" onclick="toggleOff(${i})">${it.off?'⬆ 上架这件':'⬇ 下架这件'}</button></div>
     </div>
     <div class="row"><div><label>商品名</label><input type="text" value="${esc(it.title)}" oninput="items[${i}].title=this.value;touch()"></div>
     <div style="flex:0 0 140px"><label>价格</label><input type="text" value="${esc(it.price)}" oninput="items[${i}].price=this.value;touch()"></div></div>
     <label>商品介绍</label><textarea oninput="items[${i}].desc=this.value;touch()">${esc(it.desc)}</textarea>
     <label>这件挂在哪家店（决定点「去闲鱼/看B站」跳哪家的首页）</label>
     <select onchange="items[${i}].shop=this.value;touch()" style="width:100%">
       <option value=""${!it.shop?' selected':''}>（用当前店：${esc(shopName(curShop))}）</option>
       ${shops.map(s=>`<option value="${s.id}"${it.shop===s.id?' selected':''}>${esc(s.name)}</option>`).join('')}
     </select>
     <label>这件自己的闲鱼链接（留空就点“去闲鱼交易”时用上面的全店链接）</label>
     <div class="row"><div><input type="text" value="${esc(it.link)}" placeholder="https://www.goofish.com/item?id=..." oninput="items[${i}].link=this.value;touch()"></div>
     <div style="flex:0 0 auto"><button class="ghost" onclick="tryLink(${i})" style="margin-top:0">打开看</button></div></div>
     <label>这件自己的 B站链接（留空就用上面的 B站店铺链接）</label>
     <input type="text" value="${esc(it.linkB||'')}" placeholder="https://shop.bilibili.com/item/..." oninput="items[${i}].linkB=this.value;touch()">
<label class="sw"><input type="checkbox" ${(it.rotY===180||(it.rotY==null&&/\.vrm$/i.test(it.model||'')))?'checked':''} onchange="items[${i}].rotY=this.checked?180:0;touch()"> 掉头 180°</label>
<label class="sw" style="margin-left:14px"><input type="checkbox" ${it.spin?'checked':''} onchange="items[${i}].spin=this.checked;touch()"> 自动旋转（进店默认就转，头显里可停）</label>
     <label>语音介绍（mp3/wav 文件名或网址；留空就点头显里的「语音介绍」用介绍文字合成）</label>
     <div class="row">
       <div><input type="text" value="${esc(it.audio)}" placeholder="留空 = 用介绍文字合成" oninput="items[${i}].audio=this.value;touch()"></div>
       <div style="flex:0 0 auto;display:flex;gap:6px">
         <button class="ghost" onclick="playAudio(${i})" style="margin-top:0">▶ 试听</button>
         <button class="ghost" onclick="ttsItem(${i})" style="margin-top:0">🎙 合成</button>
       </div>
     </div>

     <div style="border-top:1px dashed #23324a;margin-top:12px;padding-top:10px">
       <label>口型声音 · MP3（只对 VRM 有效：模型带表情/口型时，放这段声音嘴就跟着动；GLB / FBX / 图片没有表情，不用放）</label>
       ${/\.vrm$/i.test(it.path||'') ? `
       <div class="row">
         <div><input type="text" value="${esc(it.lipaudio)}" placeholder="留空 = 不带口型，如 文竹 说话.mp3" oninput="items[${i}].lipaudio=this.value;touch()"></div>
         <div style="flex:0 0 auto"><label style="margin:0;cursor:pointer;color:#8cf0ce;font-size:13px">＋ 传口型声音<input type="file" accept=".mp3,.wav,.m4a,.ogg" style="display:none" onchange="upLip(${i},this)"></label></div>
         <div style="flex:0 0 120px"><label class="sw" style="margin:0"><input type="checkbox" ${it.lipsync?'checked':''} onchange="items[${i}].lipsync=this.checked;touch()"> 带口型</label></div>
       </div>` : `<div class="sub">这件不是 VRM（${esc((it.path||'未选模型').split('.').pop()||'-')}），没有表情/口型可带，不用放。</div>`}
     </div>
     <div style="border-top:1px dashed #23324a;margin-top:12px;padding-top:10px">
       <label>组合/套餐（一页并排摆最多 5 个：多个人各跳各的，或一盘套餐的几个碗碟；1→5 从左到右）</label>
       ${[0,1,2,3,4].map(k=>`<div style="margin-top:8px;padding:6px 0;border-top:1px dotted #1e2b3f">
         <div class="row">
           <div><input type="text" value="${esc(((it.combo||[])[k])||'')}" placeholder="第 ${k+1} 个：模型文件名（可空）" oninput="setCombo(${i},${k},this.value)"></div>
           <div style="flex:0 0 auto"><label style="margin:0;cursor:pointer;color:#8cf0ce;font-size:13px">＋ 传第 ${k+1} 个<input type="file" accept=".vrm,.glb" style="display:none" onchange="upCombo(${i},${k},this)"></label></div>
         </div>
         <div class="row" style="margin-top:6px">
           <div><select onchange="setComboMotion(${i},${k},this.value)">${comboMopts(((it.comboMotions||[])[k])||'')}</select></div>
           <div style="flex:0 0 auto"><button class="ghost" onclick="bakeCombo(${i},${k})" style="margin-top:0">🎞 给这个套动作</button></div>
         </div>
         <div class="row" style="margin-top:6px">
           <div><input type="text" value="${numv((it.comboRotY||[])[k])}" placeholder="朝向 180" oninput="setComboNum(${i},'comboRotY',${k},this.value)"></div>
           <div><input type="text" value="${numv((it.comboH||[])[k])}" placeholder="高(米)" oninput="setComboNum(${i},'comboH',${k},this.value)"></div>
           <div><input type="text" value="${numv((it.comboX||[])[k])}" placeholder="左右 0" oninput="setComboNum(${i},'comboX',${k},this.value)"></div>
           <div><input type="text" value="${numv((it.comboY||[])[k])}" placeholder="上下 0" oninput="setComboNum(${i},'comboY',${k},this.value)"></div>
           <div><input type="text" value="${numv((it.comboZ||[])[k])}" placeholder="前后 0" oninput="setComboNum(${i},'comboZ',${k},this.value)"></div>
           <div><input type="text" value="${numv((it.comboScale||[])[k])}" placeholder="大小 1" oninput="setComboNum(${i},'comboScale',${k},this.value)"></div>
         </div>
       </div>`).join('')}
       <div class="sub">至少 2 个才算组合；同一个人可以反复用同一模型各套不同动作（点「给这个套动作」会烘出新的）；碗碟这类填「高(米)」真实高度（托盘 0.04、饭碗 0.09、汤碗 0.08、小碟 0.03），再用上下/前后挪位置，就成一桌套餐</div>
     </div>
     <div style="border-top:1px dashed #23324a;margin-top:12px;padding-top:10px">
       <label>可拼装零件（把这一件拆成几块传上来，头显里就有「拼装」键；≥2 个零件才算）</label>
       ${[0,1,2,3,4,5,6,7].map(k=>`<div class="row" style="margin-top:6px">
         <div><input type="text" value="${esc(((it.parts||[])[k])||'')}" placeholder="第 ${k+1} 个零件文件名（可空）" oninput="setPart(${i},${k},this.value)"></div>
         <div style="flex:0 0 auto"><label style="margin:0;cursor:pointer;color:#8cf0ce;font-size:13px">＋ 传第 ${k+1} 件<input type="file" accept=".glb,.gltf,.obj,.fbx,.vrm" style="display:none" onchange="upPart(${i},${k},this)"></label></div>
       </div>`).join('')}
       <div class="sub">头显里这件会多一个「拼装」按钮：零件一次摊在面前，捏住拖、双手捏合放大缩小、点「固定」接头，能撤销/重做/只拆这一对；不想要了就清空所有零件，恢复成普通商品</div>
     </div>
     <label>摆放（左右/上下/前后，米 · 大小倍数 · 朝向度）</label>
     <div class="row">
       <div><input type="text" value="${numv(it.posX)}" placeholder="左右 0" oninput="items[${i}].posX=num(this.value)"></div>
       <div><input type="text" value="${numv(it.posY)}" placeholder="上下 0" oninput="items[${i}].posY=num(this.value)"></div>
       <div><input type="text" value="${numv(it.posZ)}" placeholder="前后 0" oninput="items[${i}].posZ=num(this.value)"></div>
       <div><input type="text" value="${numv(it.scaleK)}" placeholder="大小 1" oninput="items[${i}].scaleK=num(this.value)"></div>
       <div><input type="text" value="${numv(it.rotY)}" placeholder="朝向 0" oninput="items[${i}].rotY=num(this.value)"></div>
     </div>
     <label>这件东西的「实际大小」（真尺寸，米 · 宽/高/厚）：填了以后头显里点「📏 实际大小」就按这个数值 1:1 摆、落到地上；空着就按模型文件的原始尺寸。上面的「大小」是「预览尺寸」——放进展台只占 0.8 米见方那块地方，看着舒服，点「预览」能看到框。</label>
     <div class="row">
       <div><input type="text" value="${numv(it.realW)}" placeholder="真实宽 m" oninput="items[${i}].realW=num(this.value)"></div>
       <div><input type="text" value="${numv(it.realH)}" placeholder="真实高 m" oninput="items[${i}].realH=num(this.value)"></div>
       <div><input type="text" value="${numv(it.realD)}" placeholder="真实厚 m" oninput="items[${i}].realD=num(this.value)"></div>
     </div>
     <div class="row" style="margin-top:8px">
       <div style="flex:0 0 auto"><button class="ghost" style="margin-top:0" onclick="previewItem(${i})">🔍 在头显里多大 · 预览</button></div>
       <div class="sub" style="flex:1;margin:0;display:flex;align-items:center">拖滑杆改「大小」，蓝色立方体就是头显里一件能占的地方：模型别超出它</div>
     </div>
     <div class="sub" style="margin-top:6px">模型：${esc((it.path||'').split('/').pop())}
       <span class="tag">${img(it.path)?'图片商品':(splat(it.path)?'高斯泼溅':'网格模型')}</span>${it.audio?'<span class="tag">♪ 有语音</span>':''}${it.motion?'<span class="tag">✦ '+esc(it.motionLabel||it.motion)+'</span>':''}${(it.parts||[]).filter(x=>x&&String(x).trim()).length>=2?'<span class="tag">◧ '+(it.parts||[]).filter(x=>x&&String(x).trim()).length+' 个零件</span>':''}</div>
     <label>动作（换一个再点「套用动作」，几秒钟重新烤一份；选「不套动作」就回原模型）</label>
     <div class="row">
       <div><select class="mv" id="mv_${i}">${mopts(it.motion||'')}</select></div>
       <div style="flex:0 0 auto"><button class="ghost" onclick="applyMotion(${i})" style="margin-top:0">🎞 套用动作</button></div>
     </div>
     <button class="ghost" onclick="saveItem(${i})">保存这件</button>
     <button class="red" onclick="delItem(${i})">删除</button>
   </div>`).join('') : '<div class="sub">还没有商品，下面加一件吧</div>';
  $('foot').textContent='共 '+items.length+' 件 · 最多摆 18 件（货架 6 + 前面地台 12）';
}
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;')}

/* ---------------- 「在头显里多大」预览 ----------------
   头显里的摆法规则（这里照抄一份，看到的就是戴上去的样子）：
   · .vrm 或「高 ≥ 最长边 1/3」的模型：按高 0.62m 摆
   · 扁的（盘子/托盘/矮家具，高 < 最长边 1/3）：按最长边 0.30m 摆
   · 再乘上后台填的「大小」倍数 scaleK
--------------------------------------------------------- */
let PV=null;
function pvClose(){
  if(PV){ try{ PV.stop() }catch(e){} const w=document.getElementById('pvWrap'); if(w) w.remove(); PV=null }
}
function previewItem(i){
  pvClose();
  const it=items[i]||{};
  const raw=String(it.path||'').split(/[\\/]/).pop();
  const ext=(raw.split('.').pop()||'').toLowerCase();
  const k0=(typeof it.scaleK==='number'&&it.scaleK>0)?it.scaleK:1;
  const wrap=document.createElement('div');
  wrap.id='pvWrap';
  wrap.style.cssText='position:fixed;inset:0;background:rgba(4,8,14,.88);z-index:99;display:flex;align-items:center;justify-content:center';
  wrap.innerHTML='<div style="width:min(920px,95vw);background:#131c29;border:1px solid #23324a;border-radius:16px;overflow:hidden;display:flex;flex-direction:column">'
   +'<div style="display:flex;justify-content:space-between;align-items:center;padding:10px 14px;border-bottom:1px solid #23324a">'
   +'<b>'+esc(it.title||'这件')+' · 在头显里多大</b>'
   +'<button class="ghost" style="margin:0" onclick="pvClose()">关闭</button></div>'
   +'<div style="display:flex;min-height:440px">'
   +'<div id="pvCanvas" style="flex:1;min-width:0;background:#0b111a;position:relative"></div>'
   +'<div style="flex:0 0 310px;padding:14px;border-left:1px solid #23324a;overflow:auto">'
   +'<div class="sub" style="margin:0 0 8px"><b style="color:#8cf0ce">① 预览尺寸</b>（戴上去一眼看得全、位置居中的那个大小）：把模型缩到上方标着「预览尺寸」的蓝色框里就行，框 0.8 米见方，等于头显里一件商品能占的地方，别超出框。</div>'
   +'<label style="margin-top:6px">预览倍数（拖到模型装进框里）</label>'
   +'<input id="pvK" type="range" min="0.05" max="40" step="0.01" value="'+k0+'" style="width:100%">'
   +'<div id="pvRead" class="sub" style="margin:8px 0 0;font-size:14px"></div>'
   +'<div style="border-top:1px dashed #23324a;margin:12px 0 0;padding-top:10px">'
   +'<div class="sub" style="margin:0 0 6px"><b style="color:#8cf0ce">② 实际大小</b>：这件东西在现实里多大，就在这里填真实长宽高（米）。头显里点「📏 实际大小」会按你填的数值 1:1 摆出来、直接落到地上。填完点下面的核对，看看扫描进来的模型本身是不是按真实尺度做的。</div>'
   +'<div class="row"><div><input id="pvRW" type="text" value="'+numv(it.realW)+'" placeholder="真实宽 m"></div>'
   +'<div><input id="pvRH" type="text" value="'+numv(it.realH)+'" placeholder="真实高 m"></div>'
   +'<div><input id="pvRD" type="text" value="'+numv(it.realD)+'" placeholder="真实厚 m"></div></div>'
   +'<div class="row" style="margin-top:8px"><div><button class="ghost" style="margin:0" onclick="pvCheck('+i+')">🔎 核对扫描件是不是真实尺寸</button></div></div>'
   +'<div id="pvChk" class="sub" style="margin:8px 0 0;font-size:13px"></div>'
   +'</div>'
   +'<div class="row" style="margin-top:14px">'
   +'<div><button class="ghost" style="margin:0" onclick="pvApply('+i+')">用这个大小</button></div>'
   +'<div><button class="ghost" style="margin:0" onclick="pvReal()">📏 摆成实际大小</button></div>'
   +'<div style="flex:0 0 auto"><button class="red" style="margin:0" onclick="pvClose()">不改</button></div></div>'
   +'<div class="sub" style="margin:10px 0 0;font-size:13px">点「用这个大小」会把预览倍数和真实尺寸一起写进这件商品并自动保存。</div>'
   +'</div></div></div>';
  document.body.appendChild(wrap);
  const host=document.getElementById('pvCanvas');
  const renderer=new THREE.WebGLRenderer({antialias:true});
  renderer.setPixelRatio(Math.min(devicePixelRatio||1,2));
  renderer.setSize(host.clientWidth||600, host.clientHeight||440);
  renderer.domElement.style.cssText='display:block;width:100%;height:100%';
  host.appendChild(renderer.domElement);
  const scene=new THREE.Scene();
  scene.background=new THREE.Color(0x0b111a);
  const cam=new THREE.PerspectiveCamera(45,(host.clientWidth||600)/(host.clientHeight||440),0.02,50);
  cam.position.set(0.95,0.72,1.35);
  const ctl=new THREE.OrbitControls(cam, renderer.domElement);
  ctl.target.set(0,0.30,0); ctl.enableDamping=true; ctl.dampingFactor=0.08;
  scene.add(new THREE.HemisphereLight(0xdfefff,0x22303f,1.15));
  const dl=new THREE.DirectionalLight(0xffffff,0.85); dl.position.set(1.2,2.0,1.4); scene.add(dl);
  const grid=new THREE.GridHelper(3,12,0x2a3a50,0x1b2634); scene.add(grid);
  // 展示立方体：头显里一件商品能占的那块地儿，模型别超出它
  const BOX=0.8;
  const boxGeo=new THREE.BoxGeometry(BOX,BOX,BOX);
  const frame=new THREE.Group();
  frame.add(new THREE.LineSegments(new THREE.EdgesGeometry(boxGeo),
    new THREE.LineBasicMaterial({color:0x4d86a8})));
  frame.add(new THREE.Mesh(boxGeo, new THREE.MeshBasicMaterial({
    color:0x2f7fb0, transparent:true, opacity:0.10, side:THREE.DoubleSide, depthWrite:false })));
  frame.position.set(0,BOX/2,0); scene.add(frame);
  // 框上钉一块「预览尺寸」的牌子，店主一看就知道这个方框是干嘛的
  let pvBoxLabel=null;
  (function boxLabel(){
    const cv=document.createElement('canvas'); cv.width=512; cv.height=128;
    const g2=cv.getContext('2d');
    g2.fillStyle='rgba(20,40,60,.86)'; g2.fillRect(0,0,512,128);
    g2.strokeStyle='rgba(120,190,230,.9)'; g2.lineWidth=6; g2.strokeRect(3,3,506,122);
    g2.fillStyle='#bfe9ff'; g2.font='bold 56px system-ui,sans-serif'; g2.textAlign='center';
    g2.fillText('预览尺寸 0.8 米', 256, 62);
    g2.fillStyle='#7fb6d6'; g2.font='30px system-ui,sans-serif';
    g2.fillText('模型装进这个框里', 256, 104);
    const tex=new THREE.CanvasTexture(cv); tex.needsUpdate=true;
    const sp=new THREE.Sprite(new THREE.SpriteMaterial({map:tex, transparent:true, depthWrite:false}));
    sp.scale.set(1.05,0.2625,1); sp.position.set(0, BOX+0.20, 0); scene.add(sp);
    pvBoxLabel=sp;
  })();
  const read=document.getElementById('pvRead');
  const slider=document.getElementById('pvK');
  let modelObj=null, fitK=1, natS=null;
  // 实际大小：真实尺寸 ÷ 模型原始尺寸，再换算成滑杆倍数（滑杆=1 时是头显预览大小）
  window.pvReal=()=>{
    const r=items[i]||{};
    if(!natS){ flash('这个格式读不到模型尺寸，没法算实际大小'); return }
    const ms=[];
    if(r.realW>0&&natS.x>0.0001) ms.push(r.realW/natS.x);
    if(r.realH>0&&natS.y>0.0001) ms.push(r.realH/natS.y);
    if(r.realD>0&&natS.z>0.0001) ms.push(r.realD/natS.z);
    const m=ms.length?Math.max.apply(null,ms):1;
    const k=Math.min(40, Math.max(0.02, m/fitK));
    slider.value=k; place();
    flash('已摆成实际大小（模型原始尺寸是 1:1，若上面填了真实尺寸就按真实尺寸）');
  };
  // 核对：把商家填的真实长宽高，和扫描进来的模型自己的尺寸（米）比一比，
  // 三轴比例一致就是 1:1 扫进来的；差太多说明扫描件尺度不对，头显只能按填的数值硬摆。
  const chkEl=document.getElementById('pvChk');
  window.pvCheck=(idx)=>{
    const r=items[idx]||{};
    const rw=num((document.getElementById('pvRW')||{}).value);
    const rh=num((document.getElementById('pvRH')||{}).value);
    const rd=num((document.getElementById('pvRD')||{}).value);
    r.realW=rw; r.realH=rh; r.realD=rd; touch();
    if(!chkEl) return;
    if(!natS){
      chkEl.innerHTML='这个格式（图片/泼溅/VRM）读不到模型自身尺寸，实际大小只能按你填的数值摆。';
      return;
    }
    const pick=(v,n)=>(v>0&&n>0.0001)?(v/n):null;
    const kx=pick(rw,natS.x), ky=pick(rh,natS.y), kz=pick(rd,natS.z);
    const ks=[kx,ky,kz].filter(x=>x!==null);
    let html='扫描件本身尺寸：<b>'+natS.x.toFixed(2)+' × '+natS.y.toFixed(2)+' × '+natS.z.toFixed(2)+' m</b>（宽×高×厚）';
    if(!ks.length){ chkEl.innerHTML=html+'<br>还没填真实尺寸，填了再核对。'; return }
    const mn=Math.min.apply(null,ks), mx=Math.max.apply(null,ks);
    html+='<br>你填的实际尺寸 → 扫描件差 <b>'+ks.map(x=>x.toFixed(2)).join(' / ')+'</b> 倍';
    if(mx/mn<=1.08){
      html+='<br><b style="color:#4ddc9b">三轴一致，扫描件是 1:1 的真实尺度，头显按数值摆就是真大小。</b>';
    }else{
      html+='<br><b style="color:#ffd479">三轴比例不一致（'+ (mx/mn).toFixed(2) +' 倍差距）：扫描件不是按真实米做的，或者长宽高有填错。<br>头显按你填的数值摆，但只能三轴同比例放大，会按差得最多的那轴对齐。</b>';
      // 只填了一个轴的话，按扫描件比例把另外两轴补齐，省得店主算
      if(ks.length===1&&natS){
        const base=ks[0];
        html+='<br><span style="color:#8cf0ce">按这个比例补齐：宽 '+(natS.x*base).toFixed(2)+' ／ 高 '+(natS.y*base).toFixed(2)+' ／ 厚 '+(natS.z*base).toFixed(2)+' 米</span>';
      }
    }
    chkEl.innerHTML=html;
  };
  function frameCam(){
    // 按立方体和模型一起取景，模型变大也能看得全
    const box=new THREE.Box3();
    let first=true;
    [modelObj, frame, pvBoxLabel].forEach(o=>{
      if(!o) return;
      const b=new THREE.Box3().setFromObject(o);
      if(first){ box.copy(b); first=false } else { box.union(b) }
    });
    if(first) box.set(new THREE.Vector3(-0.4,0,-0.4), new THREE.Vector3(0.4,0.8,0.4));
    const c=box.getCenter(new THREE.Vector3());
    const r=Math.max(box.getSize(new THREE.Vector3()).length()*0.5, 0.35);
    const d=r*2.6;
    cam.position.set(c.x+d*0.55, c.y+d*0.55, c.z+d*0.85);
    ctl.target.copy(c); cam.lookAt(c); ctl.update();
    cam.near=Math.max(0.01,d*0.01); cam.far=d*8; cam.updateProjectionMatrix();
  }
  function place(){
    const k=parseFloat(slider.value)||1;
    if(modelObj){
      modelObj.scale.setScalar(fitK*k);
      modelObj.position.set(0,0,0);
      const bb=new THREE.Box3().setFromObject(modelObj);
      const s=bb.getSize(new THREE.Vector3());
      // 落到地上、往框中间站
      modelObj.position.x=-(bb.min.x+bb.max.x)/2;
      modelObj.position.z=-(bb.min.z+bb.max.z)/2;
      modelObj.position.y=-bb.min.y;
      const over=Math.max(s.x,s.y,s.z)>BOX*0.98;
      const rr=(items[i]||{});
      const inW=num((document.getElementById('pvRW')||{}).value);
      const inH=num((document.getElementById('pvRH')||{}).value);
      const inD=num((document.getElementById('pvRD')||{}).value);
      const realTxt=(inW>0||inH>0||inD>0)
        ? '<br>实际大小填的是：'+[(inW>0?inW+'m 宽':''),(inH>0?inH+'m 高':''),(inD>0?inD+'m 厚':'')].filter(Boolean).join(' ｜ ')
        : '';
      read.innerHTML='头显里实际：高 <b>'+s.y.toFixed(2)+' m</b> ｜ 宽 '+s.x.toFixed(2)+' m ｜ 深 '+s.z.toFixed(2)+' m'+realTxt
        + (over?'<br><b style="color:#ff8a8a">超出立方体了（头显里会看不全），往左拖滑杆</b>'
               :'<br><b style="color:#4ddc9b">在立方体里，能看全</b>');
      frameCam();
    }else{
      read.innerHTML='（这个格式不能直接预览，只能看倍数）';
    }
  }
  const canModel=!['png','jpg','jpeg','webp','ply','splat','spz','spz4','sog'].includes(ext)&&raw;
  if(canModel){
    new THREE.GLTFLoader().load('/model?f='+encodeURIComponent(raw), gltf=>{
      modelObj=gltf.scene;
      const bb=new THREE.Box3().setFromObject(modelObj);
      const s=bb.getSize(new THREE.Vector3());
      const tall=Math.max(s.x,s.z)>0? s.y/Math.max(s.x,s.z) : 1;
      natS=s;
      fitK = (tall>=0.35)? (0.62/s.y) : (0.30/Math.max(s.x,s.z));
      scene.add(modelObj); place();
    }, undefined, err=>{ read.innerHTML='模型没读出来：'+(err&&err.message||''); });
  }else{
    read.innerHTML='<b>'+(ext==='vrm'?'VRM 人形':'这个格式')+'</b>：头显里固定按高 0.62m 摆，倍数可调。';
  }
  slider.oninput=()=>place();
  PV={stop(){clearInterval(pvTimer);window.removeEventListener('resize',onR)}};
  function onR(){
    const w=host.clientWidth||600,h=host.clientHeight||440;
    renderer.setSize(w,h); cam.aspect=w/h; cam.updateProjectionMatrix();
  }
  window.addEventListener('resize',onR);
  let pvErr='';
  function drawNow(){
    try{ ctl.update(); renderer.render(scene,cam); }
    catch(e){ if(!pvErr){ pvErr=String(e&&e.message||e); read.innerHTML+='<br>渲染报错：'+pvErr; } }
  }
  // 内置浏览器窗口被遮挡时 requestAnimationFrame 不触发，用定时器兜底
  const pvTimer=setInterval(drawNow, 90);
  drawNow();
}
function pvApply(i){
  const it=items[i]||{}; const k=parseFloat((document.getElementById('pvK')||{}).value)||1;
  it.scaleK=Math.round(k*100)/100;
  it.realW=num((document.getElementById('pvRW')||{}).value);
  it.realH=num((document.getElementById('pvRH')||{}).value);
  it.realD=num((document.getElementById('pvRD')||{}).value);
  touch(); pvClose();
  setTimeout(load,400);
  flash('预览大小已改成 '+it.scaleK+(it.realW||it.realH||it.realD?'，实际尺寸也一起存了':'' )+'；头显里翻一次页就生效');
}
let MOTIONS=[];
function mopts(cur){
  const g=(k)=>MOTIONS.filter(m=>k?m.kind==='style':m.kind!=='style')
    .map(m=>`<option value="${esc(m.id)}" ${m.id===cur?'selected':''}>${esc(m.label)}</option>`).join('');
  return `<option value="" ${cur?'':'selected'}>（不套动作 · 静止）</option>`
    + (MOTIONS.some(m=>m.kind==='style')?`<optgroup label="程序编舞">${g(1)}</optgroup>`:'')
    + (MOTIONS.some(m=>m.kind!=='style')?`<optgroup label="动作库（AI 动作 / 自己上传的 VMD）">${g(0)}</optgroup>`:'');
}
function comboMopts(cur){ return mopts(cur); }
function setComboMotion(i,k,v){
  const it=items[i];
  it.comboMotions=(it.comboMotions||['','','']).slice(0,3);
  while(it.comboMotions.length<3) it.comboMotions.push('');
  it.comboMotions[k]=v||'';
  touch();
}
function setComboNum(i,key,k,val){
  const it=items[i];
  const arr=(it[key]||[null,null,null]).slice(0,3);
  while(arr.length<3) arr.push(null);
  const n=parseFloat(val);
  arr[k]=isFinite(n)?n:null;
  it[key]=arr;
  touch();
}
async function bakeCombo(i,k){
  flash('正在给第 '+(k+1)+' 个人套动作，几秒钟…');
  const r=await fetch('/api/bakecombo',{method:'POST',body:JSON.stringify({i,k})});
  const j=await r.json().catch(()=>({}));
  if(!j.ok){ flash('没套上：'+(j.err||'')); return }
  items[i].combo=(items[i].combo||['','','']).slice(0,3);
  while(items[i].combo.length<3) items[i].combo.push('');
  items[i].combo[k]=j.name;
  touch(); flash('第 '+(k+1)+' 个人已换成：'+(j.label||j.name));
  load();
}
async function loadMotions(){
  try{const r=await fetch('/api/motions');const d=await r.json();MOTIONS=d.motions||[]}catch(e){MOTIONS=[]}
  $('n_motion').innerHTML=mopts('');
}
async function uploadMotion(){
  const f=$('n_motionFile').files[0]; if(!f)return;
  flash('正在上传动作文件 '+f.name+'…');
  const up=await fetch('/api/upload?kind=motion&name='+encodeURIComponent(f.name),{method:'PUT',body:f});
  if(!up.ok){flash('动作上传失败');return}
  await loadMotions();
  const want='dance:'+f.name;
  $('n_motion').value=[...$('n_motion').options].some(o=>o.value===want)?want:'';
  flash('动作已进动作库：'+f.name+(($('n_motion').value)?'（已选中，上架时会套上）':''));
}
async function applyMotion(i){
  const v=$('mv_'+i).value;
  flash(v?'正在套动作，等几秒…':'正在取消动作…');
  try{
    const r=await fetch('/api/applymotion',{method:'POST',body:JSON.stringify({i,motion:v})});
    const d=await r.json();
    if(!d.ok){alert('套动作失败：'+(d.err||'未知原因'));flash('失败');return}
    flash(d.cleared?'已取消动作，回到原模型':'动作已套上：'+d.motion);
    load();
  }catch(e){alert('套动作失败：'+e);flash('失败')}
}
function numv(v){return (v===null||v===undefined)?"":v}
function num(v){if(v===null||v===undefined||v==="")return null;const f=parseFloat(v);return isNaN(f)?null:f}
function splat(p){return /\.(ply|spz|spz4|sog)$/i.test(p||'')}
function img(p){return /\.(jpe?g|png|webp|bmp|gif)$/i.test(p||'')}
async function saveLinks(){
  const id=$('shopSel').value;
  const r=await fetch('/api/shops',{method:'POST',body:JSON.stringify({op:'save',shop:{id,name:($('sname')||{}).value||'',xianyu:$('s_xy').value,bili:$('s_bl').value,wechat:($('s_wx')||{}).value||''}})});
  flash(r.ok?'这套档案已保存':'保存失败'); reloadShops(id); load();
}
async function saveName(){
  const id=$('shopSel').value;
  const r=await fetch('/api/shops',{method:'POST',body:JSON.stringify({op:'save',shop:{id,name:$('sname').value,xianyu:$('s_xy').value,bili:$('s_bl').value,wechat:($('s_wx')||{}).value||''}})});
  flash(r.ok?'店名已保存':'保存失败'); reloadShops(id); load();
}
async function saveItem(i){ await saveAll(); }
let tmr=null;
function stamp(){const d=new Date();return d.toLocaleTimeString('zh-CN',{hour12:false})}
function touch(){const s=$('st');s.className='st';s.textContent='改动待保存…';clearTimeout(tmr);tmr=setTimeout(saveAll,1200)}
async function saveAll(){
  clearTimeout(tmr);tmr=null;const s=$('st');
  try{
    const r=await fetch('/api/save',{method:'POST',body:JSON.stringify(items)});
    if(r.ok){s.className='st saved';s.textContent='已保存 '+stamp()+' · 下次打开自动载入';$('foot').textContent='共 '+items.length+' 件 · 最多摆 18 件（货架 6 + 前面地台 12）';}
    else{s.className='st';s.textContent='保存失败'}
  }catch(e){s.className='st';s.textContent='保存失败，检查电脑端黑窗口是否还开着'}
}
function tryLink(i){
  const u=(items[i].link||'').trim()||$('s_xy').value.trim();
  if(!u){alert('这件和“全店链接”都还没填，先粘一条再试');return}
  window.open(u,'_blank');
}
async function delItem(i){
  if(!confirm('删掉「'+items[i].title+'」？'))return;
  clearTimeout(tmr);tmr=null;
  const r=await fetch('/api/save',{method:'POST',body:JSON.stringify(items.filter((_,k)=>k!==i))});
  flash(r.ok?'已删除':'删除失败'); load();
}
async function addItem(){
  const t=$('n_title').value.trim(), p=$('n_price').value.trim();
  const f=$('n_file').files[0];
  const fa=$('n_audio').files[0];
  const pf=[...((($('n_part')||{}).files)||[])];
  if(!t){alert('先写商品名');return}
  if(!f&&!fa&&pf.length<2){alert('选一个模型文件（也可以直接传一个声音文件，当声音商品上架），或者传至少 2 个可拼装零件');return}
  flash('上传中…');
  if(f){const up=await fetch('/api/upload?name='+encodeURIComponent(f.name),{method:'PUT',body:f});if(!up.ok){flash('模型上传失败');return}}
  let audio='';
  if(fa){const up=await fetch('/api/upload?name='+encodeURIComponent(fa.name),{method:'PUT',body:fa});if(up.ok)audio=fa.name;else flash('声音上传失败，先上的模型仍可用')}
  else if(pendingAudio){audio=pendingAudio}
  const parts=[]; const sid='p'+Date.now().toString(36);
  for(let k=0;k<pf.length;k++){
    flash('上传零件 '+(k+1)+'/'+pf.length+'…');
    const nm=sid+'_'+k+'_'+pf[k].name;
    const up=await fetch('/api/upload?name='+encodeURIComponent(nm),{method:'PUT',body:pf[k]});
    if(!up.ok){flash('零件上传失败：'+pf[k].name);return}
    parts.push(nm);
  }
  const r=await fetch('/api/add',{method:'POST',body:JSON.stringify({
     title:t,price:p||'0',desc:$('n_desc').value,link:$('n_link').value,linkB:(($('n_linkb')||{}).value||''),
     file:f?f.name:(fa?fa.name:''),audio:audio,motion:$('n_motion').value,parts:parts})});
  if(!r.ok){flash('上架失败');return}
  const rd=await r.json().catch(()=>({}));
  $('n_title').value=$('n_price').value=$('n_desc').value=$('n_link').value='';
  $('n_file').value='';$('n_audio').value='';pendingAudio='';$('ttsMsg').textContent='';$('n_motion').value='';
  if($('n_part')) $('n_part').value='';
  flash((rd.motion?('已上架（带动作：'+rd.motion+'）'):'已上架') + (parts.length>=2?('（'+parts.length+' 个零件，可拼装）'):'')); load();
}
let pendingAudio='';
async function ttsNew(){
  const t=$('n_desc').value.trim();
  if(!t){alert('先写「商品介绍」，用它来合成语音');return}
  $('ttsMsg').textContent='合成中，稍等…';
  try{
    const r=await fetch('/api/tts',{method:'POST',body:JSON.stringify({text:t})});
    const d=await r.json();
    if(d.ok){pendingAudio=d.name;$('ttsMsg').innerHTML='<span class="ok">♪ 已合成 '+esc(d.name)+'，上架时会一起带上</span>'}
    else $('ttsMsg').textContent='合成失败（电脑得装 Windows 自带语音）';
  }catch(e){$('ttsMsg').textContent='合成失败：'+e}
}
function audioUrl(a){
  a=(a||'').trim();if(!a)return '';
  if(/^https?:\/\//i.test(a))return a;
  return '/model?f='+encodeURIComponent(a.split(/[\\/]/).pop());
}
let curAudio=null;
function playAudio(i){
  const u=audioUrl(items[i].audio);
  if(!u){alert('这件还没有语音：填一个文件名/网址，或点「合成」用介绍文字生成');return}
  if(curAudio){curAudio.pause();curAudio=null}
  curAudio=new Audio(u);
  curAudio.play().catch(()=>alert('播不出来：检查声音文件在不在 models 里'));
}
async function ttsItem(i){
  const t=(items[i].desc||'').trim()||(items[i].title||'').trim();
  if(!t){alert('先写这件的商品介绍');return}
  flash('合成语音中…');
  const r=await fetch('/api/tts',{method:'POST',body:JSON.stringify({text:t})});
  const d=await r.json();
  if(d.ok){items[i].audio=d.name;await saveAll();load();flash('♪ 已合成 '+d.name)}
  else{flash('合成失败');load()}
}
async function upMedia(i, input){
  const f = input.files[0]; if(!f) return;
  flash('上传音频…');
  const r = await fetch('/api/lyric/upload?dir=&name=' + encodeURIComponent(f.name), {method:'POST', body:f});
  const j = await r.json();
  if(!j.ok){ flash('上传失败：' + (j.err||'')); return }
  items[i].media = j.rel; items[i].mediaKind = items[i].mediaKind || 'song';
  const el = $('m_'+i); if(el) el.value = j.rel;
  touch(); flash('音频已上传：' + j.name);
}
async function upLip(i, input){
  const f = input.files[0]; if(!f) return;
  flash('上传口型声音…');
  const r = await fetch('/api/lyric/upload?dir=&name=' + encodeURIComponent(f.name), {method:'POST', body:f});
  const j = await r.json();
  if(!j.ok){ flash('上传失败：' + (j.err||'')); return }
  items[i].lipaudio = j.rel; items[i].lipsync = true;
  touch(); flash('口型声音已上传：' + j.name);
}
async function upLyric(i, key, input){
  const f = input.files[0]; if(!f) return;
  flash('上传歌词…');
  const r = await fetch('/api/lyric/upload?dir=&name=' + encodeURIComponent(f.name), {method:'POST', body:f});
  const j = await r.json();
  if(!j.ok){ flash('上传失败：' + (j.err||'')); return }
  items[i][key] = j.rel;
  const el = $((key==='wlrc'?'w_':'p_')+i); if(el) el.value = j.rel;
  touch(); flash('已选：' + j.name);
}
function flash(m){$('msg').innerHTML='<span class="ok">'+esc(m)+'</span>';setTimeout(()=>$('msg').textContent='',2500)}
function setCombo(i,k,v){
  items[i].combo = (items[i].combo||["","",""]).slice(0,3);
  while(items[i].combo.length<3) items[i].combo.push("");
  items[i].combo[k] = (v||'').trim();
  touch();
}
async function upCombo(i,k,input){
  const f = input.files[0]; if(!f) return;
  flash('上传组合成员…');
  const r = await fetch('/api/upload?kind=combo&name=' + encodeURIComponent(f.name), {method:'PUT', body:f});
  const j = await r.json();
  if(!j.ok){ flash('上传失败'); return }
  items[i].combo = (items[i].combo||["","",""]).slice(0,3);
  while(items[i].combo.length<3) items[i].combo.push("");
  items[i].combo[k] = j.name;
  touch(); flash('第 ' + (k+1) + ' 个人：' + j.name);
}
function normParts(a){
  a=(a||[]).slice(0,8);
  while(a.length<8) a.push("");
  return a;
}
function setPart(i,k,v){
  items[i].parts = normParts(items[i].parts);
  items[i].parts[k] = (v||'').trim();
  touch();
}
async function upPart(i,k,input){
  const f = input.files[0]; if(!f) return;
  flash('上传第 ' + (k+1) + ' 个零件…');
  const sid = 'p' + Date.now().toString(36);
  const nm = sid + '_' + k + '_' + f.name;
  const r = await fetch('/api/upload?name=' + encodeURIComponent(nm), {method:'PUT', body:f});
  const j = await r.json();
  if(!j.ok){ flash('零件上传失败'); return }
  items[i].parts = normParts(items[i].parts);
  items[i].parts[k] = j.name;
  await saveAll(); load(); flash('第 ' + (k+1) + ' 个零件：' + j.name);
}
async function ttsGet(){
  try{
    const d = await (await fetch('/api/ttsengine')).json();
    const c = d.cfg||{};
    $('tts_engine').value = c.engine || 'sapi';
    $('tts_api').value = c.api||''; $('tts_ref').value = c.ref||'';
    $('tts_prompt').value = c.prompt||''; $('tts_dir').value = c.sovits_dir||'';
    $('tts_exe').value = c.exe||''; $('tts_args').value = c.args||'{text} {out}';
    ttsEngineUi();
  }catch(e){}
}
function ttsEngineUi(){
  const e = $('tts_engine').value;
  $('tts_sovits').style.display = (e==='sovits')?'':'none';
  $('tts_cmd').style.display = (e==='cmd')?'':'none';
}
async function ttsSave(){
  const body = {engine:$('tts_engine').value, api:$('tts_api').value, ref:$('tts_ref').value,
                prompt:$('tts_prompt').value, sovits_dir:$('tts_dir').value,
                exe:$('tts_exe').value, args:$('tts_args').value, lang:'zh'};
  const r = await fetch('/api/ttsengine',{method:'POST',body:JSON.stringify(body)});
  $('ttsMsg').innerHTML = r.ok ? '<span class="ok">引擎已保存</span>' : '<span class="bad">保存失败</span>';
}
function ttsStart(){
  $('ttsMsg').innerHTML = '<span class="bad">网页不能拉进程：在乐铺PC 窗口底部点「🎙 语音引擎 → 启动 GPT-SoVITS」</span>';
}
async function ttsTry(){
  $('ttsMsg').textContent = '合成中，等几秒…（先点「保存引擎设置」）';
  try{
    const r = await fetch('/api/tts',{method:'POST',body:JSON.stringify({text:'欢迎光临我的小店，随便看看。'})});
    const d = await r.json();
    if(d.ok){ $('ttsMsg').innerHTML = '♪ 好了：<a href="/model?f='+encodeURIComponent(d.name)+'" target="_blank" style="color:#8cf0ce">点这里试听 '+esc(d.name)+'</a>'; }
    else { $('ttsMsg').innerHTML = '<span class="bad">合成失败：引擎没配好，或 GPT-SoVITS 服务没开</span>'; }
  }catch(e){ $('ttsMsg').innerHTML = '<span class="bad">合成失败：'+esc(e.message||e)+'</span>'; }
}
loadMotions().then(load).then(ttsGet);
</script></body></html>"""


def mime_of(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return {
        "json": "application/json; charset=utf-8",
        "glb": "model/gltf-binary",
        "gltf": "model/gltf+json",
        "ply": "application/octet-stream",
        "js": "text/javascript; charset=utf-8",
        "mjs": "text/javascript; charset=utf-8",
        "css": "text/css; charset=utf-8",
        "html": "text/html; charset=utf-8",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "bmp": "image/bmp",
        "gif": "image/gif",
        "svg": "image/svg+xml",
        "vrm": "model/gltf-binary",
        "wasm": "application/wasm",
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
    }.get(ext, "application/octet-stream")


class _DualStack(ThreadingHTTPServer):
    """同时吃 IPv4（局域网）和 IPv6（公网直连）的 HTTP 服务"""
    address_family = socket.AF_INET6
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except Exception:
            pass
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _send_file(self, path: str, ctype: str):
        """带 Range 的文件响应：音频能拖进度条定位，钉歌词才挪得到那一句"""
        try:
            size = os.path.getsize(path)
        except OSError:
            return self._send(404, b"no file", "text/plain")
        start, end, code = 0, max(0, size - 1), 200
        m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
        if m and size > 0:
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            elif b:
                start = max(0, size - int(b))
                end = size - 1
            start = min(max(0, start), size - 1)
            end = min(end, size - 1)
            if end < start:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode())

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        if LYRIC is not None and LYRIC.get(self, u):
            return
        if p.startswith("/files/"):
            rel = urllib.parse.unquote(p[len("/files/"):]).replace("/", os.sep)
            f = os.path.normpath(os.path.join(MODELS, rel))
            if f.startswith(os.path.normpath(MODELS)) and os.path.isfile(f):
                self._send_file(f, mime_of(f))
            else:
                self._send(404, b"no file", "text/plain")
            return
        if p in ("/", "/admin", "/index.html"):
            self._send(200, ADMIN_HTML.encode(), "text/html; charset=utf-8")
            return
        if p in ("/preview", "/preview.html"):
            f = os.path.join(WEB_DIR, "preview.html")
            if os.path.isfile(f):
                self._send(200, open(f, "rb").read(), "text/html; charset=utf-8")
            else:
                self._send(404, "preview missing".encode(), "text/plain")
            return
        if p.startswith("/static/"):
            rel = p[len("/static/"):].replace("\\", "/")
            f = os.path.normpath(os.path.join(WEB_DIR, rel))
            if f.startswith(os.path.normpath(WEB_DIR)) and os.path.isfile(f):
                self._send(200, open(f, "rb").read(), mime_of(f))
            else:
                self._send(404, b"no static", "text/plain")
            return
        if p.startswith("/api/catalog"):
            cur = current_shop() or {}
            self._json({"name": shop_name(), "items": catalog_for_device(),
                        "shopIcon": cur.get("icon") or "",
                        "port": HTTP_PORT, "devShop": DEV_SHOP,
                        "shops": [{"id": s.get("id"), "name": s.get("name"),
                                   "icon": s.get("icon") or "",
                                   "xianyu": s.get("xianyu"), "bili": s.get("bili")} for s in shops_list()],
                        "currentShop": cur.get("id", "")})
            return
        if p.startswith("/api/shopicon"):
            cur = current_shop() or {}
            self._json({"icon": cur.get("icon") or "", "name": cur.get("name") or ""})
            return
        if p.startswith("/api/shops"):
            self._json({"ok": True, "current": shops_data().get("current", ""),
                        "shops": shops_list()})
            return
        if p.startswith("/api/motions"):
            self._json({"ok": True, "motions": list_motions()})
            return
        if p.startswith("/api/ttsengine"):
            self._json({"ok": True, "cfg": tts_cfg(), "engine": tts_engine(),
                        "names": ENGINE_NAMES})
            return
        if p.startswith("/catalog.json"):
            if os.path.isfile(CATALOG):
                # 下架的货不能发给顾客：按 off 过滤后再发（老版本头显也不会看到）
                try:
                    _all = json.load(open(CATALOG, "r", encoding="utf-8"))
                    _vis = [x for x in _all if not x.get("off")]
                except Exception:
                    _vis = None
                body = (json.dumps(_vis, ensure_ascii=False).encode() if _vis is not None
                        else open(CATALOG, "rb").read())
                print("  → 发目录 %d 字节" % len(body), flush=True)
                self._send(200, body)
            else:
                self._send(404, b"no catalog", "text/plain")
            return
        if p.startswith("/shop.json"):
            self._send(200, json.dumps(shop_links(), ensure_ascii=False).encode(), "application/json; charset=utf-8")
            return
        if p.startswith("/icon"):
            qs = urllib.parse.parse_qs(u.query)
            name = os.path.basename(qs.get("f", [""])[0])
            f = os.path.join(ICONS, name)
            if name and os.path.isfile(f):
                body = open(f, "rb").read()
                self._send(200, body, mime_of(name))
            else:
                self._send(404, b"no icon", "text/plain")
            return
        if p.startswith("/web/"):
            # 后台自己用的小前端库（three.js 之类），只从 店/web 里发，别让外面跳出去
            rel = urllib.parse.unquote(p[len("/web/"):]).replace("\\", "/")
            bits = [x for x in rel.split("/") if x and x not in (".", "..")]
            f = os.path.join(SHOP_DIR, "web", *bits) if bits else ""
            if f and os.path.isfile(f):
                self._send(200, open(f, "rb").read(), mime_of(f))
            else:
                self._send(404, b"no web asset", "text/plain")
            return
        if p.startswith("/model"):
            qs = urllib.parse.parse_qs(u.query)
            name = os.path.basename(qs.get("f", [""])[0])
            f = os.path.join(MODELS, name)
            if os.path.isfile(f):
                body = open(f, "rb").read()
                print("  → 发模型 %s %.1fMB" % (name, len(body) / 1048576.0), flush=True)
                self._send(200, body, mime_of(name))
            else:
                print("  → 缺模型 %s" % name, flush=True)
                self._send(404, b"no model", "text/plain")
            return
        self._send(404, b"not found", "text/plain")

    def do_PUT(self):
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/api/upload"):
            qs = urllib.parse.parse_qs(u.query)
            name = os.path.basename(qs.get("name", [""])[0]) or "model.glb"
            kind = (qs.get("kind", [""])[0] or "").lower()
            data = self._body()
            if not data:
                self._json({"ok": False, "err": "empty"}, 400)
                return
            if kind == "icon":
                os.makedirs(ICONS, exist_ok=True)
                icon_name = "shopicon_%s_%s" % (time.strftime("%m%d%H%M%S"), name)
                open(os.path.join(ICONS, icon_name), "wb").write(data)
                print("  🖼 收到店铺图标 %s %.1fKB" % (icon_name, len(data) / 1024.0), flush=True)
                self._json({"ok": True, "name": icon_name, "icon": icon_name})
                return
            if kind == "motion" or name.lower().endswith((".vmd", ".json")):
                os.makedirs(DANCE_DIR, exist_ok=True)
                open(os.path.join(DANCE_DIR, name), "wb").write(data)
                print("  ⇧ 收到动作 %s %.1fKB（进动作库）" % (name, len(data) / 1024.0), flush=True)
                self._json({"ok": True, "name": name, "kind": "motion"})
                return
            os.makedirs(MODELS, exist_ok=True)
            open(os.path.join(MODELS, name), "wb").write(data)
            print("  ⇧ 收到模型 %s %.1fMB" % (name, len(data) / 1048576.0), flush=True)
            self._json({"ok": True, "name": name})
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if LYRIC is not None and LYRIC.post(self, u):
            return
        try:
            d = json.loads(self._body() or b"{}")
        except Exception:
            d = {}
        if u.path.startswith("/api/name"):
            n = (d.get("name") or "").strip() or "我的小店"
            os.makedirs(SHOP_DIR, exist_ok=True)
            open(NAME_FILE, "w", encoding="utf-8").write(n)
            cur = current_shop()
            save_shop({"id": cur.get("id"), "name": n,
                       "xianyu": cur.get("xianyu"), "bili": cur.get("bili"),
                       "wechat": cur.get("wechat")})
            print("  ✎ 店名改成「%s」" % n, flush=True)
            self._json({"ok": True})
            return

        if u.path.startswith("/api/shops"):
            op = (d.get("op") or "").strip()
            if op == "save":
                rec = save_shop(d.get("shop") or {})
                self._json({"ok": True, "shop": rec, "shops": shops_list(),
                            "current": shops_data().get("current", "")})
            elif op == "del":
                ok = del_shop((d.get("id") or "").strip())
                self._json({"ok": ok, "shops": shops_list(),
                            "current": shops_data().get("current", "")})
            elif op == "current":
                ok = set_shop_current((d.get("id") or "").strip())
                self._json({"ok": ok, "shops": shops_list(),
                            "current": shops_data().get("current", "")})
            else:
                self._json({"ok": False, "err": "bad op"}, 400)
            print("  ✎ 店铺档案：%s" % op, flush=True)
            return

        if u.path.startswith("/api/shoplinks"):
            xy = (d.get("xianyu") or "").strip()
            bl = (d.get("bili") or "").strip()
            wx = (d.get("wechat") or "").strip()
            write_links(xy, bl, wx)
            cur = current_shop()
            save_shop({"id": cur.get("id"), "name": cur.get("name") or shop_name(),
                       "xianyu": xy, "bili": bl, "wechat": wx})
            print("  ✎ 已保存卖货渠道链接（当前店铺档案）", flush=True)
            self._json({"ok": True})
            return
        if u.path.startswith("/api/ttsengine"):
            cur = tts_cfg()
            for k in list(TTS_DEFAULTS.keys()):
                if k in d:
                    cur[k] = d[k]
            save_tts_cfg(cur)
            print("  ✎ 文字生成语音引擎改成：%s" % ENGINE_NAMES.get(tts_engine(), tts_engine()), flush=True)
            self._json({"ok": True, "cfg": tts_cfg(), "engine": tts_engine()})
            return
        if u.path.startswith("/api/tts"):
            name = make_tts_wav(d.get("text") or "")
            if not name:
                self._json({"ok": False, "err": "tts failed"}, 500)
                return
            print("  ♪ 文字合成语音 %s" % name, flush=True)
            self._json({"ok": True, "name": name})
            return
        if u.path.startswith("/api/save"):
            items = d if isinstance(d, list) else d.get("items", [])
            write_catalog(items)
            print("  ✎ 已保存商品 %d 件" % len(items), flush=True)
            self._json({"ok": True})
            return
        if u.path.startswith("/api/add"):
            name = os.path.basename(d.get("file") or "")
            parts = [os.path.basename(str(x)) for x in (d.get("parts") or []) if str(x).strip()]
            parts = [x for x in parts if os.path.isfile(os.path.join(MODELS, x))]
            if not name and len(parts) < 2:
                self._json({"ok": False, "err": "no file"}, 400)
                return
            items = read_catalog()
            mid = (d.get("motion") or "").strip()
            model_name, label = (name or parts[0]), ""
            if mid:                                  # 上架时就把动作烘进模型
                baked, err = bake_motion(os.path.join(MODELS, name or parts[0]), mid)
                if baked:
                    model_name, label = baked, motion_label(mid)
                else:
                    print("  ！动作没套上：%s" % err, flush=True)
            item = {
                "title": d.get("title") or model_name,
                "price": d.get("price") or "0",
                "desc": d.get("desc") or "",
                "link": d.get("link") or "",
                "linkB": d.get("linkB") or "",
                "path": DEV_SHOP + model_name,
                "src": name or parts[0],
                "idx": len(items),
            }
            if len(parts) >= 2:                       # 可拼装：零件一起写进目录
                item["parts"] = parts
                item["asm"] = True
            if label:
                item["motion"] = mid
                item["motionLabel"] = label
            audio = (d.get("audio") or "").strip()
            if audio:
                item["audio"] = audio if audio.lower().startswith("http") else os.path.basename(audio)
            items.append(item)
            write_catalog(items)
            print("  ＋ 上架「%s」 模型=%s%s" % (d.get("title"), model_name,
                                              ("  动作=" + label) if label else ""), flush=True)
            self._json({"ok": True, "model": model_name, "motion": label})
            return
        if u.path.startswith("/api/applymotion"):
            items = read_catalog()
            try:
                i = int(d.get("i"))
                it = items[i]
            except Exception:
                self._json({"ok": False, "err": "没有这件商品"}, 400)
                return
            src = os.path.basename(it.get("src") or os.path.basename(it.get("path") or ""))
            mid = (d.get("motion") or "").strip()
            if not mid:                              # 取消动作 → 回到原模型
                it.pop("motion", None)
                it.pop("motionLabel", None)
                it["path"] = DEV_SHOP + src
                write_catalog(items)
                print("  ✦ 取消动作「%s」" % it.get("title"), flush=True)
                self._json({"ok": True, "cleared": True})
                return
            baked, err = bake_motion(os.path.join(MODELS, src), mid)
            if not baked:
                self._json({"ok": False, "err": err}, 500)
                return
            it["src"] = src
            it["path"] = DEV_SHOP + baked
            it["motion"] = mid
            it["motionLabel"] = motion_label(mid)
            write_catalog(items)
            print("  ✦ 「%s」换成动作 %s" % (it.get("title"), it["motionLabel"]), flush=True)
            self._json({"ok": True, "model": baked, "motion": it["motionLabel"]})
            return
        if u.path.startswith("/api/bakecombo"):
            items = read_catalog()
            try:
                i = int(d.get("i"))
                k = int(d.get("k"))
                it = items[i]
            except Exception:
                self._json({"ok": False, "err": "没有这件商品"}, 400)
                return
            cms = it.get("comboMotions") or ["", "", ""]
            mid = (cms[k] if k < len(cms) else "") or ""
            if not mid:
                self._json({"ok": False, "err": "这个位置还没选动作"}, 400)
                return
            names = it.get("combo") or ["", "", ""]
            src_name = (names[k] if k < len(names) else "") or ""
            src = os.path.join(MODELS, os.path.basename(src_name))
            if not src_name or not os.path.isfile(src):
                self._json({"ok": False, "err": "这个位置还没选模型（先传模型或填文件名）"}, 400)
                return
            stem = os.path.splitext(os.path.basename(src))[0]
            out_name = "%s_c%d_dance.vrm" % (stem, k)
            if mid.startswith("dance:"):
                out_name = "%s_c%d_%s" % (stem, k, os.path.basename(mid[len("dance:"):]).rsplit(".", 1)[0] + ".vrm")
            got, err = bake_combo_member(src, mid, out_name)
            if not got:
                self._json({"ok": False, "err": err}, 400)
                return
            cm = list(it.get("combo") or ["", "", ""])
            while len(cm) < 3:
                cm.append("")
            cm[k] = got
            it["combo"] = cm[:3]
            write_catalog(items)
            self._json({"ok": True, "name": got, "label": motion_label(mid)})
            return
        self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


def serve_http():
    if not SHOP_OPEN["v"]:
        return
    _HTTP_ALIVE["v"] = True
    try:
        # 双栈：IPv4 局域网 + 公网 IPv6 直连（IPv6 不用路由器做端口映射，大模型也能全速搬）
        try:
            srv = _DualStack(("::", HTTP_PORT), Handler)
        except Exception as e6:
            print("IPv6 双栈绑不上（%s），退回只做 IPv4" % e6, flush=True)
            srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
        _SRV["s"] = srv
        print("HTTP  %d 已就绪（后台 http://127.0.0.1:%d/admin）" % (HTTP_PORT, HTTP_PORT), flush=True)
        srv.serve_forever()
    except Exception as e:
        if SHOP_OPEN["v"]:
            print("HTTP 起不来：%s" % e, flush=True)
    finally:
        _SRV["s"] = None
        _HTTP_ALIVE["v"] = False


def serve_discovery():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", UDP_PORT))
    while True:
        try:
            data, addr = s.recvfrom(1024)
        except Exception:
            continue
        if data.strip() == (MAGIC + " DISCOVER").encode():
            if not SHOP_OPEN["v"]:
                continue        # 关店了就别回应，免得头显以为店还开着
            print("  ← 有人找店 %s，已回应" % addr[0], flush=True)
            s.sendto(("%s|%s|%d|PC" % (MAGIC, shop_name(), HTTP_PORT)).encode(), addr)


def serve_voice():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", VOICE_PORT))
    peers = set()
    while True:
        try:
            data, addr = s.recvfrom(4096)
        except Exception:
            continue
        if data[: len(TOKEN)] == TOKEN:
            if addr not in peers:
                peers.add(addr)
                print("  ♪ 有人连上语音 %s（房间共 %d 人）" % (addr[0], len(peers)), flush=True)
            try:
                s.sendto(TOKEN, addr)
            except Exception:
                pass
            continue
        if len(data) >= 320:
            if addr not in peers:
                peers.add(addr)
            for a in list(peers):
                if a == addr:
                    continue
                try:
                    s.sendto(data, a)
                except Exception:
                    peers.discard(a)


def local_ips():
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    # 家用的 192.168.x 排最前，其次 10.x，最后才是虚拟网卡（172.x 之类），公告栏用第一个
    def rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            return 3
        return 2
    return sorted(ips, key=rank)


# ---------- 公网：隧道 + 公告栏 ----------
NTFY_TOPIC = "itemshop_rooms_v1"
PUBLIC_URL = {"v": ""}

# ---------- 开店 / 关店 状态 ----------
# 开店 = HTTP 服务 + 局域网发现 + 公网隧道都在跑（头显这时能进店）
# 关店 = 把上面这些停掉，窗口还留着，随时能再开
SHOP_OPEN = {"v": True}
_SRV = {"s": None}
_TUN = {"p": None}
_HTTP_ALIVE = {"v": False}
_TUN_ALIVE = {"v": False}
ID_FILE = os.path.join(SHOP_DIR, "pc_id.txt")


def device_id() -> str:
    try:
        if os.path.isfile(ID_FILE):
            s = open(ID_FILE, encoding="utf-8").read().strip()
            if s:
                return s
    except Exception:
        pass
    s = "pc-" + uuid.uuid4().hex[:10]
    try:
        open(ID_FILE, "w", encoding="utf-8").write(s)
    except Exception:
        pass
    return s


def start_tunnel():
    """用 ssh 起一条 serveo 隧道，把公网 https 地址抓出来；没有 ssh 就只做局域网"""
    ssh = shutil.which("ssh") or r"C:\WINDOWS\System32\OpenSSH\ssh.exe"
    _TUN_ALIVE["v"] = True
    try:
        while True:
            if not SHOP_OPEN["v"]:
                time.sleep(1)
                continue
            try:
                print("  ☁ 正在申请公网地址…", flush=True)
                p = subprocess.Popen(
                    [ssh, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=NUL",
                     "-o", "ServerAliveInterval=30", "-R", "80:127.0.0.1:%d" % HTTP_PORT, "serveo.net"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                    encoding="utf-8", errors="replace",
                    creationflags=(0x08000000 if os.name == "nt" else 0),   # 不弹黑窗口（pythonw 下 ssh 会自带一个）
                )
                _TUN["p"] = p
                for line in p.stdout:
                    m = re.search(r"https://[A-Za-z0-9\-\.]+serveousercontent\.com", line)
                    if m:
                        PUBLIC_URL["v"] = m.group(0).rstrip("/")
                        print("  ☁ 公网地址：%s" % PUBLIC_URL["v"], flush=True)
                print("  ☁ 公网隧道断了，10 秒后重连…", flush=True)
            except Exception as e:
                print("  ☁ 公网隧道起不来：%s（只能局域网）" % e, flush=True)
            finally:
                _TUN["p"] = None
                PUBLIC_URL["v"] = ""
            time.sleep(10)
    finally:
        _TUN_ALIVE["v"] = False


def is_open() -> bool:
    """店是不是开着（HTTP + 发现 + 隧道在跑）"""
    return bool(SHOP_OPEN["v"])


def open_shop():
    """开店：把 HTTP 服务、公网隧道拉起来，头显这会儿就能进"""
    if SHOP_OPEN["v"] and _HTTP_ALIVE["v"]:
        return True
    SHOP_OPEN["v"] = True
    if not _HTTP_ALIVE["v"]:
        threading.Thread(target=serve_http, daemon=True).start()
    if not _TUN_ALIVE["v"]:
        threading.Thread(target=start_tunnel, daemon=True).start()
    print("  🟢 开店：房间已开，头显可以进了", flush=True)
    return True


def close_shop():
    """关店：停 HTTP、停隧道、不再回应找店；窗口留着，随时能再开"""
    SHOP_OPEN["v"] = False
    p = _TUN.get("p")
    if p:
        try:
            p.terminate()
        except Exception:
            pass
        _TUN["p"] = None
    s = _SRV.get("s")
    if s:
        try:
            s.shutdown()
        except Exception:
            pass
        try:
            s.server_close()
        except Exception:
            pass
        _SRV["s"] = None
    PUBLIC_URL["v"] = ""
    print("  🔴 关店：房间已关，头显进不来了", flush=True)
    return True


def public_ipv6() -> str:
    """本机能出公网的 IPv6（家里人宽带基本都有，用它直连不用做端口映射）"""
    for target in ("2400:3200::1", "2400:da00::6666"):
        try:
            s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            try:
                s.connect((target, 53))
                a = s.getsockname()[0].split("%")[0]
            finally:
                s.close()
            if a and not a.startswith("fe80") and not a.startswith("fd") and not a.startswith("fc") and a != "::1":
                return a
        except Exception:
            continue
    return ""


def public_ok(u: str) -> bool:
    """公网地址自己能不能访问：隧道断了就别把死链接发到公告栏上"""
    if not u:
        return False
    try:
        req = urllib.request.Request(u.rstrip("/") + "/catalog.json",
                                     headers={"User-Agent": "ItemShop/1.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def announce_loop():
    """每 50 秒把自己挂到公网公告栏，谁开着头显 App 都能搜到"""
    dev = device_id()
    url = "https://ntfy.sh/" + NTFY_TOPIC
    while True:
        if not SHOP_OPEN["v"]:
            time.sleep(50)
            continue
        try:
            ips = local_ips()
            pu = PUBLIC_URL["v"]
            if pu and not public_ok(pu):
                print("  ☁ 公网地址这会儿不通，先只挂局域网", flush=True)
                pu = ""
            body = json.dumps({
                "id": dev,
                "name": shop_name() + " · 电脑",
                "ip": ips[0] if ips else "",
                "port": HTTP_PORT,
                "url": pu,
                "ts": int(time.time()),
            }).encode()
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "text/plain; charset=utf-8"})
            urllib.request.urlopen(req, timeout=8).read()
            # 再来一条 IPv6 直连的：不经过隧道，别人在公网直接连我家宽带，大文件也搬得动
            v6 = public_ipv6()
            if v6:
                body6 = json.dumps({
                    "id": dev + "-v6",
                    "name": shop_name() + " · 电脑 · IPv6",
                    "ip": v6,
                    "port": HTTP_PORT,
                    "url": "",
                    "ts": int(time.time()),
                }).encode()
                req6 = urllib.request.Request(url, data=body6, method="POST",
                                              headers={"Content-Type": "text/plain; charset=utf-8"})
                urllib.request.urlopen(req6, timeout=8).read()
        except Exception as e:
            print("  ☁ 公告失败：%s" % e, flush=True)
        time.sleep(50)


def main():
    os.makedirs(MODELS, exist_ok=True)
    print("=" * 50)
    print(" 欢乐店铺 PC · 电脑当服务器")
    print(" 店名：%s" % shop_name())
    print(" 后台：http://127.0.0.1:%d/admin" % HTTP_PORT)
    print(" 本机 IP：%s" % (", ".join(local_ips()) or "没查到"))
    print(" 公网 IPv6：%s" % (public_ipv6() or "没有（只能走隧道）"))
    print(" 商品：%s" % CATALOG)
    print(" 模型：%s" % MODELS)
    print(" 头显里点“进别人的店”就能进来；这个窗口别关。")
    print("=" * 50, flush=True)
    threading.Thread(target=serve_discovery, daemon=True).start()
    threading.Thread(target=serve_voice, daemon=True).start()
    threading.Thread(target=serve_http, daemon=True).start()
    threading.Thread(target=start_tunnel, daemon=True).start()
    threading.Thread(target=announce_loop, daemon=True).start()
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        print("已关闭")


if __name__ == "__main__":
    main()

