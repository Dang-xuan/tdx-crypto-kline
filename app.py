from __future__ import annotations

import ctypes
import datetime as dt
import json
import math
import os
import shutil
import struct
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from core import (
    TdxError,
    TdxExternalManager,
    format_scale,
    infer_base_quote,
    make_scaled_name,
    parse_scale_suffix,
    strip_scale_suffix,
    suggest_scale,
)
from export import estimate_bars, write_csv
from providers import (
    INTERVALS,
    ProviderError,
    fetch_daily,
    fetch_jp_daily,
    fetch_jp_klines,
    fetch_klines,
    fetch_us_daily,
    fetch_us_klines,
    normalize_jp_symbol,
    normalize_symbol,
    normalize_us_symbol,
)

APP_TITLE = "通达信行情工具 v1.7.0"
if getattr(sys, "frozen", False):
    # PyInstaller onefile 运行时 __file__ 在临时解压目录，
    # 配置、备份、导出的 TXT 必须放在 exe 同目录。
    DATA_ROOT = Path(sys.executable).resolve().parent
else:
    DATA_ROOT = Path(__file__).resolve().parent
CONFIG_FILE = DATA_ROOT / "config.json"

KLINE_CHOICES = [
    ("1分钟", "1m"),
    ("3分钟", "3m"),
    ("5分钟", "5m"),
    ("15分钟", "15m"),
    ("30分钟", "30m"),
    ("1小时", "1h"),
    ("2小时", "2h"),
    ("4小时", "4h"),
    ("6小时", "6h"),
    ("12小时", "12h"),
    ("1天", "1d"),
    ("1周", "1w"),
]

SOURCE_CHOICES = [
    "自动（数据最多）",
    "Binance",
    "OKX",
    "Bitget",
    "Bitfinex",
    "KuCoin",
    "Kraken",
    "MEXC",
]

EXPORT_SOURCE_CHOICES = [
    "自动（按顺序）",
] + [s for s in SOURCE_CHOICES if not s.startswith("自动")]

SCALE_CHOICES = [
    "自动", "×1", "×10", "×100", "×1,000", "×10,000", "×100,000",
    "×1,000,000", "×10,000,000", "×100,000,000", "×1,000,000,000",
    "×10,000,000,000", "×100,000,000,000", "×1,000,000,000,000",
]


def scale_from_text(text: str, auto: float) -> float:
    if not text or text == "自动":
        return auto
    cleaned = text.replace("×", "").replace(",", "").strip()
    try:
        value = float(cleaned)
        return value if value > 0 else auto
    except ValueError:
        return auto


try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


def find_tdx_root() -> str:
    candidates = [
        r"F:\TDX64",
        r"C:\new_tdx",
        r"D:\new_tdx",
        r"E:\new_tdx",
        r"C:\tdx",
        r"D:\tdx",
        r"E:\tdx",
    ]
    for c in candidates:
        if (Path(c) / "TdxW.exe").exists():
            return c
    try:
        import winreg

        roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for hive, path in roots:
            try:
                key = winreg.OpenKey(hive, path)
            except OSError:
                continue
            for i in range(winreg.QueryInfoKey(key)[0]):
                try:
                    sub = winreg.EnumKey(key, i)
                    sk = winreg.OpenKey(key, sub)
                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                    if "通达信" not in name and "TDX" not in name.upper():
                        continue
                    loc = ""
                    for value in ("InstallLocation", "DisplayIcon"):
                        try:
                            loc = str(winreg.QueryValueEx(sk, value)[0]).strip('"')
                            break
                        except OSError:
                            pass
                    if not loc:
                        continue
                    p = Path(loc)
                    if p.suffix.lower() == ".exe":
                        p = p.parent
                    if (p / "TdxW.exe").exists():
                        return str(p)
                except OSError:
                    continue
    except Exception:
        pass
    return ""


def load_config() -> dict:
    cfg = {
        "tdx_root": "",
        "proxy": "",
        "keep_backups": 30,
    }
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    if not cfg.get("tdx_root") or not (Path(cfg["tdx_root"]) / "TdxW.exe").exists():
        cfg["tdx_root"] = find_tdx_root()
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def fmt_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1060x680")
        self.minsize(920, 560)
        self.configure(bg="#f3f4f6")

        self.cfg = load_config()
        self.manager: TdxExternalManager | None = None
        self.busy = False
        self._make_manager()

        self._build_style()
        self._build_ui()
        self.refresh()

    # ---------- 基础 ----------

    def _make_manager(self) -> None:
        if not self.cfg.get("tdx_root"):
            self.manager = None
            return
        self.manager = TdxExternalManager(
            self.cfg["tdx_root"],
            DATA_ROOT,
            keep_backups=int(self.cfg.get("keep_backups", 30)),
        )

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TButton", font=("Microsoft YaHei", 10), padding=(7, 4))
        style.configure("TLabel", font=("Microsoft YaHei", 10), background="#f3f4f6")
        style.configure("Treeview", font=("Microsoft YaHei", 10), rowheight=26)
        style.configure("Treeview.Heading", font=("Microsoft YaHei", 10, "bold"))
        style.configure("TLabelframe", background="#f3f4f6")
        style.configure("TLabelframe.Label", font=("Microsoft YaHei", 10, "bold"))

    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=(14, 12, 14, 6))
        top.pack(fill="x")
        ttk.Label(top, text="通达信目录：").pack(side="left")
        self.tdx_var = tk.StringVar(value=self.cfg.get("tdx_root", ""))
        ttk.Entry(top, textvariable=self.tdx_var, width=52).pack(side="left", padx=(4, 6))
        ttk.Button(top, text="浏览...", command=self.on_browse).pack(side="left")
        ttk.Button(top, text="应用", command=self.on_apply).pack(side="left", padx=6)
        self.run_var = tk.StringVar(value="")
        self.run_label = tk.Label(
            top, textvariable=self.run_var, font=("Microsoft YaHei", 10, "bold"),
            bg="#f3f4f6", fg="#6b7280",
        )
        self.run_label.pack(side="right")

        bar = ttk.Frame(self, padding=(14, 4, 14, 8))
        bar.pack(fill="x")
        self.btn_add = ttk.Button(bar, text="添加品种", command=self.on_add)
        self.btn_update = ttk.Button(bar, text="更新选中", command=self.on_update)
        self.btn_rescale = ttk.Button(bar, text="低价放大", command=self.on_rescale)
        self.btn_minute = ttk.Button(bar, text="写入5分钟", command=self.on_minute)
        self.btn_export = ttk.Button(bar, text="导出CSV", command=self.on_export)
        self.btn_delete = ttk.Button(bar, text="删除选中", command=self.on_delete)
        self.btn_restore = ttk.Button(bar, text="还原备份", command=self.on_restore)
        self.btn_refresh = ttk.Button(bar, text="刷新列表", command=self.refresh)
        self.btn_open = ttk.Button(bar, text="数据目录", command=self.on_open_data)
        for b in (self.btn_add, self.btn_update, self.btn_rescale, self.btn_minute,
                  self.btn_export, self.btn_delete, self.btn_restore,
                  self.btn_refresh, self.btn_open):
            b.pack(side="left", padx=(0, 6))

        box = ttk.Frame(self, padding=(14, 0, 14, 0))
        box.pack(fill="both", expand=True)
        columns = ("code", "name", "provider", "scale", "bars", "m5", "first", "last", "size")
        self.tree = ttk.Treeview(box, columns=columns, show="headings", selectmode="browse")
        headings = {
            "code": ("代码", 80),
            "name": ("简称", 120),
            "provider": ("数据源", 105),
            "scale": ("价格放大", 100),
            "bars": ("日线", 80),
            "m5": ("5分钟", 80),
            "first": ("起始", 105),
            "last": ("最新", 105),
            "size": ("日线文件", 90),
        }
        for col, (text, width) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="center" if col != "name" else "w")
        vsb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.show_info())

        bottom = ttk.Frame(self, padding=(14, 8, 14, 10))
        bottom.pack(fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bottom, textvariable=self.status_var).pack(side="left")

    # ---------- 状态 ----------

    def set_status(self, text: str) -> None:
        self.status_var.set(text)
        self.update_idletasks()

    def set_busy(self, busy: bool, text: str = "") -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_add, self.btn_update, self.btn_rescale, self.btn_minute,
                  self.btn_export, self.btn_delete, self.btn_restore, self.btn_refresh):
            b.configure(state=state)
        if text:
            self.set_status(text)

    def refresh(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not self.manager:
            self.run_var.set("未找到通达信")
            self.run_label.configure(fg="#dc2626")
            self.set_status("请先选择通达信安装目录，然后点“应用”。")
            return
        try:
            self.manager.validate()
            instruments = self.manager.read_instruments()
            meta = self.manager.load_meta()
        except Exception as exc:
            messagebox.showerror("读取失败", str(exc), parent=self)
            self.set_status(str(exc))
            return
        for inst in instruments:
            info = meta.get(inst.code, {})
            provider = info.get("provider", "")
            m5 = self.manager.lc5_info(inst.code)
            m5_text = f"{m5['bars']:,} 根" if m5["bars"] else "—"
            self.tree.insert(
                "",
                "end",
                iid=inst.code,
                values=(
                    inst.code,
                    inst.name,
                    provider,
                    format_scale(inst.scale),
                    inst.bars,
                    m5_text,
                    inst.first_date,
                    inst.last_date,
                    fmt_size(inst.size),
                ),
            )
        if instruments:
            self.tree.selection_set(instruments[0].code)
        self.update_run_status()
        self.set_status(f"共 {len(instruments)} 个外部品种。")

    def update_run_status(self) -> None:
        if not self.manager:
            return
        if self.manager.tdx_running():
            self.run_var.set("通达信运行中（修改前请关闭）")
            self.run_label.configure(fg="#dc2626")
        else:
            self.run_var.set("通达信已关闭")
            self.run_label.configure(fg="#059669")

    def selected_code(self) -> str | None:
        sel = self.tree.selection()
        return sel[0] if sel else None

    def show_info(self) -> None:
        code = self.selected_code()
        if not code:
            return
        values = self.tree.item(code, "values")
        messagebox.showinfo(
            "品种信息",
            f"代码：{values[0]}" + chr(10)
            + f"简称：{values[1]}" + chr(10)
            + f"数据源：{values[2] or '未知'}" + chr(10)
            + f"价格放大：{values[3]}" + chr(10)
            + f"日线：{values[4]} 根" + chr(10)
            + f"5分钟线：{values[5]}" + chr(10)
            + f"日线区间：{values[6]} ~ {values[7]}" + chr(10)
            + f"在通达信中输入 {values[0]} 即可打开。" + chr(10)
            + f"真实价格 = 通达信显示价格 ÷ 放大倍数。",
            parent=self,
        )

    # ---------- 按钮 ----------

    def on_browse(self) -> None:
        path = filedialog.askdirectory(parent=self, title="选择通达信安装目录")
        if path:
            self.tdx_var.set(path)

    def on_apply(self) -> None:
        path = self.tdx_var.get().strip().strip('"')
        if not path:
            messagebox.showwarning("提示", "请先选择通达信安装目录。", parent=self)
            return
        if not (Path(path) / "TdxW.exe").exists():
            messagebox.showerror("目录不对", f"{path}\n下面没有找到 TdxW.exe。", parent=self)
            return
        self.cfg["tdx_root"] = path
        save_config(self.cfg)
        self._make_manager()
        self.refresh()

    def on_rescale(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        RescaleDialog(self, code)

    def on_minute(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        MinuteDialog(self, code)

    def on_export(self) -> None:
        if self.busy:
            return
        ExportDialog(self, self.selected_code() if self.manager else None)

    def on_add(self) -> None:
        if self.busy:
            return
        if not self.manager:
            messagebox.showwarning("提示", "请先设置通达信目录。", parent=self)
            return
        AddDialog(self)

    def on_update(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        try:
            self.manager.ensure_closed()
        except Exception as exc:
            messagebox.showerror("无法更新", str(exc), parent=self)
            return
        values = self.tree.item(code, "values")
        name = values[1]
        meta = self.manager.load_meta().get(code, {})
        market = meta.get("market", "crypto")
        if market == "jp":
            base = meta.get("base") or normalize_jp_symbol(name)
            quote = "JPY"
            prompt = f"从 Yahoo Finance 更新 {base} 的日股日线？"
        elif market == "us":
            base = meta.get("base") or normalize_us_symbol(name)
            quote = "USD"
            prompt = f"从 Yahoo Finance 更新 {base} 的美股日线？"
        else:
            base = meta.get("base") or infer_base_quote(name)[0]
            quote = meta.get("quote") or infer_base_quote(name)[1]
            prompt = f"更新 {code} {name} 的日线数据？数据源会自动选择 {base} 的最长历史。"
        if not messagebox.askyesno("确认更新", prompt, parent=self):
            return
        self.set_busy(True, f"正在获取 {base} 日线...")
        threading.Thread(
            target=self._update_worker,
            args=(code, base, quote, market),
            daemon=True,
        ).start()

    def _update_worker(self, code: str, base: str, quote: str, market: str) -> None:
        try:
            if market == "jp":
                res = fetch_jp_daily(base, proxy=self.cfg.get("proxy", ""))
            elif market == "us":
                res = fetch_us_daily(base, proxy=self.cfg.get("proxy", ""))
            else:
                res = fetch_daily(base, quote, proxy=self.cfg.get("proxy", ""))
            self.manager.update_instrument(code, res.bars)  # type: ignore[union-attr]
            meta = self.manager.load_meta()  # type: ignore[union-attr]
            info = meta.get(code, {})
            info.update({
                "base": base,
                "quote": res.quote,
                "provider": res.provider,
                "pair": res.pair,
                "market": market,
                "updated": dt.datetime.now().isoformat(timespec="seconds"),
            })
            meta[code] = info
            self.manager.save_meta(meta)  # type: ignore[union-attr]
            self.after(0, lambda: self._update_done(code, res))
        except Exception as exc:
            self.after(0, lambda e=exc: self._update_error(e))

    def _update_done(self, code: str, res) -> None:
        self.set_busy(False)
        self.refresh()
        self.set_status(f"{code} 已更新：{len(res.bars)} 根（{res.provider} {res.pair}）")
        messagebox.showinfo(
            "更新完成",
            f"{code} 已更新。\n数据源：{res.provider} {res.pair}\n"
            f"K线：{len(res.bars)} 根\n最新：{res.bars[-1].date}",
            parent=self,
        )

    def _update_error(self, exc: Exception) -> None:
        self.set_busy(False)
        self.refresh()
        messagebox.showerror("更新失败", str(exc), parent=self)

    def on_delete(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        values = self.tree.item(code, "values")
        name = values[1]
        try:
            self.manager.ensure_closed()
        except Exception as exc:
            messagebox.showerror("无法删除", str(exc), parent=self)
            return
        if not messagebox.askyesno(
            "确认删除",
            f"删除 {code} {name}？\n\n会先自动备份，之后可以在“还原备份”里恢复。",
            parent=self,
        ):
            return
        try:
            self.manager.delete_instrument(code)
            self.manager.log(f"delete {code} {name}")
            self.refresh()
            self.set_status(f"已删除 {code} {name}，备份已保留。")
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc), parent=self)

    def on_restore(self) -> None:
        if self.busy or not self.manager:
            return
        RestoreDialog(self)

    def on_open_data(self) -> None:
        os.startfile(str(DATA_ROOT))  # type: ignore[attr-defined]


class AddDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("添加品种")
        self.geometry("640x480")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()
        self.result = None
        self.busy = False
        self.auto_scale = 1.0
        self.market = "crypto"
        self._build()

    def _build(self) -> None:
        pad = {"padx": 14, "pady": 6}
        frm = ttk.Frame(self, padding=(14, 12))
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="币种代码").grid(row=0, column=0, sticky="w", **pad)
        self.symbol_var = tk.StringVar()
        e = ttk.Entry(frm, textvariable=self.symbol_var, width=28)
        e.grid(row=0, column=1, sticky="w", **pad)
        e.focus_set()
        ttk.Label(frm, text="日股 / 加密 / 美股").grid(row=0, column=2, sticky="w", **pad)

        row1 = ttk.Frame(frm)
        row1.grid(row=1, column=0, columnspan=5, sticky="we", padx=14, pady=6)
        ttk.Label(row1, text="市场").pack(side="left")
        self.market_var = tk.StringVar(value="加密")
        self.market_combo = ttk.Combobox(
            row1, textvariable=self.market_var, values=["加密", "日股", "美股"],
            width=8, state="readonly",
        )
        self.market_combo.pack(side="left", padx=(6, 16))
        ttk.Label(row1, text="计价货币").pack(side="left")
        self.quote_var = tk.StringVar(value="AUTO")
        self.quote_combo = ttk.Combobox(
            row1, textvariable=self.quote_var, values=["AUTO", "USD", "USDT"],
            width=10, state="readonly",
        )
        self.quote_combo.pack(side="left", padx=(6, 0))
        self.market_combo.bind("<<ComboboxSelected>>", lambda e: self._on_market_change())

        src = ttk.Frame(frm)
        src.grid(row=2, column=0, columnspan=5, sticky="we", padx=14, pady=6)
        ttk.Label(src, text="数据源").pack(side="left")
        self.source_var = tk.StringVar(value=SOURCE_CHOICES[0])
        self.source_combo = ttk.Combobox(
            src, textvariable=self.source_var, values=SOURCE_CHOICES,
            width=18, state="readonly",
        )
        self.source_combo.pack(side="left", padx=(6, 8))
        self.source_combo.bind("<<ComboboxSelected>>", lambda e: self._on_source_change())

        ttk.Label(frm, text="品种简称").grid(row=3, column=0, sticky="w", **pad)
        self.name_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.name_var, width=28).grid(row=3, column=1, sticky="w", **pad)
        ttk.Label(frm, text="最多 8 个英文字符").grid(row=3, column=2, sticky="w", **pad)

        ttk.Label(frm, text="价格放大").grid(row=4, column=0, sticky="w", **pad)
        self.scale_var = tk.StringVar(value="自动")
        ttk.Combobox(
            frm, textvariable=self.scale_var, values=SCALE_CHOICES,
            width=18, state="readonly",
        ).grid(row=4, column=1, sticky="w", **pad)
        ttk.Label(frm, text="低价币自动放大，K线形状和指标不变").grid(
            row=4, column=2, sticky="w", **pad
        )

        self.preview = tk.Text(frm, height=7, width=70, font=("Consolas", 9), wrap="word")
        self.preview.grid(row=5, column=0, columnspan=3, sticky="we", padx=14, pady=(10, 4))
        self.preview.insert("1.0", "先点“获取数据”，程序会同时查询各平台，自动选历史最长的一家。")
        self.preview.configure(state="disabled")

        bar = ttk.Frame(frm)
        bar.grid(row=6, column=0, columnspan=3, sticky="we", padx=14, pady=(8, 4))
        self.btn_fetch = ttk.Button(bar, text="获取数据", command=self.fetch)
        self.btn_fetch.pack(side="left")
        self.btn_add = ttk.Button(bar, text="添加", command=self.add, state="disabled")
        self.btn_add.pack(side="left", padx=8)
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right")
        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.grid(row=7, column=0, columnspan=3, sticky="we", padx=14, pady=(6, 2))

        self.symbol_var.trace_add("write", lambda *a: self._on_symbol_change())
        self.scale_var.trace_add("write", lambda *a: self._apply_scale_preview())
        self.bind("<Return>", lambda e: self.fetch())

    def _on_source_change(self) -> None:
        self.result = None
        self.btn_add.configure(state="disabled")
        self._set_preview(
            f"已选择数据源：{self.source_var.get()}，请点“获取数据”。"
        )

    def _on_market_change(self) -> None:
        market = self.market_var.get()
        if market == "加密":
            self.quote_combo.configure(state="readonly")
            self.source_combo.configure(state="readonly", values=SOURCE_CHOICES)
            self.source_var.set(SOURCE_CHOICES[0])
        else:
            self.quote_combo.configure(state="disabled")
            self.source_combo.configure(state="disabled", values=["Yahoo Finance"])
            self.source_var.set("Yahoo Finance")
        self.result = None
        self.btn_add.configure(state="disabled")
        self._on_symbol_change()
        self._set_preview(f"市场：{market}，请点“获取数据”。")

    def _on_symbol_change(self) -> None:
        text = self.symbol_var.get().strip()
        if not text:
            return
        market = self.market_var.get()
        try:
            if market == "美股":
                base = normalize_us_symbol(text)
                self.name_var.set(base.replace("^", "")[:8])
            elif market == "日股":
                base = normalize_jp_symbol(text).replace(".T", "").replace("^", "")
                self.name_var.set(base[:8])
            else:
                base, quote = normalize_symbol(text)
                self.name_var.set((base + ("" if quote == "AUTO" else quote))[:8])
        except Exception:
            pass

    def _set_preview(self, text: str) -> None:
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        self.preview.configure(state="disabled")

    def fetch(self) -> None:
        if self.busy:
            return
        text = self.symbol_var.get().strip()
        if not text:
            messagebox.showwarning("提示", "请输入代码，例如 BTC / 7203 / AAPL。", parent=self)
            return
        market = self.market_var.get()
        is_jp = market == "日股"
        is_us = market == "美股"
        self.market = {"加密": "crypto", "日股": "jp", "美股": "us"}[market]
        source = "Yahoo Finance" if (is_jp or is_us) else self.source_var.get()
        source = "auto" if source.startswith("自动") else source
        self.busy = True
        self.btn_fetch.configure(state="disabled")
        self.btn_add.configure(state="disabled")
        self.progress.start(12)
        if is_jp:
            self._set_preview("正在查询 Yahoo Finance 日股日线...")
        elif is_us:
            self._set_preview("正在查询 Yahoo Finance 美股日线...")
        elif source == "auto":
            self._set_preview("正在同时查询各平台，自动选历史最长（约 20~40 秒）...")
        else:
            self._set_preview(f"正在查询 {source} 的日线...")
        threading.Thread(
            target=self._fetch_worker,
            args=(text, self.quote_var.get(), market, source),
            daemon=True,
        ).start()

    def _fetch_worker(self, text: str, quote: str, market: str, source: str) -> None:
        try:
            if market == "日股":
                res = fetch_jp_daily(text, proxy=self.app.cfg.get("proxy", ""))
            elif market == "美股":
                res = fetch_us_daily(text, proxy=self.app.cfg.get("proxy", ""))
            else:
                res = fetch_daily(
                    text, quote,
                    proxy=self.app.cfg.get("proxy", ""),
                    source=source,
                )
            self.after(0, lambda: self._fetch_done(res))
        except Exception as exc:
            self.after(0, lambda e=exc: self._fetch_error(e))

    def _fetch_done(self, res) -> None:
        self.busy = False
        self.progress.stop()
        self.btn_fetch.configure(state="normal")
        self.result = res
        self.market = {"加密": "crypto", "日股": "jp", "美股": "us"}[
            self.market_var.get()
        ]
        if self.source_var.get().startswith("自动") and res.provider in SOURCE_CHOICES:
            self.source_var.set(res.provider)
        self.auto_scale = suggest_scale(res.bars)
        self.scale_var.set("自动")
        self._apply_scale_preview()
        self.btn_add.configure(state="normal")

    def _apply_scale_preview(self) -> None:
        if not self.result:
            return
        res = self.result
        scale = scale_from_text(self.scale_var.get(), self.auto_scale)
        raw = res.bars[-1].close
        if self.market == "us":
            symbol = normalize_us_symbol(self.symbol_var.get())
            base = symbol.replace("^", "")
            self.name_var.set(make_scaled_name(base, scale))
            lines = [
                f"市场：美股    Yahoo Finance    {res.pair}",
                f"区间：{res.bars[0].date} ~ {res.bars[-1].date}    共 {len(res.bars)} 根日线",
                f"最新收盘：{raw:.4f} USD",
                f"价格放大：{format_scale(scale)}    →    显示价格：{raw * scale:.4f}",
                f"将写入：代码自动分配（397xxx），简称 {self.name_var.get()}",
                "美股为拆股调整后的价格；成交量单位股。",
            ]
        elif self.market == "jp":
            symbol = normalize_jp_symbol(self.symbol_var.get())
            base = symbol.replace(".T", "").replace("^", "")
            self.name_var.set(make_scaled_name(base, scale))
            lines = [
                f"市场：日股    Yahoo Finance    {res.pair}",
                f"区间：{res.bars[0].date} ~ {res.bars[-1].date}    共 {len(res.bars)} 根日线",
                f"最新收盘：{raw:.4f} JPY",
                f"价格放大：{format_scale(scale)}    →    显示价格：{raw * scale:.4f}",
                f"将写入：代码自动分配（397xxx），简称 {self.name_var.get()}",
                "日线为拆股调整后的价格；成交量单位股。",
            ]
        else:
            base, _ = normalize_symbol(self.symbol_var.get())
            name_base = base if scale > 1 else (base + (res.quote if res.quote in ("USD", "USDT") else ""))
            self.name_var.set(make_scaled_name(name_base, scale))
            lines = [
                f"数据源：{res.provider}    {res.pair}    计价：{res.quote}（已自动选历史最长）",
                f"区间：{res.bars[0].date} ~ {res.bars[-1].date}    共 {len(res.bars)} 根日线",
                f"原始最新价：{raw:.8g}",
                f"价格放大：{format_scale(scale)}    →    显示最新价：{raw * scale:.6g}",
                f"将写入：代码自动分配（397xxx），简称 {self.name_var.get()}",
                "成交量不变，成交额同步放大；K线形状和指标不变。",
            ]
            original = self.symbol_var.get().strip().upper()
            if original.startswith("THENA"):
                lines.append("提示：THENA 的交易所代码是 THE，币安交易对是 THEUSDT。")
        self._set_preview((chr(10)).join(lines))

    def _fetch_error(self, exc: Exception) -> None:
        self.busy = False
        self.progress.stop()
        self.btn_fetch.configure(state="normal")
        self._set_preview(f"获取失败：\n{exc}")
        messagebox.showerror("获取失败", str(exc), parent=self)

    def add(self) -> None:
        if self.busy or not self.result:
            return
        name = self.name_var.get().strip().upper()
        if not name:
            messagebox.showwarning("提示", "请填写品种简称。", parent=self)
            return
        market = self.market
        if market == "jp":
            base = normalize_jp_symbol(self.symbol_var.get())
        elif market == "us":
            base = normalize_us_symbol(self.symbol_var.get())
        else:
            base, _ = normalize_symbol(self.symbol_var.get())
        scale = scale_from_text(self.scale_var.get(), self.auto_scale)
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("无法添加", str(exc), parent=self)
            return
        try:
            inst = self.app.manager.add_instrument(  # type: ignore[union-attr]
                name, self.result.bars, base, self.result.quote,
                self.result.provider, self.result.pair, scale=scale, market=market,
            )
            self.app.manager.log(f"add {inst.code} {inst.name} {self.result.provider} {self.result.pair}")  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("添加失败", str(exc), parent=self)
            return
        self.app.refresh()
        want5m = False
        summary = (
            f"品种代码：{inst.code}" + chr(10)
            + f"简称：{inst.name}" + chr(10)
            + f"K线：{inst.bars} 根" + chr(10)
            + f"价格放大：{format_scale(scale)}" + chr(10) + chr(10)
            + f"启动通达信后，输入 {inst.code} 回车即可打开 K 线。" + chr(10)
            + f"真实价格 = 显示价格 ÷ {scale:g}。"
        )
        if self.market == "crypto":
            want5m = messagebox.askyesno(
                "添加成功",
                summary + chr(10) + chr(10)
                + "要现在写入近 30 天的 5 分钟线吗？" + chr(10)
                + "（写入后 5 分钟直接看，30/60 分钟用“多分钟”）",
                parent=self,
            )
        else:
            messagebox.showinfo("添加成功", summary, parent=self)
        self.destroy()
        if want5m:
            self.app.after(80, lambda: MinuteDialog(self.app, inst.code))


class ExportDialog(tk.Toplevel):
    def __init__(self, app: App, code: str | None = None):
        super().__init__(app)
        self.app = app
        self.code = code
        self.inst = None
        self.meta: dict = {}
        self.default_base = ""
        self.scale = 1.0
        self.market = "crypto"
        self.busy = False
        self.out_path: Path | None = None

        if code and app.manager:
            instruments = {i.code: i for i in app.manager.read_instruments()}
            inst = instruments.get(code)
            if inst:
                self.inst = inst
                self.meta = app.manager.load_meta().get(code, {})
                self.default_base = self.meta.get("base") or infer_base_quote(inst.name)[0]
                self.scale = inst.scale
                self.market = self.meta.get("market", "crypto")

        self.title("导出 CSV")
        self.geometry("700x520")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()
        self._build()

    def _build(self) -> None:
        nl = chr(10)
        frm = ttk.Frame(self, padding=(16, 14))
        frm.pack(fill="both", expand=True)

        ttk.Label(
            frm,
            text=(
                "把交易所 K 线导出成 CSV，Excel、TradingView、Python 都能直接用。" + nl
                + "时间是 UTC；默认导出真实价格，不包含通达信的放大倍数。"
            ),
            justify="left",
            wraplength=660,
        ).pack(anchor="w")

        if self.inst:
            info = (
                f"已选品种：{self.inst.code} {self.inst.name}    "
                f"日线数据源：{self.meta.get('provider', '未知')}    "
                f"价格放大：{format_scale(self.scale)}"
            )
        else:
            info = "未选中品种，可以直接输入币种代码导出任意币种。"
        ttk.Label(frm, text=info, foreground="#374151").pack(anchor="w", pady=(8, 10))

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="市场", width=12).pack(side="left")
        self.market_var = tk.StringVar(
            value={"jp": "日股", "us": "美股"}.get(self.market, "加密")
        )
        self.market_combo = ttk.Combobox(
            row, textvariable=self.market_var, values=["加密", "日股", "美股"],
            width=10, state="readonly",
        )
        self.market_combo.pack(side="left", padx=(0, 8))
        self.market_combo.bind("<<ComboboxSelected>>", lambda e: self._on_market_change())

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="币种代码", width=12).pack(side="left")
        self.symbol_var = tk.StringVar(value=self.default_base)
        ttk.Entry(row, textvariable=self.symbol_var, width=22).pack(side="left", padx=(0, 8))
        ttk.Label(row, text="例如 BTC、ETH、XMR、THENA", foreground="#6b7280").pack(side="left")

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="K线周期", width=12).pack(side="left")
        self.period_var = tk.StringVar(value="5分钟")
        self.period_labels = [label for label, _ in KLINE_CHOICES]
        self.period_combo = ttk.Combobox(
            row, textvariable=self.period_var, values=self.period_labels,
            width=14, state="readonly",
        )
        self.period_combo.pack(side="left", padx=(0, 8))
        ttk.Label(row, text="1分钟 ~ 1周", foreground="#6b7280").pack(side="left")

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="数据源", width=12).pack(side="left")
        self.source_var = tk.StringVar(value=EXPORT_SOURCE_CHOICES[0])
        self.source_combo = ttk.Combobox(
            row, textvariable=self.source_var, values=EXPORT_SOURCE_CHOICES,
            width=20, state="readonly",
        )
        self.source_combo.pack(side="left", padx=(0, 8))
        ttk.Label(
            row, text="自动按顺序取第一个有数据的平台", foreground="#6b7280"
        ).pack(side="left")

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="历史天数", width=12).pack(side="left")
        self.days_var = tk.StringVar(value="30")
        days_box = ttk.Combobox(
            row, textvariable=self.days_var,
            values=["1", "3", "7", "14", "30", "90", "180", "365", "730"],
            width=10,
        )
        days_box.pack(side="left", padx=(0, 8))
        ttk.Label(
            row, text="可以直接输入；交易所没有更早数据时按实际返回",
            foreground="#6b7280",
        ).pack(side="left")

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(8, 2))
        self.display_var = tk.BooleanVar(value=False)
        cb = ttk.Checkbutton(
            row,
            text=f"按通达信显示价格导出（含放大倍数 {format_scale(self.scale)}）",
            variable=self.display_var,
        )
        cb.pack(side="left")
        if self.scale <= 1:
            cb.configure(state="disabled")

        self.estimate_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.estimate_var, foreground="#2563eb").pack(
            anchor="w", pady=(6, 2)
        )

        ttk.Label(
            frm,
            text=(
                "数据源可以选“自动”，也可以指定 Binance / OKX / Bitfinex 等。" + nl
                + "导出不会修改通达信文件，通达信开着也能用。"
            ),
            foreground="#6b7280",
            justify="left",
            wraplength=660,
        ).pack(anchor="w", pady=(6, 4))

        self.status_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.status_var, foreground="#2563eb").pack(
            anchor="w", pady=(4, 0)
        )

        bar = ttk.Frame(frm)
        bar.pack(fill="x", pady=(10, 0))
        self.btn_start = ttk.Button(bar, text="导出", command=self.start)
        self.btn_start.pack(side="left")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="left", padx=8)

        self.progress = ttk.Progressbar(
            frm, mode="determinate", maximum=100, value=0
        )
        self.progress.pack(fill="x", pady=(10, 0))

        self.period_var.trace_add("write", lambda *a: self._update_estimate())
        self.days_var.trace_add("write", lambda *a: self._update_estimate())
        self._update_estimate()

        if self.market_var.get() != "加密":
            self._on_market_change()

    def _on_market_change(self) -> None:
        market = self.market_var.get()
        if market == "加密":
            self.period_combo.configure(values=self.period_labels)
            self.source_combo.configure(state="readonly", values=EXPORT_SOURCE_CHOICES)
            self.source_var.set(EXPORT_SOURCE_CHOICES[0])
        else:
            allowed = ["1分钟", "5分钟", "15分钟", "30分钟", "1小时", "1天", "1周"]
            self.period_combo.configure(values=allowed)
            if self.period_var.get() not in allowed:
                self.period_var.set("1天")
            self.source_combo.configure(state="disabled", values=["Yahoo Finance"])
            self.source_var.set("Yahoo Finance")
        self._update_estimate()

    def _interval(self) -> str:
        for label, code in KLINE_CHOICES:
            if label == self.period_var.get():
                return code
        return "5m"

    def _days(self) -> int:
        try:
            return int(self.days_var.get().strip())
        except ValueError:
            return 0

    def _update_estimate(self) -> None:
        if self.market == "jp":
            return
        days = self._days()
        interval = self._interval()
        if days <= 0:
            self.estimate_var.set("请输入有效的天数。")
            return
        est = estimate_bars(INTERVALS[interval]["ms"] // 1000, days)
        text = f"预计约 {est:,} 根 K 线，UTC 时间"
        if est > 200_000:
            text += "  ——  太多了，请减少天数"
            self.estimate_var.set(text)
        else:
            self.estimate_var.set(text)

    def start(self) -> None:
        if self.busy:
            return
        market = self.market_var.get()
        try:
            if market == "美股":
                base = normalize_us_symbol(self.symbol_var.get())
            elif market == "日股":
                base = normalize_jp_symbol(self.symbol_var.get())
            else:
                base, _ = normalize_symbol(self.symbol_var.get())
        except ProviderError as exc:
            messagebox.showerror("代码不对", str(exc), parent=self)
            return
        days = self._days()
        interval = self._interval()
        if days < 1 or days > 3650:
            messagebox.showwarning("天数不对", "请输入 1~3650 天。", parent=self)
            return
        est = estimate_bars(INTERVALS[interval]["ms"] // 1000, days)
        if est > 200_000:
            messagebox.showwarning(
                "数据太多",
                f"预计 {est:,} 根，超过 20 万根。请减少天数，或改用更大的周期。",
                parent=self,
            )
            return

        use_scale = self.scale if (self.inst and base == self.default_base) else 1.0
        display = bool(self.display_var.get()) and use_scale > 1
        date_only = interval in ("1d", "1w")
        source = self.source_var.get()
        source = "auto" if source.startswith("自动") else source

        out_dir = DATA_ROOT / "export"
        out_dir.mkdir(parents=True, exist_ok=True)
        default_name = (
            f"{base}_{interval}_{dt.datetime.now():%Y%m%d_%H%M}.csv"
        )
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="保存 CSV",
            initialdir=str(out_dir),
            initialfile=default_name,
            defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        self.out_path = Path(chosen)

        self.busy = True
        self.btn_start.configure(state="disabled")
        self.progress.configure(value=0)
        self.status_var.set(f"正在获取 {base} 的 {interval} 数据...")
        threading.Thread(
            target=self._worker,
            args=(base, interval, days, use_scale, display, date_only, source, market),
            daemon=True,
        ).start()

    def _worker(
        self, base: str, interval: str, days: int,
        scale: float, display: bool, date_only: bool, source: str, market: str,
    ) -> None:
        try:
            if market == "美股":
                res = fetch_us_klines(
                    base, interval, days=days,
                    proxy=self.app.cfg.get("proxy", ""),
                )
                self.after(0, lambda: self._progress_ui("Yahoo Finance", 1, 1))
            elif market == "日股":
                res = fetch_jp_klines(
                    base, interval, days=days,
                    proxy=self.app.cfg.get("proxy", ""),
                )
                self.after(0, lambda: self._progress_ui("Yahoo Finance", 1, 1))
            else:
                res = fetch_klines(
                    base, interval, days=days,
                    proxy=self.app.cfg.get("proxy", ""), min_bars=1,
                    progress=self._progress, source=source,
                )
            self.after(0, lambda: self.status_var.set("正在写 CSV..."))
            count = write_csv(
                self.out_path, res.bars,  # type: ignore[arg-type]
                scale=scale, display_prices=display, date_only=date_only,
            )
            self.after(0, lambda: self._done(res, count))
        except Exception as exc:
            self.after(0, lambda e=exc: self._error(e))

    def _progress(self, provider: str, got: int, total: int) -> None:
        self.after(0, lambda: self._progress_ui(provider, got, total))

    def _progress_ui(self, provider: str, got: int, total: int) -> None:
        pct = min(99.0, got * 100.0 / max(1, total))
        self.progress.configure(value=pct)
        self.status_var.set(f"{provider}：已获取 {got:,} / {total:,} 根")

    def _done(self, res, count: int) -> None:
        self.busy = False
        self.progress.configure(value=100)
        self.status_var.set("")
        messagebox.showinfo(
            "导出完成",
            f"已导出 {count:,} 根 K 线" + chr(10)
            + f"数据源：{res.provider} {res.pair}" + chr(10)
            + f"文件：{self.out_path}",
            parent=self,
        )
        if messagebox.askyesno("打开文件夹", "要打开 CSV 所在文件夹吗？", parent=self.app):
            os.startfile(str(self.out_path.parent))  # type: ignore[attr-defined]
        self.destroy()

    def _error(self, exc: Exception) -> None:
        self.busy = False
        self.progress.configure(value=0)
        self.btn_start.configure(state="normal")
        self.status_var.set("")
        messagebox.showerror("导出失败", str(exc), parent=self)


class MinuteDialog(tk.Toplevel):
    def __init__(self, app: App, code: str):
        super().__init__(app)
        self.app = app
        self.code = code
        self.title("写入5分钟线")
        self.geometry("700x460")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()
        self.busy = False

        instruments = {i.code: i for i in app.manager.read_instruments()}  # type: ignore[union-attr]
        if code not in instruments:
            messagebox.showerror("错误", f"没有找到品种 {code}", parent=self)
            self.destroy()
            return
        self.inst = instruments[code]
        self.meta = app.manager.load_meta().get(code, {})  # type: ignore[union-attr]
        self.market = self.meta.get("market", "crypto")
        self.current = app.manager.lc5_info(code)  # type: ignore[union-attr]
        self._build()

    def _build(self) -> None:
        nl = chr(10)
        frm = ttk.Frame(self, padding=(16, 14))
        frm.pack(fill="both", expand=True)

        ttk.Label(
            frm,
            text=(
                "5 分钟图直接读这份数据。" + nl
                + "标准 15/30/60 分钟会按 A 股交易时段合并，24 小时品种会折叠夜间 K 线；"
                + "要看 30/60 分钟请用：右键图表 → 周期 → 多分钟，或直接用 2 小时。" + nl
                + "时间是 UTC（00:00~23:55），价格和放大倍数与日线一致。"
            ),
            wraplength=650,
            justify="left",
        ).pack(anchor="w")

        info = (
            f"代码：{self.inst.code}    简称：{self.inst.name}" + nl
            + f"日线数据源：{self.meta.get('provider', '未知')} {self.meta.get('pair', '')}" + nl
            + f"当前5分钟线："
            + (
                f"{self.current['bars']:,} 根    {self.current['first']} ~ {self.current['last']}"
                if self.current["bars"] else "还没有写入"
            )
        )
        ttk.Label(frm, text=info, justify="left", foreground="#374151").pack(
            anchor="w", pady=(12, 10)
        )

        row = ttk.Frame(frm)
        row.pack(anchor="w", pady=4)
        ttk.Label(row, text="写入天数").pack(side="left")
        self.days_var = tk.StringVar(value="30 天")
        combo = ttk.Combobox(
            row, textvariable=self.days_var, values=["7 天", "30 天", "90 天", "180 天"],
            width=12, state="readonly",
        )
        combo.pack(side="left", padx=(8, 12))
        ttk.Label(
            row, text="1 天 288 根；选多久，5 分钟和多分钟周期就能往前翻多久",
            foreground="#6b7280",
        ).pack(side="left")

        ttk.Label(
            frm,
            text=(
                "写入前请先完全关闭通达信。文件会写到 vipdoc\\sz\\fzline\\sz"
                + self.inst.code + ".lc5。" + nl
                + "数据源按 Binance → Bitfinex → Bitget → MEXC → KuCoin → OKX 自动选择。"
            ),
            foreground="#6b7280",
            wraplength=650,
            justify="left",
        ).pack(anchor="w", pady=(10, 6))

        self.status_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.status_var, foreground="#2563eb").pack(
            anchor="w", pady=(4, 2)
        )

        bar = ttk.Frame(frm)
        bar.pack(fill="x", pady=(8, 0))
        self.btn_start = ttk.Button(bar, text="开始写入", command=self.start)
        self.btn_start.pack(side="left")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="left", padx=8)

        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.pack(fill="x", pady=(10, 0))

        if self.market == "jp":
            self.btn_start.configure(state="disabled")
            self.status_var.set("日股暂不支持 5 分钟线（Yahoo 只提供最近 60 天）。")

    def start(self) -> None:
        if self.busy or self.market == "jp":
            return
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("无法写入", str(exc), parent=self)
            return
        days = int(self.days_var.get().split()[0])
        base = self.meta.get("base") or infer_base_quote(self.inst.name)[0]
        self.busy = True
        self.btn_start.configure(state="disabled")
        self.progress.start(12)
        self.status_var.set(f"正在获取 {base} 近 {days} 天的 5 分钟线，请稍候...")
        threading.Thread(target=self._worker, args=(days,), daemon=True).start()

    def _worker(self, days: int) -> None:
        try:
            base = self.meta.get("base") or infer_base_quote(self.inst.name)[0]
            res = fetch_klines(
                base, "5m", days=days,
                proxy=self.app.cfg.get("proxy", ""),
            )
            info = self.app.manager.write_5m(  # type: ignore[union-attr]
                self.code, res.bars, res.provider, res.pair, days
            )
            self.after(0, lambda: self._done(res, info))
        except Exception as exc:
            self.after(0, lambda e=exc: self._error(e))

    def _done(self, res, info: dict) -> None:
        self.busy = False
        self.progress.stop()
        self.app.refresh()
        messagebox.showinfo(
            "5分钟线写入完成",
            f"代码：{self.code} {self.inst.name}" + chr(10)
            + f"数据源：{res.provider} {res.pair}" + chr(10)
            + f"K线：{info['bars']:,} 根" + chr(10)
            + f"区间：{info['first']} ~ {info['last']}" + chr(10) + chr(10)
            + f"打开通达信，输入 {self.code}，5 分钟直接看；"
            + "30/60 分钟请用“右键 → 周期 → 多分钟”。",
            parent=self.app,
        )
        self.destroy()

    def _error(self, exc: Exception) -> None:
        self.busy = False
        self.progress.stop()
        self.btn_start.configure(state="normal")
        self.status_var.set("")
        messagebox.showerror("写入失败", str(exc), parent=self)


class RescaleDialog(tk.Toplevel):
    def __init__(self, app: App, code: str):
        super().__init__(app)
        self.app = app
        self.code = code
        self.title("低价币放大")
        self.geometry("660x420")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()

        instruments = {i.code: i for i in app.manager.read_instruments()}  # type: ignore[union-attr]
        if code not in instruments:
            messagebox.showerror("错误", f"没有找到品种 {code}", parent=self)
            self.destroy()
            return
        self.inst = instruments[code]
        self.meta = app.manager.load_meta().get(code, {})  # type: ignore[union-attr]
        self.old_scale = self.inst.scale
        if not self.inst.day_path.exists() or self.inst.day_path.stat().st_size % 32 != 0:
            messagebox.showerror("错误", f"日线文件异常：{self.inst.day_path}", parent=self)
            self.destroy()
            return
        raw = self.inst.day_path.read_bytes()
        date, o, h, l, c, amt, vol, res = struct.unpack("<IiiiifII", raw[-32:])
        self.last_date = date
        self.scaled_close = c / 100
        self.raw_close = self.scaled_close / (self.old_scale or 1.0)
        self.auto_scale = 1.0
        if 0 < self.raw_close < 0.01:
            self.auto_scale = 10.0 ** max(0, math.ceil(-math.log10(self.raw_close)))
        self._build()

    def _build(self) -> None:
        frm = ttk.Frame(self, padding=(16, 14))
        frm.pack(fill="both", expand=True)
        nl = chr(10)
        ttk.Label(
            frm,
            text=(
                "低价币在通达信里会显示成 0.00。这里把价格整体乘一个 10 的幂，"
                "K线形状和指标不变；成交量不变，成交额同步放大。" + nl
                + "真实价格 = 通达信显示价格 ÷ 放大倍数。"
            ),
            wraplength=620,
            justify="left",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        info = (
            f"代码：{self.inst.code}    简称：{self.inst.name}" + nl
            + f"当前放大：{format_scale(self.old_scale)}" + nl
            + f"通达信当前显示：{self.scaled_close:.8g}" + nl
            + f"真实最新价：{self.raw_close:.8g}"
        )
        ttk.Label(frm, text=info, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )

        ttk.Label(frm, text="放大倍数").grid(row=2, column=0, sticky="w", pady=6)
        self.scale_var = tk.StringVar(value="自动")
        combo = ttk.Combobox(
            frm, textvariable=self.scale_var, values=SCALE_CHOICES,
            width=20, state="readonly",
        )
        combo.grid(row=2, column=1, sticky="w", pady=6)

        self.preview_var = tk.StringVar()
        ttk.Label(
            frm, textvariable=self.preview_var, justify="left", foreground="#374151"
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 4))

        ttk.Label(
            frm,
            text="选更小的倍数会缩小显示价格；最低价不能低于 0.005，否则 K 线会被压平。",
            foreground="#6b7280",
            wraplength=620,
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 10))

        bar = ttk.Frame(frm)
        bar.grid(row=5, column=0, columnspan=2, sticky="we", pady=(6, 0))
        ttk.Button(bar, text="应用", command=self.apply).pack(side="left")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="left", padx=8)

        self.scale_var.trace_add("write", lambda *a: self._update_preview())
        self._update_preview()

    def _new_scale(self) -> float:
        return scale_from_text(self.scale_var.get(), self.auto_scale)

    def _update_preview(self) -> None:
        scale = self._new_scale()
        new_name = make_scaled_name(strip_scale_suffix(self.inst.name), scale)
        display = self.raw_close * scale
        nl = chr(10)
        self.preview_var.set(
            nl.join([
                f"改为：{format_scale(scale)}",
                f"通达信显示最新价：{display:.8g}",
                f"名称将改为：{new_name}",
            ])
        )

    def apply(self) -> None:
        scale = self._new_scale()
        if abs(scale - self.old_scale) < 1e-9:
            messagebox.showinfo("提示", "放大倍数没有变化。", parent=self)
            return
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("无法修改", str(exc), parent=self)
            return
        new_name = make_scaled_name(strip_scale_suffix(self.inst.name), scale)
        if not messagebox.askyesno(
            "确认修改",
            f"把 {self.code} {self.inst.name} 从 {format_scale(self.old_scale)} "
            f"改为 {format_scale(scale)}？" + chr(10) + chr(10)
            + f"名称会改为 {new_name}，日线会重写（先自动备份）。",
            parent=self,
        ):
            return
        try:
            inst = self.app.manager.rescale_instrument(self.code, scale)  # type: ignore[union-attr]
            self.app.manager.log(f"rescale {self.code} {self.old_scale} -> {scale}")  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("修改失败", str(exc), parent=self)
            return
        self.app.refresh()
        messagebox.showinfo(
            "完成",
            f"代码：{inst.code}" + chr(10)
            + f"简称：{inst.name}" + chr(10)
            + f"当前放大：{format_scale(scale)}" + chr(10)
            + f"真实价格 = 显示价格 ÷ {scale:g}。",
            parent=self,
        )
        self.destroy()


class RestoreDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("还原备份")
        self.geometry("820x480")
        self.transient(app)
        self.grab_set()
        self._build()

    def _build(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        ttk.Label(
            top,
            text="选择一个备份还原。还原会恢复到备份时的品种集合，之后新增的品种会被移除（还原前会自动再备份一次）。",
            foreground="#374151",
        ).pack(side="left")

        box = ttk.Frame(self, padding=(12, 4, 12, 4))
        box.pack(fill="both", expand=True)
        columns = ("time", "action", "codes", "files")
        self.tree = ttk.Treeview(box, columns=columns, show="headings", selectmode="browse")
        for col, text, width in (
            ("time", "时间", 170),
            ("action", "操作", 260),
            ("codes", "品种代码", 220),
            ("files", "文件数", 80),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="center" if col != "action" else "w")
        vsb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        bar = ttk.Frame(self, padding=(12, 6, 12, 12))
        bar.pack(fill="x")
        ttk.Button(bar, text="还原", command=self.restore).pack(side="left")
        ttk.Button(bar, text="打开备份目录", command=self.open_dir).pack(side="left", padx=8)
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right")

        self.items = self.app.manager.list_backups()  # type: ignore[union-attr]
        for b in self.items:
            codes = ", ".join(b["codes"])
            action = b["action"] or "(手动备份)"
            self.tree.insert("", "end", iid=str(b["path"]), values=(b["time"], action, codes, len(b["files"])))
        if self.items:
            self.tree.selection_set(str(self.items[0]["path"]))

    def open_dir(self) -> None:
        os.startfile(str(self.app.manager.backup_root))  # type: ignore[union-attr, attr-defined]

    def restore(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选择一个备份。", parent=self)
            return
        path = Path(sel[0])
        if not messagebox.askyesno(
            "确认还原",
            f"将恢复到：\n{path.name}\n\n之后新增的品种会被移除。是否继续？",
            parent=self,
        ):
            return
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
            count = self.app.manager.restore_backup(path)  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("还原失败", str(exc), parent=self)
            return
        self.app.refresh()
        messagebox.showinfo("还原完成", f"已还原 {count} 个日线文件。", parent=self)
        self.destroy()


def main() -> None:
    app = App()
    if not app.cfg.get("tdx_root"):
        messagebox.showwarning(
            "未找到通达信",
            "没有自动找到通达信安装目录。\n请在顶部选择包含 TdxW.exe 的文件夹，然后点“应用”。",
            parent=app,
        )
    app.mainloop()


if __name__ == "__main__":
    main()
