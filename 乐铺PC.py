# -*- coding: utf-8 -*-
"""乐铺PC · 带界面的电脑端（原生窗口，不是网页）。

左边商品列表，右边改这件商品（名称/价格/介绍/闲鱼链接/摆放），
上架新商品走弹窗；顶部改店名，底部显示公网地址。
HTTP 8765 / 发现 8766 / 语音 8767 / 公网隧道 / 公网公告 都在后台线程里跑。
"""
import os
import sys
import shutil
import subprocess
import threading
import time
import traceback
import webbrowser

# 打包成 exe 后 __file__ 在临时解包目录，数据要按 exe 所在文件夹找
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

LOG_DIR = os.path.join(BASE, "店")
os.makedirs(LOG_DIR, exist_ok=True)
LOG = os.path.join(LOG_DIR, "乐铺PC.log")

# 模型预览图（跟官方样例后台同一套 Blender 渲染）
PROJ = os.path.dirname(BASE)
TOOLS = os.path.join(PROJ, "tools")
RENDER = os.path.join(TOOLS, "render_glb.py")
BLENDER = r"D:\SteamLibrary\steamapps\common\Blender\blender.exe"
THUMBS = os.path.join(LOG_DIR, "缩略图")
os.makedirs(THUMBS, exist_ok=True)
try:
    _log = open(LOG, "a", encoding="utf-8", buffering=1)
    sys.stdout = _log
    sys.stderr = _log
except Exception:
    pass


def log(*a):
    try:
        print(*a, flush=True)
    except Exception:
        pass


def excepthook(t, v, tb):
    log("".join(traceback.format_exception(t, v, tb)))
    try:
        import tkinter.messagebox as mb
        mb.showerror("乐铺PC 出错", "%s: %s" % (t.__name__, v))
    except Exception:
        pass


sys.excepthook = excepthook

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import 店主模式 as be

from PIL import Image, ImageTk


def apply_icon(win):
    """给窗口装上乐铺图标。
    Tk 自带的默认图标是一根羽毛，而 wm iconbitmap 读中文路径的 .ico 会静默失败，
    所以先用 PIL 把 logo.png 读进来走 iconphoto（任何路径都吃得下），再退回 .ico。
    返回 True 表示这次真把图标换上了。"""
    bases = [BASE, getattr(sys, "_MEIPASS", BASE)]
    for base in bases:
        png = os.path.join(base, "logo.png")
        if os.path.isfile(png):
            try:
                im = Image.open(png).convert("RGBA").resize((256, 256), Image.LANCZOS)
                ph = ImageTk.PhotoImage(im)
                win.iconphoto(True, ph)
                win._lep_icon_ref = ph          # 必须留引用，否则照片被回收、图标又变回羽毛
                return True
            except Exception:
                pass
        ico = os.path.join(base, "logo.ico")
        if os.path.isfile(ico):
            try:
                win.iconbitmap(ico)
                return True
            except Exception:
                pass
    return False


BG = "#0f1621"
CARD = "#16202e"
CARD2 = "#1b2637"
LINE = "#243449"
FG = "#dce6f2"
SUB = "#8ea3bd"
OK = "#8cf0ce"
BLUE = "#2f6df6"
FONT = ("Microsoft YaHei", 10)
FONT_B = ("Microsoft YaHei", 10, "bold")
FONT_T = ("Microsoft YaHei", 15, "bold")

MODEL_EXT = (".vrm", ".glb", ".gltf", ".obj", ".fbx", ".ply", ".spz", ".spz4", ".sog")


def _mark_links(it) -> str:
    """列表里那格只显示「这件自己的链接有没有填」"""
    m = []
    if (it.get("link") or "").strip():
        m.append("闲鱼✓")
    if (it.get("linkB") or "").strip():
        m.append("B站✓")
    return " ".join(m) if m else "（用全店首页）"


def thumb_path(model_name):
    """模型对应的预览图存哪"""
    return os.path.join(THUMBS, os.path.splitext(os.path.basename(model_name))[0] + ".png")


def make_thumb(model_name, force=False):
    """用 Blender 渲一张这个模型的预览图（约 5~10 秒），返回图片路径或 None"""
    name = os.path.basename(model_name or "")
    src = os.path.join(be.MODELS, name)
    if not name.lower().endswith(MODEL_EXT) or not os.path.isfile(src):
        return None
    out = thumb_path(name)
    if os.path.isfile(out) and not force:
        return out
    tmpd = os.path.join(THUMBS, "_tmp_" + os.path.splitext(name)[0])
    shutil.rmtree(tmpd, ignore_errors=True)
    os.makedirs(tmpd, exist_ok=True)
    try:
        subprocess.run([BLENDER, "-b", "--python", RENDER, "--", src, tmpd, "12"],
                       capture_output=True, text=True, timeout=240)
    except Exception as e:
        log("预览图失败", e)
    png = os.path.join(tmpd, "f0012.png")
    ok = None
    if os.path.isfile(png):
        shutil.copy2(png, out)
        ok = out
    shutil.rmtree(tmpd, ignore_errors=True)
    return ok



class App:
    _NO_MOTION = "（不套动作 · 静止）"

    def __init__(self, root):
        self.root = root
        self.items = []
        self.cur = -1
        self.photo = None
        self.motions = be.list_motions()

        root.title("乐铺PC · 电脑当服务器")
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        # 留出标题栏和任务栏的余量，保证底部那条「公网 / 语音引擎」不会被挤到屏幕外
        w, h = min(1336, sw - 48), min(860, sh - 56)
        root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 8)))
        root.minsize(1000, 620)
        root.configure(bg=BG)
        # 下拉列表（那个弹出的小窗）也按暗色走，不然白底浅字看不清
        try:
            root.option_add("*TCombobox*Listbox.background", "#0b111a")
            root.option_add("*TCombobox*Listbox.foreground", "#dce6f2")
            root.option_add("*TCombobox*Listbox.selectBackground", "#1f3a63")
            root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        except Exception:
            pass
        try:
            apply_icon(root)
        except Exception:
            pass

        self._style()
        self._top()
        self._bottom()
        self._body()

        # 改完自动存：商品面板里任何一项改动，约 1 秒后自动写进 catalog.json
        self._fill_guard = False
        self._autosave_job = None
        for _v in (self.v_title, self.v_price, self.v_link, self.v_linkb, self.v_desc,
                   self.v_audio, self.v_shop, self.v_px, self.v_py, self.v_pz,
                   self.v_sk, self.v_ry, self.v_spin):
            try:
                _v.trace_add("write", self._mark_dirty)
            except Exception:
                pass

        self.reload()
        if self.items:
            self.cur = 0
            self.tree.selection_set("0")
            self.on_select()
        self.tick()
        self.auto_thumbs()

    # ── 外观 ──────────────────────────────────────────
    def _style(self):
        s = ttk.Style()
        try:
            s.theme_use("clam")
        except Exception:
            pass
        s.configure(".", background=BG, foreground=FG, font=FONT)
        s.configure("TFrame", background=BG)
        s.configure("Card.TFrame", background=CARD)
        s.configure("Card2.TFrame", background=CARD2)
        s.configure("TLabel", background=BG, foreground=FG, font=FONT)
        s.configure("Sub.TLabel", background=BG, foreground=SUB, font=FONT)
        s.configure("Card.TLabel", background=CARD, foreground=FG, font=FONT)
        s.configure("CardTitle.TLabel", background=CARD, foreground="#ffffff", font=FONT_B)
        s.configure("CardSub.TLabel", background=CARD, foreground=SUB, font=FONT)
        s.configure("Title.TLabel", background=BG, foreground="#ffffff", font=FONT_T)
        s.configure("Ok.TLabel", background=BG, foreground=OK, font=FONT)
        s.configure("Pill.TLabel", background="#122a25", foreground=OK, font=FONT, padding=(8, 2))
        s.configure("Sep.TSeparator", background=LINE)

        # 按钮：暗底、平边、悬停提亮（原来是 clam 的浅灰白，很难看）
        s.configure("TButton", font=FONT, padding=(11, 5), relief="flat",
                    background="#1d2a3c", foreground=FG,
                    bordercolor=LINE, lightcolor="#1d2a3c", darkcolor="#1d2a3c",
                    focuscolor="#1d2a3c")
        s.map("TButton",
              background=[("pressed", "#31445e"), ("active", "#27374d")],
              foreground=[("active", "#ffffff"), ("disabled", "#5d6f86")],
              bordercolor=[("active", "#3c5578")])
        s.configure("Ghost.TButton", font=FONT, padding=(11, 5), relief="flat",
                    background="#22314a", foreground=FG,
                    bordercolor="#2c3d58", lightcolor="#22314a", darkcolor="#22314a",
                    focuscolor="#22314a")
        s.map("Ghost.TButton", background=[("active", "#2d4058"), ("pressed", "#33496a")],
              foreground=[("active", "#ffffff")])
        s.configure("Accent.TButton", font=FONT_B, padding=(13, 6), relief="flat",
                    background=BLUE, foreground="#ffffff", bordercolor=BLUE,
                    lightcolor=BLUE, darkcolor=BLUE, focuscolor=BLUE)
        s.map("Accent.TButton", background=[("active", "#4a80ff"), ("pressed", "#2a5fe0")],
              bordercolor=[("active", "#4a80ff")])
        s.configure("Danger.TButton", font=FONT, padding=(11, 5), relief="flat",
                    background="#3a2130", foreground="#ff9aa8", bordercolor="#57303f",
                    lightcolor="#3a2130", darkcolor="#3a2130", focuscolor="#3a2130")
        s.map("Danger.TButton", background=[("active", "#4a293b")], foreground=[("active", "#ffc2cc")])

        # 勾选框：所有状态都保持暗底，点上去不会整块变白
        for sty, bgc in (("TCheckbutton", CARD), ("Page.TCheckbutton", BG)):
            s.configure(sty, background=bgc, foreground=FG, font=FONT, focuscolor=bgc,
                        indicatorbackground="#0b111a", indicatorforeground="#ffffff",
                        indicatorrelief="flat", indicatormargin=(0, 2, 7, 2),
                        padding=(2, 2), borderwidth=0)
            s.map(sty,
                  background=[("active", bgc), ("pressed", bgc), ("selected", bgc), ("focus", bgc)],
                  foreground=[("disabled", SUB), ("active", "#ffffff"), ("selected", FG)],
                  indicatorbackground=[("selected", BLUE), ("pressed", "#0b111a"),
                                       ("active", "#0b111a"), ("focus", "#0b111a")],
                  indicatorforeground=[("selected", "#ffffff"), ("disabled", "#5d6f86")])

        s.configure("TEntry", fieldbackground="#0b111a", foreground=FG, insertcolor=FG,
                    bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, padding=(6, 4))
        s.map("TEntry", bordercolor=[("focus", "#3c7bff")], fieldbackground=[("focus", "#0b111a")])
        s.configure("TCombobox", fieldbackground="#0b111a", background="#22314a", foreground=FG,
                    arrowcolor=FG, selectbackground="#0b111a", selectforeground=FG,
                    bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, padding=(6, 4))
        s.map("TCombobox",
              fieldbackground=[("readonly", "#0b111a"), ("focus", "#0b111a")],
              foreground=[("readonly", FG), ("focus", FG)],
              selectbackground=[("readonly", "#0b111a")],
              selectforeground=[("readonly", FG)],
              bordercolor=[("focus", "#3c7bff")],
              arrowcolor=[("active", "#ffffff")])

        s.configure("TScrollbar", background="#22314a", troughcolor=BG, bordercolor=BG,
                    arrowcolor=SUB, lightcolor="#22314a", darkcolor="#22314a", relief="flat")
        s.map("TScrollbar", background=[("active", "#2f4258")], arrowcolor=[("active", "#ffffff")])

        s.configure("Treeview", background="#0b111a", fieldbackground="#0b111a",
                    foreground=FG, rowheight=46, font=FONT, borderwidth=0, relief="flat")
        s.configure("Treeview.Heading", background="#1b2636", foreground="#a9bdd6",
                    font=FONT_B, relief="flat", borderwidth=0, padding=(8, 8))
        s.map("Treeview.Heading", background=[("active", "#22314a")], foreground=[("active", "#ffffff")])
        s.map("Treeview", background=[("selected", "#1f3a63")], foreground=[("selected", "#ffffff")])

    def _top(self):
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=16, pady=(12, 8))

        try:
            im = Image.open(os.path.join(BASE, "logo.png")).convert("RGBA").resize((42, 42), Image.LANCZOS)
            self.photo = ImageTk.PhotoImage(im)
            ttk.Label(bar, image=self.photo).pack(side="left", padx=(0, 12))
        except Exception:
            pass

        ttk.Label(bar, text="乐铺PC", style="Title.TLabel").pack(side="left")
        ttk.Label(bar, text="·  电脑当服务器", style="Sub.TLabel").pack(side="left", padx=(8, 18))

        ttk.Button(bar, text="复制公网地址", command=self.copy_url).pack(side="right")
        self.btn_shop = ttk.Button(bar, text="", style="Accent.TButton", command=self.toggle_shop)
        self.btn_shop.pack(side="right", padx=(0, 10))
        self._shop_ui()
        ttk.Label(bar, text="当前店", style="Sub.TLabel").pack(side="left")
        self.name_var = tk.StringVar(value=be.shop_name())
        ttk.Label(bar, textvariable=self.name_var, style="Pill.TLabel").pack(side="left", padx=(6, 8))
        ttk.Button(bar, text="🏪 店铺档案", command=self.shop_manage).pack(side="left")

        ttk.Separator(self.root, orient="horizontal", style="Sep.TSeparator").pack(
            fill="x", padx=16, pady=(0, 8))

    def _body(self):
        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True, padx=16, pady=6)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=0, minsize=372)
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew")

        head = ttk.Frame(left)
        head.pack(fill="x", pady=(0, 2))
        ttk.Label(head, text="商品列表", style="Title.TLabel", font=FONT_B).pack(side="left")
        self.st_count = ttk.Label(head, text="", style="Pill.TLabel")
        self.st_count.pack(side="left", padx=10)
        ttk.Button(head, text="刷新", command=self.reload).pack(side="right")

        holder = tk.Frame(left, bg=LINE)
        holder.pack(fill="both", expand=True, pady=(6, 0))
        wrap = ttk.Frame(holder)
        wrap.pack(fill="both", expand=True, padx=1, pady=1)
        cols = ("idx", "title", "price", "link", "model")
        self.tree = ttk.Treeview(wrap, columns=cols, show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="预览")
        self.tree.column("#0", width=64, minwidth=64, stretch=False, anchor="center")
        for c, t, w in (("idx", "#", 32), ("title", "商品名", 120), ("price", "价格", 62),
                        ("link", "商品链接", 105), ("model", "模型文件", 92)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w", stretch=(c == "link"))
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        # 右侧可滚动（屏幕矮的时候往下滑，不会把下面按钮顶出窗口）
        rwrap = ttk.Frame(body)
        rwrap.grid(row=0, column=1, sticky="ns", padx=(14, 0))
        self.r_canvas = tk.Canvas(rwrap, bg=CARD, highlightthickness=1, highlightbackground=LINE,
                                  width=372, bd=0)
        r_sb = ttk.Scrollbar(rwrap, orient="vertical", command=self.r_canvas.yview)
        self.r_canvas.configure(yscrollcommand=r_sb.set)
        r_sb.pack(side="right", fill="y")
        self.r_canvas.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(self.r_canvas, style="Card.TFrame")
        self._r_win = self.r_canvas.create_window((0, 0), window=right, anchor="nw")
        right.bind("<Configure>", lambda e: self.r_canvas.configure(scrollregion=self.r_canvas.bbox("all")))
        self.r_canvas.bind("<Configure>", lambda e: self.r_canvas.itemconfigure(self._r_win, width=e.width))
        self.r_canvas.bind("<Enter>", lambda e: self.r_canvas.bind_all("<MouseWheel>", self._wheel))
        self.r_canvas.bind("<Leave>", lambda e: self.r_canvas.unbind_all("<MouseWheel>"))
        right.bind("<Enter>", lambda e: self.r_canvas.bind_all("<MouseWheel>", self._wheel))
        right.bind("<Leave>", lambda e: self.r_canvas.unbind_all("<MouseWheel>"))

        ttk.Label(right, text="编辑选中的商品", style="CardTitle.TLabel").pack(anchor="w", pady=(12, 8))

        # 3D 预览图（跟官方样例后台一样的小图标 + 大图）
        self.lbl_pv = ttk.Label(right, style="Card.TLabel", anchor="center",
                                text="选中商品后这里显示它的 3D 预览图")
        self.lbl_pv.pack(fill="x", pady=(2, 2))
        pvb = ttk.Frame(right, style="Card.TFrame")
        pvb.pack(fill="x", pady=(0, 4))
        ttk.Button(pvb, text="🎬 出预览图", command=self.gen_thumb).pack(side="left")
        ttk.Button(pvb, text="🧊 看这件 3D", command=self.preview).pack(side="left", padx=(6, 0))

        self.v_title = tk.StringVar()
        self.v_price = tk.StringVar()
        self.v_link = tk.StringVar()
        self.v_linkb = tk.StringVar()
        self.v_desc = tk.StringVar()
        self.v_audio = tk.StringVar()
        self.v_px, self.v_py, self.v_pz = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.v_sk, self.v_ry = tk.StringVar(), tk.StringVar()
        self.v_spin = tk.BooleanVar(value=False)

        # 摆放控制放最上面，不用往下滑就能看见
        rf = ttk.Frame(right, style="Card.TFrame")
        rf.pack(fill="x", pady=(2, 4))
        ttk.Checkbutton(rf, text="自动旋转（进店默认转 · 头显里可停）", style="TCheckbutton",
                        variable=self.v_spin).pack(anchor="w")
        rf2 = ttk.Frame(right, style="Card.TFrame")
        rf2.pack(fill="x", pady=(2, 8))
        ttk.Button(rf2, text="↩ 掉头 180°", command=self.flip_180).pack(side="left")
        ttk.Button(rf2, text="↺ 复位 0°", command=self.reset_ry).pack(side="left", padx=6)

        def row(label, var, hint=""):
            f = ttk.Frame(right, style="Card.TFrame")
            f.pack(fill="x", pady=3)
            ttk.Label(f, text=label, style="CardSub.TLabel", width=8).pack(side="left")
            ttk.Entry(f, textvariable=var, width=14).pack(side="left", fill="x", expand=True)
            if hint:
                ttk.Label(f, text=hint, style="CardSub.TLabel").pack(side="left", padx=(6, 0))

        row("商品名", self.v_title)
        row("价格", self.v_price)
        sf = ttk.Frame(right, style="Card.TFrame")
        sf.pack(fill="x", pady=3)
        ttk.Label(sf, text="这件挂在", style="CardSub.TLabel", width=8).pack(side="left")
        self.v_shop = tk.StringVar()
        self.cb_shop = ttk.Combobox(sf, textvariable=self.v_shop, state="readonly")
        self.cb_shop.pack(side="left", fill="x", expand=True)
        ttk.Button(sf, text="店铺档案", command=self.shop_manage).pack(side="left", padx=(6, 0))
        row("闲鱼·这件", self.v_link)
        row("B站·这件", self.v_linkb)
        row("介绍", self.v_desc)
        af = ttk.Frame(right, style="Card.TFrame")
        af.pack(fill="x", pady=2)
        ttk.Label(af, text="这件配的音频", style="CardSub.TLabel", width=8).pack(side="left")
        ttk.Entry(af, textvariable=self.v_audio).pack(side="left", fill="x", expand=True)
        ttk.Button(af, text="📁 选音频", width=7, command=self.pick_audio).pack(side="left", padx=(4, 0))
        ttk.Button(af, text="♪", width=3, command=self.tts_cur).pack(side="left", padx=(2, 0))
        ttk.Button(af, text="▶", width=3, command=self.play_cur).pack(side="left", padx=(2, 0))

        # ── 动作（下拉选一个，点「套用动作」就烘进这个 .vrm） ──
        ttk.Separator(right, orient="horizontal", style="Sep.TSeparator").pack(fill="x", pady=(12, 8))
        ttk.Label(right, text="动作（选一段 → 点「套用动作」就烘进模型）",
                  style="CardTitle.TLabel", font=FONT_B).pack(anchor="w", pady=(0, 4))
        mf = ttk.Frame(right, style="Card.TFrame")
        mf.pack(fill="x")
        self.v_motion = tk.StringVar(value=self._NO_MOTION)
        self.cb_motion = ttk.Combobox(mf, textvariable=self.v_motion, state="readonly",
                                      values=self._motion_values())
        self.cb_motion.pack(fill="x")
        mf2 = ttk.Frame(right, style="Card.TFrame")
        mf2.pack(fill="x", pady=(4, 0))
        ttk.Button(mf2, text="🎞 套用动作", command=self.apply_motion_cur).pack(side="left")
        ttk.Button(mf2, text="＋上传动作", command=self.upload_motion).pack(side="left", padx=(6, 0))

        # ── 可拼装零件（≥2 个，头显里这件就多一个「拼装」键）──
        ttk.Separator(right, orient="horizontal", style="Sep.TSeparator").pack(fill="x", pady=(12, 8))
        ttk.Label(right, text="可拼装零件（≥2 个 · 头显里这件就有「拼装」键）",
                  style="CardTitle.TLabel", font=FONT_B).pack(anchor="w", pady=(0, 4))
        self.lst_parts = tk.Listbox(right, height=4, bg=BG, fg=FG, bd=0,
                                    highlightthickness=1, highlightbackground="#22314a",
                                    selectmode="extended")
        self.lst_parts.pack(fill="x")
        pf = ttk.Frame(right, style="Card.TFrame")
        pf.pack(fill="x", pady=(4, 0))
        ttk.Button(pf, text="＋ 加零件", command=self.add_parts).pack(side="left")
        ttk.Button(pf, text="去掉选中的", command=self.del_parts_sel).pack(side="left", padx=6)
        ttk.Button(pf, text="清空零件", command=self.clear_parts).pack(side="left")

        ttk.Separator(right, orient="horizontal", style="Sep.TSeparator").pack(fill="x", pady=(12, 8))
        ttk.Label(right, text="摆放（左右/上下/前后 米 · 大小倍数 · 朝向度）",
                  style="CardTitle.TLabel", font=FONT_B).pack(anchor="w", pady=(0, 4))
        grid = ttk.Frame(right, style="Card.TFrame")
        grid.pack(fill="x")
        for lbl, var in (("左右", self.v_px), ("上下", self.v_py), ("前后", self.v_pz),
                         ("大小", self.v_sk), ("朝向", self.v_ry)):
            f = ttk.Frame(grid, style="Card.TFrame")
            f.pack(side="left", padx=(0, 5))
            ttk.Label(f, text=lbl, style="CardSub.TLabel").pack()
            ttk.Entry(f, textvariable=var, width=6).pack()

        # 展示：勾上就自动旋转；掉头就是把朝向 +180°


        ttk.Separator(right, orient="horizontal", style="Sep.TSeparator").pack(fill="x", pady=(12, 10))
        f2 = ttk.Frame(right, style="Card.TFrame")
        f2.pack(fill="x", pady=(0, 14))
        ttk.Button(f2, text="保存这件", style="Accent.TButton", command=self.save_item).pack(side="left")
        ttk.Button(f2, text="预览", command=self.preview).pack(side="left", padx=6)
        ttk.Button(f2, text="删除", style="Danger.TButton", command=self.del_item).pack(side="left")
        self.st_saved = ttk.Label(f2, text="改完自动保存", style="CardSub.TLabel")
        self.st_saved.pack(side="right", padx=(0, 4))

    # ── 可拼装零件 ─────────────────────────────────────
    def _parts_of(self, it):
        return [str(x) for x in (it.get("parts") or []) if x and str(x).strip()]

    def _refresh_parts(self):
        try:
            self.lst_parts.delete(0, "end")
            if 0 <= self.cur < len(self.items):
                for nm in self._parts_of(self.items[self.cur]):
                    self.lst_parts.insert("end", nm)
        except Exception:
            pass

    def _copy_parts(self, files):
        """拷进 店/models，文件名带唯一前缀，避免两件商品同名零件互相覆盖"""
        os.makedirs(be.MODELS, exist_ok=True)
        sid = "p" + time.strftime("%m%d%H%M%S")
        out = []
        for k, f in enumerate(files):
            nm = "%s_%d_%s" % (sid, k, os.path.basename(f))
            dst = os.path.join(be.MODELS, nm)
            if os.path.normcase(f) != os.path.normcase(dst):
                shutil.copy2(f, dst)
            out.append(nm)
        return out

    def _set_parts(self, it, lst):
        if lst:
            it["parts"] = lst
        else:
            it.pop("parts", None)
            it.pop("asm", None)
        if len(lst) >= 2:
            it["asm"] = True
            if not it.get("path"):
                it["path"] = be.DEV_SHOP + lst[0]
        be.write_catalog(self.items)
        self.reload()
        self._refresh_parts()
        self.st_tip.configure(text="这件的零件：%d 个%s" % (
            len(lst), "（头显里能拼了）" if len(lst) >= 2 else "（至少 2 个才能拼）"))

    def add_parts(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        fs = filedialog.askopenfilenames(
            title="选零件（可多选：头 / 身 / 胳膊 / 腿…）", parent=self.root,
            filetypes=[("3D 零件", "*.glb *.gltf *.obj *.fbx *.vrm"), ("所有文件", "*.*")])
        if not fs:
            return
        it = self.items[self.cur]
        lst = self._parts_of(it)
        try:
            lst += [x for x in self._copy_parts(fs) if x not in lst]
        except Exception as e:
            messagebox.showerror("乐铺PC", "零件拷不进 店/models：%s" % e)
            return
        log("  ◧ 「%s」加零件 %d 个" % (it.get("title"), len(fs)))
        self._set_parts(it, lst)

    def del_parts_sel(self):
        if not (0 <= self.cur < len(self.items)):
            return
        it = self.items[self.cur]
        lst = self._parts_of(it)
        sel = set(self.lst_parts.curselection())
        if not sel:
            messagebox.showinfo("乐铺PC", "先在零件列表里点一个（按住 Ctrl 可以多选）")
            return
        self._set_parts(it, [x for j, x in enumerate(lst) if j not in sel])

    def clear_parts(self):
        if not (0 <= self.cur < len(self.items)):
            return
        it = self.items[self.cur]
        if not self._parts_of(it):
            messagebox.showinfo("乐铺PC", "这件还没有零件")
            return
        if not messagebox.askyesno("乐铺PC", "把「%s」的零件清空？清空后就是普通商品（模型文件不删）" % it.get("title", "")):
            return
        self._set_parts(it, [])

    # ── 文字生成语音：选引擎（系统语音 / 我的 GPT-SoVITS / 外部程序）──
    def tts_settings(self):
        cfg = be.tts_cfg()
        win = tk.Toplevel(self.root)
        win.title("文字生成语音 · 选一个 TTS")
        win.configure(bg=BG)
        _sw, _sh = win.winfo_screenwidth(), win.winfo_screenheight()
        _w, _h = 640, min(600, _sh - 90)
        win.geometry("%dx%d+%d+%d" % (_w, _h, max(0, (_sw - _w) // 2), max(20, (_sh - _h) // 2 - 20)))
        try:
            apply_icon(win)
        except Exception:
            pass
        ttk.Label(win, text="文字生成语音用哪个 TTS", style="Title.TLabel").pack(anchor="w", padx=18, pady=(14, 4))
        ttk.Label(win, text="选好后，商品上的「♪ 合成」和头显里的「文字合成语音」都用它。",
                  style="Sub.TLabel").pack(anchor="w", padx=18)

        v_engine = tk.StringVar(value=cfg.get("engine") or "sapi")
        v_api = tk.StringVar(value=cfg.get("api") or be.TTS_DEFAULTS["api"])
        ref0 = (cfg.get("ref") or "").strip()
        if not ref0:
            for c in (r"D:\soft\AI_soft\文竹\brain\voice\文竹-参考.wav",
                      r"D:\soft\AI_soft\文竹\brain\voice\文竹-真人参考.wav"):
                if os.path.isfile(c):
                    ref0 = c
                    break
        v_ref = tk.StringVar(value=ref0)
        v_prompt = tk.StringVar(value=cfg.get("prompt") or "")
        dir0 = (cfg.get("sovits_dir") or "").strip()
        if not dir0:
            for c in (r"D:\soft\AI_soft\t2vo_v2vo\t2vo\GPT-SoVITS-v2pro-20250604-nvidia50",
                      r"D:\soft\AI_soft\t2vo_v2vo\t2vo\GPT-SoVITS-v3lora-20250228-nvidia50"):
                if os.path.isdir(c):
                    dir0 = c
                    break
        v_dir = tk.StringVar(value=dir0)
        v_exe = tk.StringVar(value=cfg.get("exe") or "")
        v_args = tk.StringVar(value=cfg.get("args") or "{text} {out}")
        st = tk.StringVar(value="")

        # 先把底部按钮条和状态行按到窗口下沿，屏幕矮也不会被挤出屏幕外
        b = ttk.Frame(win)
        b.pack(side="bottom", fill="x", padx=18, pady=(6, 10))
        tk.Label(win, textvariable=st, bg=BG, fg=SUB, wraplength=600, justify="left", anchor="w").pack(
            side="bottom", fill="x", padx=18, pady=(0, 2))

        f0 = ttk.Frame(win)
        f0.pack(fill="x", padx=18, pady=(10, 6))
        for val, txt in (("sapi", "Windows 自带语音（最省事，机器人腔）"),
                         ("sovits", "GPT-SoVITS 本机接口（用我自己的音色）"),
                         ("cmd", "外部 TTS 程序（填程序和参数）")):
            ttk.Radiobutton(f0, text=txt, value=val, variable=v_engine,
                            command=lambda: ui()).pack(anchor="w")

        mid = ttk.Frame(win)
        mid.pack(fill="both", expand=True)
        box_sov = ttk.Frame(mid)
        box_cmd = ttk.Frame(mid)

        def prow(parent, label, var, btn=None, cmd=None):
            f = ttk.Frame(parent)
            f.pack(fill="x", padx=18, pady=3)
            ttk.Label(f, text=label, style="Sub.TLabel", width=10).pack(side="left")
            ttk.Entry(f, textvariable=var).pack(side="left", fill="x", expand=True)
            if btn:
                ttk.Button(f, text=btn, command=cmd).pack(side="left", padx=(6, 0))

        def pick_ref():
            f = filedialog.askopenfilename(title="选参考音频（3~10 秒的 wav，越像越好）", parent=win,
                                           filetypes=[("音频", "*.wav *.mp3 *.flac"), ("所有文件", "*.*")])
            if f:
                v_ref.set(f)

        def pick_dir():
            d = filedialog.askdirectory(title="选 GPT-SoVITS 安装目录（有 api_v2.py 的那一层）", parent=win)
            if d:
                v_dir.set(d)

        def pick_exe():
            f = filedialog.askopenfilename(title="选外部 TTS 程序", parent=win,
                                           filetypes=[("程序", "*.exe *.bat *.cmd *.py"), ("所有文件", "*.*")])
            if f:
                v_exe.set(f)

        def start_sov():
            d = v_dir.get().strip()
            py = os.path.join(d, "runtime", "python.exe")
            api = os.path.join(d, "api_v2.py")
            if not (os.path.isfile(py) and os.path.isfile(api)):
                messagebox.showinfo("乐铺PC", "这个目录里没有 runtime\\python.exe 和 api_v2.py，先选对安装目录", parent=win)
                return
            host, port = "127.0.0.1", "9880"
            try:
                u = v_api.get().strip().rstrip("/")
                u = u.split("://", 1)[-1]
                if ":" in u:
                    host, port = u.split(":", 1)
                else:
                    host = u
            except Exception:
                pass
            try:
                flags = 0x08000000  # CREATE_NO_WINDOW，不弹黑框
                subprocess.Popen([py, "-s", api, "-a", host, "-p", str(port)],
                                 cwd=d, creationflags=flags)
                st.set("已启动 GPT-SoVITS（%s:%s），等 20~40 秒再点「试一句」" % (host, port))
            except Exception as e:
                messagebox.showerror("乐铺PC", "启动失败：%s" % e, parent=win)

        prow(box_sov, "接口地址", v_api)
        prow(box_sov, "参考音频", v_ref, "选择", pick_ref)
        prow(box_sov, "参考文本", v_prompt)
        prow(box_sov, "安装目录", v_dir, "选择", pick_dir)
        fsov = ttk.Frame(box_sov)
        fsov.pack(fill="x", padx=18, pady=(4, 0))
        ttk.Button(fsov, text="启动 GPT-SoVITS 服务", command=start_sov).pack(side="left")
        ttk.Label(box_sov, text="参考音频里说的那句话可留空；声音像不像主要看这段 wav（3~10 秒、安静、正常语气）。",
                  style="Sub.TLabel", wraplength=580, justify="left").pack(anchor="w", padx=18, pady=(6, 0))

        prow(box_cmd, "程序", v_exe, "选择", pick_exe)
        prow(box_cmd, "参数模板", v_args)
        ttk.Label(box_cmd, text="{text} 换成要念的文字，{out} 换成输出的 wav 路径；程序跑完把 wav 写到 {out} 就行。",
                  style="Sub.TLabel", wraplength=580, justify="left").pack(anchor="w", padx=18, pady=(4, 0))

        def ui():
            box_sov.pack_forget()
            box_cmd.pack_forget()
            e = v_engine.get()
            if e == "sovits":
                box_sov.pack(fill="x")
            elif e == "cmd":
                box_cmd.pack(fill="x")

        def save_cfg():
            be.save_tts_cfg({
                "engine": v_engine.get(), "api": v_api.get().strip(), "ref": v_ref.get().strip(),
                "prompt": v_prompt.get().strip(), "sovits_dir": v_dir.get().strip(),
                "exe": v_exe.get().strip(), "args": v_args.get().strip() or "{text} {out}", "lang": "zh",
            })
            st.set("已保存：以后「文字合成语音」用「%s」" % be.ENGINE_NAMES.get(be.tts_engine(), be.tts_engine()))
            self.st_tip.configure(text="文字生成语音引擎：" + be.ENGINE_NAMES.get(be.tts_engine(), ""))

        def try_one():
            save_cfg()
            st.set("合成中，等几秒…")
            win.update_idletasks()

            def work():
                name = be.make_tts_wav("欢迎光临我的小店，随便看看。")
                if name:
                    p = os.path.join(be.MODELS, name)
                    st.set("♪ 合成好了：%s（马上放一遍）" % name)
                    try:
                        os.startfile(p)
                    except Exception:
                        pass
                else:
                    st.set("没合成出来：检查引擎设置 / GPT-SoVITS 服务开没开 / 外部程序路径")

            threading.Thread(target=work, daemon=True).start()

        ttk.Button(b, text="保存设置", style="Accent.TButton", command=save_cfg).pack(side="left")
        ttk.Button(b, text="试一句", command=try_one).pack(side="left", padx=8)
        ttk.Button(b, text="关闭", command=win.destroy).pack(side="left")
        ui()

    # ── 歌词 ─────────────────────────────────────────
    def lyric_stage(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("看歌词效果", "先在左边选一件商品")
            return
        it = self.items[self.cur]
        if not (it.get("media") or it.get("audio")):
            messagebox.showinfo("看歌词效果", "这件还没有正片音频：在后台网页里给它选一个 mp3")
            return
        webbrowser.open("http://127.0.0.1:%d/stage?i=%d" % (be.HTTP_PORT, self.cur))

    def _bottom(self):
        # 先按到窗口下沿，再让中间的商品区去吃剩下的空间，否则按钮条会被挤没
        bar = ttk.Frame(self.root)
        bar.pack(side="bottom", fill="x", padx=16, pady=(4, 10))
        info = ttk.Frame(self.root)
        info.pack(side="bottom", fill="x", padx=16, pady=(2, 0))
        ttk.Separator(self.root, orient="horizontal", style="Sep.TSeparator").pack(
            side="bottom", fill="x", padx=16, pady=(8, 0))
        self.st_net = ttk.Label(info, text="公网：申请中…", style="Sub.TLabel")
        self.st_net.pack(side="left")

        self.st_tip = ttk.Label(bar, text="", style="Sub.TLabel")
        self.st_tip.pack(side="left")
        ttk.Button(bar, text="＋ 上架新商品", style="Accent.TButton",
                   command=lambda: self.open_add()).pack(side="right", padx=(8, 0))
        ttk.Button(bar, text="后台网页", command=lambda: webbrowser.open(
            "http://127.0.0.1:%d/admin" % be.HTTP_PORT)).pack(side="right", padx=8)
        ttk.Button(bar, text="🎙 语音引擎", command=self.tts_settings).pack(side="right", padx=(0, 8))
        ttk.Button(bar, text="🏪 店铺档案", command=self.shop_manage).pack(side="right", padx=(0, 8))

    # ── 全店首页地址（闲鱼首页 / B站首页）─────────────────
    def shoplink_settings(self):
        cfg = be.shop_links()
        win = tk.Toplevel(self.root)
        win.title("店铺首页地址 · 全店共用")
        win.configure(bg=BG)
        _sw, _sh = win.winfo_screenwidth(), win.winfo_screenheight()
        _w, _h = 660, min(262, _sh - 90)
        win.geometry("%dx%d+%d+%d" % (_w, _h, max(0, (_sw - _w) // 2), max(20, (_sh - _h) // 2 - 30)))
        try:
            apply_icon(win)
        except Exception:
            pass

        ttk.Label(win, text="店铺首页地址（所有商品共用一份）", style="Title.TLabel").pack(
            anchor="w", padx=18, pady=(14, 2))
        ttk.Label(win, text="商品自己那条链接填了就用商品自己的；没填就落到这里的首页地址。",
                  style="Sub.TLabel").pack(anchor="w", padx=18)

        v_xy = tk.StringVar(value=cfg.get("xianyu") or "")
        v_bl = tk.StringVar(value=cfg.get("bili") or "")
        v_wx = tk.StringVar(value=cfg.get("wechat") or "")

        def prow(label, var, ph):
            f = ttk.Frame(win)
            f.pack(fill="x", padx=18, pady=5)
            ttk.Label(f, text=label, style="Sub.TLabel", width=12).pack(side="left")
            ttk.Entry(f, textvariable=var).pack(side="left", fill="x", expand=True)
            return f

        prow("闲鱼首页", v_xy, "https://www.goofish.com/personal?userId=...")
        prow("B站首页", v_bl, "https://space.bilibili.com/...")
        prow("微信/其他", v_wx, "可留空")

        st = tk.StringVar(value="")
        b = ttk.Frame(win)
        b.pack(side="bottom", fill="x", padx=18, pady=(6, 10))
        tk.Label(win, textvariable=st, bg=BG, fg=SUB, wraplength=620, justify="left", anchor="w").pack(
            side="bottom", fill="x", padx=18, pady=(0, 2))

        def save():
            cur = be.current_shop() or {}
            be.save_shop({"id": cur.get("id"), "name": cur.get("name") or be.shop_name(),
                          "xianyu": v_xy.get().strip(), "bili": v_bl.get().strip(),
                          "wechat": v_wx.get().strip()})
            st.set("已保存：当前店铺的首页地址")
            self.st_tip.configure(text="店铺首页地址已保存")

        ttk.Button(b, text="保存", style="Accent.TButton", command=save).pack(side="left")
        ttk.Button(b, text="关闭", command=win.destroy).pack(side="left", padx=8)

    # ── 数据 ─────────────────────────────────────────
    def reload(self):
        self.items = be.read_catalog()
        self.tree.delete(*self.tree.get_children())
        self.thumbs = getattr(self, "thumbs", {})
        for i, it in enumerate(self.items):
            model = os.path.basename(it.get("path", ""))
            self.tree.insert("", "end", iid=str(i), text="", image=self._thumb_for(model), values=(
                i + 1, it.get("title", ""), it.get("price", ""),
                (_mark_links(it)),
                os.path.basename(it.get("path", ""))
                + (" ♪" if it.get("audio") else "")
                + (" ✦" if it.get("motion") else "")
                + (" ◧%d" % len(self._parts_of(it)) if len(self._parts_of(it)) >= 2 else "")
                + (" 🖼" if it.get("path", "").lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")) else ""),
            ))
        self.st_count.configure(text="共 %d 件" % len(self.items))
        if 0 <= self.cur < len(self.items):
            self.tree.selection_set(str(self.cur))

    def on_select(self, _e=None):
        sel = self.tree.selection()
        if not sel:
            return
        self._fill_guard = True
        try:
            self.cur = int(sel[0])
            it = self.items[self.cur]
            for var, key in ((self.v_title, "title"), (self.v_price, "price"),
                             (self.v_link, "link"), (self.v_linkb, "linkB"), (self.v_desc, "desc"),
                             (self.v_audio, "audio")):
                var.set(str(it.get(key, "") or ""))
            self._refresh_shop_box(it)
            for var, key in ((self.v_px, "posX"), (self.v_py, "posY"), (self.v_pz, "posZ"),
                             (self.v_sk, "scaleK"), (self.v_ry, "rotY")):
                v = it.get(key)
                var.set("" if v is None else str(v))
            self.v_spin.set(bool(it.get("spin", False)))
        finally:
            self._fill_guard = False
        self.cb_motion.configure(values=self._motion_values())
        label = it.get("motionLabel") or self._NO_MOTION
        self.v_motion.set(label if label in self.cb_motion["values"] else self._NO_MOTION)
        ph = self._load_thumb(os.path.basename(it.get("path", "")), (112, 122))
        if ph:
            self.lbl_pv.configure(image=ph, text="")
        else:
            self.lbl_pv.configure(image="", text="还没有预览图\n点「🎬 出预览图」（5~10 秒）")
        self._refresh_parts()

    # ── 店铺档案（我的店 / 朋友的店 …）───────────────────
    def _shop_map(self):
        """{显示名: id}，重名的后面带序号区分"""
        m, seen = {}, {}
        for s in be.shops_list():
            n = (s.get("name") or "未命名店铺").strip()
            seen[n] = seen.get(n, 0) + 1
            key = n if seen[n] == 1 else "%s (%d)" % (n, seen[n])
            m[key] = s.get("id") or ""
        return m

    def _refresh_shop_box(self, it=None):
        m = self._shop_map()
        self._shop_ids = m
        self.cb_shop.configure(values=list(m.keys()))
        cur = be.current_shop() or {}
        sid = (it or {}).get("shop") or ""
        name = ""
        for k, v in m.items():
            if sid and v == sid:
                name = k
                break
        if not name:
            for k, v in m.items():
                if v == cur.get("id"):
                    name = k
                    break
        self.v_shop.set(name or (list(m.keys())[0] if m else ""))

    def shop_manage(self):
        win = tk.Toplevel(self.root)
        win.title("店铺档案 · 我的店 / 朋友的店")
        win.configure(bg=BG)
        _sw, _sh = win.winfo_screenwidth(), win.winfo_screenheight()
        _w, _h = 760, min(460, _sh - 90)
        win.geometry("%dx%d+%d+%d" % (_w, _h, max(0, (_sw - _w) // 2), max(20, (_sh - _h) // 2 - 30)))
        try:
            apply_icon(win)
        except Exception:
            pass

        ttk.Label(win, text="店铺档案（一套 = 店名 + 闲鱼首页 + B站首页）", style="Title.TLabel").pack(
            anchor="w", padx=16, pady=(12, 2))
        ttk.Label(win, text="上商品时选「这件挂在」哪套档案，首页地址就自动跟着走，不用每件重填。",
                  style="Sub.TLabel").pack(anchor="w", padx=16)

        body = ttk.Frame(win)
        body.pack(fill="both", expand=True, padx=16, pady=(8, 0))
        left = ttk.Frame(body)
        left.pack(side="left", fill="y")
        self.lst_shop = tk.Listbox(left, width=26, height=14, bg="#0b111a", fg=FG, bd=0,
                                   highlightthickness=1, highlightbackground="#22314a",
                                   selectmode="browse")
        self.lst_shop.pack(fill="y", expand=True)
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))

        v_name = tk.StringVar()
        v_xy = tk.StringVar()
        v_bl = tk.StringVar()
        v_wx = tk.StringVar()

        def prow(label, var):
            f = ttk.Frame(right)
            f.pack(fill="x", pady=4)
            ttk.Label(f, text=label, style="Sub.TLabel", width=10).pack(side="left")
            e = ttk.Entry(f, textvariable=var)
            e.pack(side="left", fill="x", expand=True)
            return e

        ent_name = prow("店名", v_name)
        prow("闲鱼首页", v_xy)
        prow("B站首页", v_bl)
        prow("微信/其他", v_wx)

        # 店铺图标：头显里「找店」列表显示这张，代替闲鱼头像
        icon_cur = {"name": ""}
        irow = ttk.Frame(right)
        irow.pack(fill="x", pady=(8, 2))
        ttk.Label(irow, text="店铺图标", style="Sub.TLabel", width=10).pack(side="left")
        pv = tk.Label(irow, bg="#0b111a", fg=SUB, text="（还没传）", width=10, height=3,
                      bd=0, highlightthickness=1, highlightbackground="#22314a")
        pv.pack(side="left", padx=(0, 8))

        def show_icon(name):
            icon_cur["name"] = name or ""
            try:
                if not name:
                    pv.configure(image="", text="（还没传）", width=10, height=3)
                    pv.image = None
                    return
                fp = os.path.join(be.ICONS, name)
                im = Image.open(fp).convert("RGB")
                im.thumbnail((64, 64), Image.LANCZOS)
                ph = ImageTk.PhotoImage(im)
                pv.configure(image=ph, text="", width=64, height=64)
                pv.image = ph
            except Exception:
                pv.configure(image="", text="图读不出来", width=10, height=3)

        def pick_icon():
            p = filedialog.askopenfilename(title="选一张店铺图标（正方形最好）",
                                           filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.gif")])
            if not p:
                return
            try:
                os.makedirs(be.ICONS, exist_ok=True)
                nm = "shopicon_%s_%s" % (time.strftime("%m%d%H%M%S"), os.path.basename(p))
                shutil.copy2(p, os.path.join(be.ICONS, nm))
                show_icon(nm)
                st.set("图标已选好，点「保存这套」就记到这家店上")
            except Exception as e:
                st.set("图标没存进去：%s" % e)

        ttk.Button(irow, text="🖼 选图上传", command=pick_icon).pack(side="left")
        ttk.Label(irow, text="（头显找店时显示）", style="Sub.TLabel").pack(side="left", padx=(8, 0))

        st = tk.StringVar(value="")
        bar = ttk.Frame(win)
        bar.pack(side="bottom", fill="x", padx=16, pady=(6, 10))
        tk.Label(win, textvariable=st, bg=BG, fg=SUB, wraplength=700, justify="left", anchor="w").pack(
            side="bottom", fill="x", padx=16, pady=(0, 2))

        def fill_list(keep_id=""):
            shops = be.shops_list()
            curid = (be.current_shop() or {}).get("id")
            self.lst_shop.delete(0, "end")
            self._shop_row_ids = []
            for s in shops:
                mark = " ★当前" if s.get("id") == curid else ""
                self.lst_shop.insert("end", (s.get("name") or "未命名") + mark)
                self._shop_row_ids.append(s.get("id"))
            if keep_id and keep_id in self._shop_row_ids:
                self.lst_shop.selection_set(self._shop_row_ids.index(keep_id))

        def load_sel(_e=None):
            sel = self.lst_shop.curselection()
            if not sel:
                return
            flag["new"] = False
            sid = self._shop_row_ids[sel[0]]
            for s in be.shops_list():
                if s.get("id") == sid:
                    v_name.set(s.get("name") or "")
                    v_xy.set(s.get("xianyu") or "")
                    v_bl.set(s.get("bili") or "")
                    v_wx.set(s.get("wechat") or "")
                    show_icon(s.get("icon") or "")
                    break

        def sel_id():
            sel = self.lst_shop.curselection()
            return self._shop_row_ids[sel[0]] if sel else ""

        flag = {"new": False}

        def do_new():
            flag["new"] = True
            self.lst_shop.selection_clear(0, "end")
            v_name.set("")
            v_xy.set("")
            v_bl.set("")
            v_wx.set("")
            show_icon("")
            st.set("填好店名和两个首页地址，点「保存这套」就是新增一套")
            try:
                ent_name.focus_set()
            except Exception:
                pass

        def do_save():
            rec = be.save_shop({"id": "" if flag["new"] else sel_id(),
                                "name": v_name.get().strip(), "xianyu": v_xy.get().strip(),
                                "bili": v_bl.get().strip(), "wechat": v_wx.get().strip(),
                                "icon": icon_cur["name"]})
            flag["new"] = False
            fill_list(rec.get("id"))
            self._refresh_shop_box(self.items[self.cur] if 0 <= self.cur < len(self.items) else None)
            st.set("已保存「%s」" % (rec.get("name") or ""))

        def do_current():
            sid = sel_id()
            if sid and be.set_shop_current(sid):
                self.name_var.set(be.shop_name())
                fill_list(sid)
                self._refresh_shop_box(self.items[self.cur] if 0 <= self.cur < len(self.items) else None)
                st.set("当前店已切到「%s」：新上商品默认挂这家" % be.shop_name())

        def do_del():
            sid = sel_id()
            if not sid:
                return
            if not messagebox.askokcancel("删店铺档案", "删掉这套档案？（挂着它的商品会回落到当前店）", parent=win):
                return
            ok = be.del_shop(sid)
            fill_list()
            self._refresh_shop_box(self.items[self.cur] if 0 <= self.cur < len(self.items) else None)
            st.set("已删掉这套" if ok else "至少留一套，删不了")

        self.lst_shop.bind("<<ListboxSelect>>", load_sel)
        ttk.Button(bar, text="＋ 新建一套", command=do_new).pack(side="left")
        ttk.Button(bar, text="保存这套", style="Accent.TButton", command=do_save).pack(side="left", padx=6)
        ttk.Button(bar, text="设为当前店", command=do_current).pack(side="left")
        ttk.Button(bar, text="删除这套", command=do_del).pack(side="left", padx=6)
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="left")

        fill_list((be.current_shop() or {}).get("id"))
        if self._shop_row_ids:
            self.lst_shop.selection_set(0)
            load_sel()

    @staticmethod
    def _num(s):
        s = (s or "").strip()
        if not s:
            return None
        try:
            return float(s)
        except Exception:
            return None

    # ── 缩略图 ───────────────────────────────────────
    def _wheel(self, e):
        try:
            self.r_canvas.yview_scroll(int(-e.delta / 120), "units")
        except Exception:
            pass

    def _placeholder(self):
        if getattr(self, "_ph", None) is None:
            from PIL import Image, ImageDraw
            im = Image.new("RGB", (48, 48), (18, 26, 38))
            d = ImageDraw.Draw(im)
            d.rectangle([1, 1, 46, 46], outline=(52, 68, 92))
            d.text((16, 18), "3D", fill=(110, 130, 155))
            self._ph = ImageTk.PhotoImage(im)
        return self._ph

    def _load_thumb(self, model_name, size=(48, 48)):
        p = thumb_path(model_name)
        if not os.path.isfile(p):
            return None
        try:
            from PIL import Image
            im = Image.open(p).convert("RGB")
            im.thumbnail(size, Image.LANCZOS)
            bg = Image.new("RGB", size, (11, 17, 26))
            bg.paste(im, ((size[0] - im.size[0]) // 2, (size[1] - im.size[1]) // 2))
            key = "%s@%dx%d" % (os.path.basename(p), size[0], size[1])
            ph = ImageTk.PhotoImage(bg)
            self.thumbs[key] = ph
            return ph
        except Exception:
            return None

    def _thumb_for(self, model_name):
        ph = self._load_thumb(model_name, (48, 48))
        return ph or self._placeholder()

    # ── 预览图 ───────────────────────────────────────
    def gen_thumb(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        it = self.items[self.cur]
        name = os.path.basename(it.get("path") or "")
        src = os.path.basename(it.get("src") or name)
        if not os.path.isfile(os.path.join(be.MODELS, src)):
            src = name
        if not src.lower().endswith(MODEL_EXT):
            messagebox.showinfo("乐铺PC", "只有 3D 模型（vrm / glb / obj…）能出预览图")
            return
        self.st_tip.configure(text="正在出预览图（Blender 渲，5~10 秒）……")

        def work():
            p = make_thumb(src, force=True)
            self.root.after(0, lambda: self._thumb_done(p))

        threading.Thread(target=work, daemon=True).start()

    def _thumb_done(self, p):
        self.reload()
        self.on_select()
        self.st_tip.configure(text="预览图已更新" if p else "预览图没出来（看 店\\乐铺PC.log）")

    def auto_thumbs(self):
        """第一次打开时把还没有预览图的模型补一遍，后台慢慢渲，不挡界面"""
        def work():
            for it in list(self.items):
                name = os.path.basename(it.get("src") or it.get("path") or "")
                if not name.lower().endswith(MODEL_EXT):
                    continue
                if os.path.isfile(thumb_path(name)):
                    continue
                if make_thumb(name):
                    self.root.after(0, self.reload)

        threading.Thread(target=work, daemon=True).start()

    # ── 动作 ─────────────────────────────────────────
    def _motion_values(self):
        self.motions = be.list_motions()
        return [self._NO_MOTION] + [m["label"] for m in self.motions]

    def _motion_id(self, label):
        if not label or label == self._NO_MOTION:
            return ""
        for m in self.motions:
            if m["label"] == label:
                return m["id"]
        return ""

    def apply_motion_cur(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        it = self.items[self.cur]
        label = self.v_motion.get()
        mid = self._motion_id(label)
        src = os.path.basename(it.get("src") or os.path.basename(it.get("path") or ""))
        if not mid:                                   # 取消动作 → 回原模型
            it.pop("motion", None)
            it.pop("motionLabel", None)
            it["path"] = be.DEV_SHOP + src
            it["src"] = src
            be.write_catalog(self.items)
            self.reload()
            self.on_select()
            self.st_tip.configure(text="已取消动作，回到原模型 %s" % src)
            return
        self.st_tip.configure(text="正在套动作，等几秒……")
        try:
            self.root.update()
        except Exception:
            pass
        baked, err = be.bake_motion(os.path.join(be.MODELS, src), mid)
        if not baked:
            messagebox.showerror("乐铺PC", err or "套动作失败")
            self.st_tip.configure(text="套动作失败：%s" % err)
            return
        it["src"] = src
        it["path"] = be.DEV_SHOP + baked
        it["motion"] = mid
        it["motionLabel"] = label
        be.write_catalog(self.items)
        log("  ✦ 「%s」套上动作 %s → %s" % (it.get("title"), label, baked))
        self.reload()
        self.st_tip.configure(text="动作已套上：%s（%s）" % (label, baked))

    def upload_motion(self):
        f = filedialog.askopenfilename(
            title="选自己的动作文件（VMD，或程序编舞的骨架 JSON）", parent=self.root,
            filetypes=[("动作", "*.vmd *.json"), ("所有文件", "*.*")])
        if not f:
            return
        try:
            os.makedirs(be.DANCE_DIR, exist_ok=True)
            dst = os.path.join(be.DANCE_DIR, os.path.basename(f))
            if os.path.normcase(f) != os.path.normcase(dst):
                shutil.copy2(f, dst)
        except Exception as e:
            messagebox.showerror("乐铺PC", "动作文件放不进去：%s" % e)
            return
        self.cb_motion.configure(values=self._motion_values())
        self.st_tip.configure(text="动作已进动作库：%s（下拉里选到它，再点「套用动作」）" % os.path.basename(f))

    def _apply_fields(self, it):
        it["title"] = self.v_title.get().strip() or it.get("title", "未命名")
        it["price"] = self.v_price.get().strip()
        it["link"] = self.v_link.get().strip()
        it["linkB"] = self.v_linkb.get().strip()
        sid = (getattr(self, "_shop_ids", {}) or {}).get(self.v_shop.get(), "")
        if sid:
            it["shop"] = sid
        else:
            it.pop("shop", None)
        it["desc"] = self.v_desc.get().strip()
        it["audio"] = self.v_audio.get().strip()
        # 每件商品各自记：进店默认要不要自转（头显里还能手动停/再开）
        it["spin"] = bool(self.v_spin.get())
        for key, var in (("posX", self.v_px), ("posY", self.v_py), ("posZ", self.v_pz),
                         ("scaleK", self.v_sk), ("rotY", self.v_ry)):
            v = self._num(var.get())
            if v is None:
                it.pop(key, None)
            else:
                it[key] = v

    def flip_180(self):
        if not (0 <= self.cur < len(self.items)):
            return
        v = self._num(self.v_ry.get()) or 0.0
        self.v_ry.set(str(int(round((v + 180) % 360))))
        self.st_saved.configure(text="已掉头 180°（会自动保存）")

    def reset_ry(self):
        if not (0 <= self.cur < len(self.items)):
            return
        self.v_ry.set("0")
        self.st_saved.configure(text="朝向已复位 0°（会自动保存）")

    # ── 自动保存（改完约 1 秒就落盘，不用手点）──────────
    def _mark_dirty(self, *_):
        if getattr(self, "_fill_guard", False):
            return
        try:
            if self._autosave_job:
                self.root.after_cancel(self._autosave_job)
        except Exception:
            pass
        try:
            self._autosave_job = self.root.after(900, self._autosave)
        except Exception:
            self._autosave_job = None

    def _autosave(self):
        self._autosave_job = None
        if not (0 <= self.cur < len(self.items)):
            return
        it = self.items[self.cur]
        self._apply_fields(it)
        be.write_catalog(self.items)
        try:
            import time as _t
            self.st_saved.configure(text="已自动保存 %s" % _t.strftime("%H:%M:%S"))
        except Exception:
            pass

    def save_item(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        if self._autosave_job:
            try:
                self.root.after_cancel(self._autosave_job)
            except Exception:
                pass
            self._autosave_job = None
        it = self.items[self.cur]
        self._apply_fields(it)
        be.write_catalog(self.items)
        log("  ✎ 保存商品「%s」" % it["title"])
        self.reload()
        self.st_tip.configure(text="已保存：%s（下次打开还是这样）" % it["title"])
        try:
            self.st_saved.configure(text="已保存 ✓")
        except Exception:
            pass

    def tts_cur(self):
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        it = self.items[self.cur]
        text = (it.get("desc") or it.get("title") or "").strip()
        if not text:
            messagebox.showinfo("乐铺PC", "先写这件的商品介绍或商品名，用它来合成语音")
            return
        name = be.make_tts_wav(text)
        if name:
            self.v_audio.set(name)
            if 0 <= self.cur < len(self.items):
                self.items[self.cur]["audio"] = name
            self.st_saved.configure(text="已自动保存 ♪ %s" % name)
        else:
            messagebox.showinfo("乐铺PC", "合成失败：电脑需要 Windows 自带语音")

    def pick_audio(self):
        """给这件商品配一段音频：语音介绍 / 背景音乐都行，选完拷进店目录并自动记下"""
        if not (0 <= self.cur < len(self.items)):
            messagebox.showinfo("乐铺PC", "先在左边选一件商品")
            return
        p = filedialog.askopenfilename(
            title="选这段商品配音频（语音介绍 / 背景音乐 / 环境音）",
            filetypes=[("音频", "*.wav *.mp3 *.ogg *.m4a *.flac *.aac *.opus"),
                       ("所有文件", "*.*")])
        if not p:
            return
        ext = os.path.splitext(p)[1].lower() or ".mp3"
        name = "aud_%s%s" % (os.urandom(4).hex(), ext)
        try:
            os.makedirs(be.MODELS, exist_ok=True)
            shutil.copyfile(p, os.path.join(be.MODELS, name))
        except Exception as e:
            messagebox.showinfo("乐铺PC", "拷进店目录失败：%s" % e)
            return
        self.v_audio.set(name)
        if 0 <= self.cur < len(self.items):
            self.items[self.cur]["audio"] = name
        be.write_catalog(self.items)
        try:
            self.st_saved.configure(text="已自动保存 音频=%s" % name)
        except Exception:
            pass
        log("  ♪ 商品配上音频 %s（%.1fMB）" % (name, os.path.getsize(os.path.join(be.MODELS, name)) / 1048576.0))

    def play_cur(self):
        a = self.v_audio.get().strip()
        if not a:
            messagebox.showinfo("乐铺PC", "这件还没有语音：填文件名/网址，或点「♪ 合成语音」")
            return
        if a.lower().startswith("http"):
            webbrowser.open(a)
            return
        p = a if os.path.isfile(a) else os.path.join(be.MODELS, os.path.basename(a))
        if os.path.isfile(p):
            os.startfile(p)
        else:
            messagebox.showinfo("乐铺PC", "找不到语音文件：%s" % p)

    def del_item(self):
        if not (0 <= self.cur < len(self.items)):
            return
        it = self.items[self.cur]
        if not messagebox.askyesno("乐铺PC", "删掉「%s」？模型文件留在 models 里不删。" % it.get("title", "")):
            return
        self.items.pop(self.cur)
        be.write_catalog(self.items)
        self.cur = -1
        self.reload()
        self.st_tip.configure(text="已删除")

    def save_name(self):
        n = self.name_var.get().strip() or "乐铺XR"
        with open(be.NAME_FILE, "w", encoding="utf-8") as f:
            f.write(n)
        cur = be.current_shop()
        be.save_shop({"id": cur.get("id"), "name": n, "xianyu": cur.get("xianyu"),
                      "bili": cur.get("bili"), "wechat": cur.get("wechat")})
        log("  ✎ 店名改成「%s」" % n)
        self.st_tip.configure(text="店名已保存：%s" % n)

    # ── 上架弹窗 ───────────────────────────────────────
    def open_add(self):
        win = tk.Toplevel(self.root)
        win.title("上架新商品")
        win.configure(bg=BG)
        win.geometry("500x660")
        try:
            apply_icon(win)
        except Exception:
            pass
        ttk.Label(win, text="上架新商品", style="Title.TLabel").pack(anchor="w", padx=18, pady=(16, 8))

        v_t, v_p, v_l, v_d, v_f, v_a = (tk.StringVar() for _ in range(6))

        def row(label, var):
            f = ttk.Frame(win)
            f.pack(fill="x", padx=18, pady=4)
            ttk.Label(f, text=label, style="Sub.TLabel", width=8).pack(side="left")
            ttk.Entry(f, textvariable=var, width=24).pack(side="left", fill="x", expand=True)

        row("商品名", v_t)
        row("价格", v_p)
        row("闲鱼链接", v_l)
        row("介绍", v_d)

        fa = ttk.Frame(win)
        fa.pack(fill="x", padx=18, pady=4)
        ttk.Label(fa, text="语音", style="Sub.TLabel", width=8).pack(side="left")
        ttk.Entry(fa, textvariable=v_a, width=20).pack(side="left", fill="x", expand=True)

        def pick_audio():
            f = filedialog.askopenfilename(
                title="选一个语音文件", parent=win,
                filetypes=[("语音", "*.mp3 *.wav *.m4a *.aac *.ogg"), ("所有文件", "*.*")])
            if f:
                v_a.set(f)

        def tts_add():
            text = v_d.get().strip() or v_t.get().strip()
            if not text:
                messagebox.showinfo("乐铺PC", "先写介绍或商品名，用它合成语音", parent=win)
                return
            name = be.make_tts_wav(text)
            if name:
                v_a.set(name)
            else:
                messagebox.showinfo("乐铺PC", "合成失败：电脑需要 Windows 自带语音", parent=win)

        ttk.Button(fa, text="选语音", command=pick_audio).pack(side="left", padx=(6, 0))
        ttk.Button(fa, text="♪合成", command=tts_add).pack(side="left", padx=(6, 0))

        ff = ttk.Frame(win)
        ff.pack(fill="x", padx=18, pady=4)
        ttk.Label(ff, text="模型", style="Sub.TLabel", width=8).pack(side="left")
        ttk.Entry(ff, textvariable=v_f, width=20).pack(side="left", fill="x", expand=True)

        def pick():
            f = filedialog.askopenfilename(
                title="选一个文件（模型 / 声音 / 图片都可以上架）", parent=win,
                filetypes=[("3D 模型", "*.vrm *.glb *.gltf *.obj *.fbx *.ply *.spz *.spz4 *.sog"),
                           ("声音商品", "*.mp3 *.wav *.m4a *.aac *.ogg"),
                           ("图片商品", "*.jpg *.jpeg *.png *.webp *.bmp"),
                           ("所有文件", "*.*")])
            if f:
                v_f.set(f)

        ttk.Button(ff, text="选文件", command=pick).pack(side="left", padx=(6, 0))

        # 可拼装零件（可选）：多选几块，上架后头显里这件就多一个「拼装」键
        fp = ttk.Frame(win)
        fp.pack(fill="x", padx=18, pady=4)
        ttk.Label(fp, text="零件", style="Sub.TLabel", width=8).pack(side="left")
        v_parts = tk.StringVar(value="（没选）")
        ttk.Label(fp, textvariable=v_parts, style="Sub.TLabel").pack(side="left", fill="x", expand=True)
        part_files = []

        def pick_parts():
            fs = filedialog.askopenfilenames(
                title="选零件（可多选：头 / 身 / 胳膊 / 腿…）", parent=win,
                filetypes=[("3D 零件", "*.glb *.gltf *.obj *.fbx *.vrm"), ("所有文件", "*.*")])
            if fs:
                part_files[:] = list(fs)
                v_parts.set("%d 个：%s" % (len(fs), "、".join(os.path.basename(f) for f in fs)[:34]))

        ttk.Button(fp, text="选零件(可多选)", command=pick_parts).pack(side="left", padx=(6, 0))
        ttk.Label(win, text="选了零件就变「可拼装」商品：头显里零件一次摊开，随手拼（至少 2 个）",
                  style="Sub.TLabel").pack(anchor="w", padx=18)

        # 动作（可选）：选一个，上架时直接烘进 .vrm
        ttk.Label(win, text="动作（可选 · 只有 .vrm 能套；选好上架时自动烤一份带动作的）",
                  style="Sub.TLabel").pack(anchor="w", padx=18, pady=(10, 2))
        mrow = ttk.Frame(win)
        mrow.pack(fill="x", padx=18, pady=(0, 4))
        motions = be.list_motions()
        v_m = tk.StringVar(value=App._NO_MOTION)
        cb = ttk.Combobox(mrow, textvariable=v_m, state="readonly", width=30,
                          values=[App._NO_MOTION] + [m["label"] for m in motions])
        cb.pack(side="left", fill="x", expand=True)

        def upload_motion_here():
            f = filedialog.askopenfilename(
                title="选自己的动作文件（VMD / 骨架 JSON）", parent=win,
                filetypes=[("动作", "*.vmd *.json"), ("所有文件", "*.*")])
            if not f:
                return
            try:
                os.makedirs(be.DANCE_DIR, exist_ok=True)
                dst = os.path.join(be.DANCE_DIR, os.path.basename(f))
                if os.path.normcase(f) != os.path.normcase(dst):
                    shutil.copy2(f, dst)
            except Exception as e:
                messagebox.showerror("乐铺PC", "动作文件放不进去：%s" % e, parent=win)
                return
            motions[:] = be.list_motions()
            cb.configure(values=[App._NO_MOTION] + [m["label"] for m in motions])
            for m in motions:
                if m["id"].endswith(os.path.basename(f)) or m["label"].startswith(os.path.splitext(os.path.basename(f))[0]):
                    v_m.set(m["label"])
                    break
            messagebox.showinfo("乐铺PC", "动作已进动作库：%s" % os.path.basename(f), parent=win)

        ttk.Button(mrow, text="＋上传动作", command=upload_motion_here).pack(side="left", padx=(6, 0))

        def ok():
            title = v_t.get().strip()
            src = v_f.get().strip()
            pf = list(part_files)
            if not title:
                messagebox.showinfo("乐铺PC", "先写商品名", parent=win)
                return
            if (not src or not os.path.isfile(src)) and len(pf) < 2:
                messagebox.showinfo("乐铺PC", "先选一个文件（模型 / 声音 / 图片），或者选至少 2 个零件", parent=win)
                return
            os.makedirs(be.MODELS, exist_ok=True)
            parts = []
            if pf:
                try:
                    parts = self._copy_parts(pf)
                except Exception as e:
                    messagebox.showerror("乐铺PC", "零件拷不进去：%s" % e, parent=win)
                    return
            name = ""
            dst = ""
            if src and os.path.isfile(src):
                name = os.path.basename(src)
                dst = os.path.join(be.MODELS, name)
                if os.path.normcase(src) != os.path.normcase(dst):
                    shutil.copy2(src, dst)
            audio = ""
            a_src = v_a.get().strip()
            if a_src.lower().startswith("http"):
                audio = a_src
            elif a_src and os.path.isfile(a_src):
                aname = os.path.basename(a_src)
                adst = os.path.join(be.MODELS, aname)
                if os.path.normcase(a_src) != os.path.normcase(adst):
                    shutil.copy2(a_src, adst)
                audio = aname
            items = be.read_catalog()
            mid = ""
            for m in motions:
                if m["label"] == v_m.get():
                    mid = m["id"]
            model_name, mlabel = (name or parts[0]), ""
            if mid and name.lower().endswith(".vrm"):
                baked, err = be.bake_motion(dst, mid)
                if baked:
                    model_name, mlabel = baked, v_m.get()
                else:
                    messagebox.showinfo("乐铺PC", "动作没套上：%s（模型照常上架）" % err, parent=win)
            item = {
                "title": title,
                "price": v_p.get().strip() or "面议",
                "desc": v_d.get().strip(),
                "link": v_l.get().strip(),
                "path": be.DEV_SHOP + model_name,
                "src": name or parts[0],
                "audio": audio,
                "idx": len(items),
            }
            if len(parts) >= 2:                        # 可拼装：零件一起写进目录
                item["parts"] = parts
                item["asm"] = True
            if mlabel:
                item["motion"] = mid
                item["motionLabel"] = mlabel
            items.append(item)
            be.write_catalog(items)
            log("  ＋ 上架「%s」 %s%s%s" % (title, model_name,
                                          ("  动作=" + mlabel) if mlabel else "",
                                          ("  零件=%d" % len(parts)) if len(parts) >= 2 else ""))
            self.cur = len(items) - 1
            self.reload()
            self._refresh_parts()
            self.st_tip.configure(text="已上架：%s（%s%s%s）" % (
                title, model_name, ("，动作 " + mlabel) if mlabel else "",
                ("，%d 个零件可拼装" % len(parts)) if len(parts) >= 2 else ""))
            win.destroy()

        b = ttk.Frame(win)
        b.pack(fill="x", padx=18, pady=16)
        ttk.Button(b, text="上架", style="Accent.TButton", command=ok).pack(side="left")
        ttk.Button(b, text="取消", command=win.destroy).pack(side="left", padx=8)

    # ── 状态 / 预览 ───────────────────────────────────
    def copy_url(self):
        u = be.PUBLIC_URL.get("v") or ""
        if not u:
            v6 = be.public_ipv6()
            if v6:
                u = "http://[%s]:%d" % (v6, be.HTTP_PORT)
        if not u:
            messagebox.showinfo("乐铺PC", "公网地址还在申请，等十几秒再点")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(u)
        self.st_tip.configure(text="公网地址已复制：%s" % u)

    def preview(self):
        webbrowser.open("http://127.0.0.1:%d/preview%s" % (
            be.HTTP_PORT, ("?i=%d" % self.cur) if self.cur >= 0 else ""))

    def _shop_ui(self):
        """顶部那颗开店/关店按钮的字和颜色"""
        if not hasattr(self, "btn_shop"):
            return
        if be.is_open():
            self.btn_shop.configure(text="🟢 营业中 · 点这里关店")
        else:
            self.btn_shop.configure(text="🔴 已关店 · 点这里开店")

    def toggle_shop(self):
        if be.is_open():
            if not messagebox.askokcancel(
                    "关店",
                    "关店后头显就进不来了（房间关掉），\n"
                    "下次再开店公网地址会变一个。\n\n确定关店？", parent=self.root):
                return
            be.close_shop()
        else:
            be.open_shop()
        self._shop_ui()

    def tick(self):
        u = be.PUBLIC_URL.get("v") or ""
        ips = be.local_ips()
        self._n = getattr(self, "_n", 0) + 1
        if self._n % 5 == 1:
            self._v6 = be.public_ipv6() if be.is_open() else ""
        v6 = getattr(self, "_v6", "")
        if be.is_open():
            if u and v6:
                self.st_net.configure(text="公网隧道：%s    公网 IPv6 直连：[%s]:%d" % (u, v6, be.HTTP_PORT),
                                      style="Ok.TLabel")
            elif v6:
                self.st_net.configure(text="公网 IPv6 直连：[%s]:%d（隧道申请中…）" % (v6, be.HTTP_PORT),
                                      style="Ok.TLabel")
            else:
                self.st_net.configure(text=("公网隧道：" + u) if u else "公网：申请中…",
                                      style=("Ok.TLabel" if u else "Sub.TLabel"))
        else:
            self.st_net.configure(text="已关店（头显进不来，点右上角「开店」重开）", style="Sub.TLabel")
        self.st_tip.configure(text="商品 %d 件 · 本机 %s · 端口 %d · 头显里点「进别人的店」就能进" % (
            len(self.items), ips[0] if ips else "-", be.HTTP_PORT))
        self._shop_ui()
        self.root.after(2000, self.tick)


def start_backend():
    import socket
    s = socket.socket()
    try:
        s.bind(("0.0.0.0", be.HTTP_PORT))
    except OSError:
        s.close()
        # 端口被占：以前这里直接 SystemExit，双击的人只会看到"没反应"。
        # 改成弹个框说清楚，并可以直接打开已经在跑的那个网页后台。
        try:
            import tkinter.messagebox as _mb
            import webbrowser as _wb
            if _mb.askyesno(
                    "乐铺PC 已经在开着了",
                    "端口 %d 被占用：多半已经有一个乐铺PC（或店主模式）在跑。\n\n"
                    "点「是」直接打开网页后台 http://127.0.0.1:%d/admin\n"
                    "想开新的窗口版：先把那个旧的关掉，再双击一次。"
                    % (be.HTTP_PORT, be.HTTP_PORT)):
                _wb.open("http://127.0.0.1:%d/admin" % be.HTTP_PORT)
        except Exception:
            pass
        sys.exit(0)
    s.close()
    os.makedirs(be.MODELS, exist_ok=True)
    log("=" * 46)
    log(" 乐铺PC · 电脑当服务器  店名=%s" % be.shop_name())
    log("=" * 46)
    for fn in (be.serve_discovery, be.serve_voice, be.serve_http, be.start_tunnel, be.announce_loop):
        threading.Thread(target=fn, daemon=True).start()


def main():
    start_backend()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
