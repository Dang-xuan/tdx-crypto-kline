from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Iterable

from models import Bar, Instrument


class TdxError(Exception):
    pass


EXT_PREFIX = "397"
RECORD_SIZE = 320
DAY_SIZE = 32
LC5_SIZE = 32
NAME_OFFSET = 7
NAME_MAX = 8
DATE_FORMAT_OFFSET = 0x10
PRECISION_OFFSET = 0x12
VOL_RATIO_OFFSET = 0x14
FIELD_MAP_OFFSET = 0x18
PATH_OFFSET = 0x40
PATH_MAX = 0x100 - PATH_OFFSET
DATE_FORMAT_YYYYMMDD = 6

# 从通达信“外部品种”实际生成的文件中提取的 320 字节模板：
# 日期格式 YYYYMMDD、Tab 分隔、字段 1~7 = 日期/开/高/低/收/量/额、精度 2 位。
TEMPLATE_RECORD = bytes.fromhex("33393730303100584d52555344000000060002000000000001000200030004000500060007000000000000000000000000000000000000000000000000030000453a5c63727970746f5f7464785c7464785f696d706f72745c584d525553442e7478740000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000")
assert len(TEMPLATE_RECORD) == RECORD_SIZE


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _fmt_date(value: int) -> str:
    s = str(value)
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def infer_base_quote(name: str) -> tuple[str, str]:
    n = name.strip().upper()
    if n.endswith("USDT"):
        return n[:-4], "USDT"
    if n.endswith("USD"):
        return n[:-3], "USD"
    return n, "AUTO"


def parse_scale_suffix(name: str) -> float:
    """从 SHIBx1M 这样的名称里解析放大倍数。"""
    m = re.search(r"x(\d+)([KMBT])?$", name or "", re.I)
    if not m:
        return 1.0
    num = int(m.group(1))
    unit = (m.group(2) or "").upper()
    mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(unit, 1.0)
    value = num * mult
    return value if value >= 1 else 1.0


def format_scale(scale: float) -> str:
    if not scale or scale <= 1:
        return "×1"
    return "×" + f"{scale:,.0f}"


def scale_suffix(scale: float) -> str:
    if not scale or scale <= 1:
        return ""
    for unit, value in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if scale >= value and abs(scale / value - round(scale / value)) < 1e-9:
            return f"x{int(round(scale / value))}{unit}"
    return f"x{int(round(scale))}"


def strip_scale_suffix(name: str) -> str:
    return re.sub(r"x\d+([KMBT])?$", "", name or "", flags=re.I).strip()


def make_scaled_name(base: str, scale: float) -> str:
    base = strip_scale_suffix(base) or "COIN"
    suffix = scale_suffix(scale)
    if not suffix:
        return base[:NAME_MAX]
    keep = max(1, NAME_MAX - len(suffix))
    return (base[:keep] + suffix)[:NAME_MAX]


def scale_bars(bars: list[Bar], scale: float) -> list[Bar]:
    if not scale or abs(scale - 1.0) < 1e-12:
        return bars
    return [
        Bar(
            date=b.date,
            open=b.open * scale,
            high=b.high * scale,
            low=b.low * scale,
            close=b.close * scale,
            volume=b.volume,
            amount=b.amount * scale,
            ts=b.ts,
        )
        for b in bars
    ]


def suggest_scale(bars: list[Bar], target: float = 1.0) -> float:
    """低价币自动选一个 10 的幂，把最新价抬到 target 附近。"""
    if not bars:
        return 1.0
    last = bars[-1].close
    if last <= 0 or last >= 0.01:
        return 1.0
    n = max(0, math.ceil(math.log10(target / last)))
    scale = 10.0 ** n
    max_high = max(b.high for b in bars)
    limit = 2147483647 / 100  # 日线价格 int32 × 100
    while scale > 1 and max_high * scale >= limit:
        scale /= 10
    return scale


class TdxExternalManager:
    def __init__(self, tdx_root: str | Path, data_root: str | Path, keep_backups: int = 30):
        self.tdx_root = Path(tdx_root)
        self.data_root = Path(data_root)
        self.keep_backups = max(1, int(keep_backups))
        self.lc_dir = self.tdx_root / "T0002" / "lc"
        self.ext_file = self.lc_dir / "lcext.lei"
        self.idx_file = self.lc_dir / "lcidx.lii"
        self.day_dir = self.tdx_root / "vipdoc" / "sz" / "lday"
        self.fz_dir = self.tdx_root / "vipdoc" / "sz" / "fzline"
        self.txt_dir = self.data_root / "tdx_import"
        self.backup_root = self.data_root / "backup"
        self.log_dir = self.data_root / "logs"
        self.meta_file = self.data_root / "instruments.json"
        for d in (self.txt_dir, self.backup_root, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ---------- 校验 ----------

    def validate(self) -> None:
        if not (self.tdx_root / "TdxW.exe").exists():
            raise TdxError(f"没有在 {self.tdx_root} 找到 TdxW.exe，请选择通达信安装目录。")
        if not self.lc_dir.exists():
            raise TdxError(f"没有找到 {self.lc_dir}，请确认这是通达信安装目录。")
        if not self.day_dir.exists():
            raise TdxError(f"没有找到 {self.day_dir}，请确认通达信已安装并至少运行过一次。")

    def tdx_running(self) -> bool:
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq TdxW.exe"],
                capture_output=True,
                text=True,
                errors="ignore",
                timeout=8,
            ).stdout or ""
        except Exception:
            return False
        return "TdxW.exe" in out

    def ensure_closed(self) -> None:
        if self.tdx_running():
            raise TdxError(
                "检测到通达信正在运行。\n"
                "请先关闭通达信主窗口，再执行添加、更新、删除或还原。\n"
                "（通达信退出时可能会重写 lcext.lei，运行中修改会被覆盖。）"
            )

    # ---------- 读取 ----------

    def read_instruments(self) -> list[Instrument]:
        if not self.ext_file.exists():
            return []
        raw = self.ext_file.read_bytes()
        if len(raw) % RECORD_SIZE != 0:
            raise TdxError(
                f"lcext.lei 大小异常：{len(raw)} 字节，不是 {RECORD_SIZE} 的整数倍。"
                "为避免破坏数据，已停止操作。"
            )
        result: list[Instrument] = []
        meta = self.load_meta()
        for offset in range(0, len(raw), RECORD_SIZE):
            rec = raw[offset : offset + RECORD_SIZE]
            code = rec[0:6].decode("ascii", errors="ignore").strip("\x00 ")
            if not code:
                continue
            name_bytes = rec[NAME_OFFSET : NAME_OFFSET + NAME_MAX].split(b"\x00")[0]
            name = name_bytes.decode("gbk", errors="replace").strip()
            precision = struct.unpack_from("<H", rec, PRECISION_OFFSET)[0]
            txt_path = rec[PATH_OFFSET : PATH_OFFSET + PATH_MAX].split(b"\x00")[0].decode(
                "gbk", errors="replace"
            )
            day_path = self.day_dir / f"sz{code}.day"
            bars, first_date, last_date, size = self._day_edges(day_path)
            info = meta.get(code, {})
            scale = float(info.get("scale") or parse_scale_suffix(name) or 1.0)
            result.append(
                Instrument(
                    code=code,
                    name=name,
                    precision=precision,
                    txt_path=txt_path,
                    day_path=day_path,
                    bars=bars,
                    first_date=first_date,
                    last_date=last_date,
                    size=size,
                    scale=scale,
                )
            )
        return sorted(result, key=lambda x: x.code)

    def _day_edges(self, path: Path) -> tuple[int, str, str, int]:
        if not path.exists():
            return 0, "", "", 0
        size = path.stat().st_size
        if size < DAY_SIZE or size % DAY_SIZE != 0:
            return size // DAY_SIZE, "", "", size
        with open(path, "rb") as f:
            first = struct.unpack("<I", f.read(4))[0]
            f.seek(-DAY_SIZE, os.SEEK_END)
            last = struct.unpack("<I", f.read(4))[0]
        return size // DAY_SIZE, _fmt_date(first), _fmt_date(last), size

    def _template(self) -> bytes:
        if self.ext_file.exists() and self.ext_file.stat().st_size >= RECORD_SIZE:
            return self.ext_file.read_bytes()[:RECORD_SIZE]
        return TEMPLATE_RECORD

    # ---------- 写入 ----------

    def next_code(self) -> str:
        used = {i.code for i in self.read_instruments()}
        for n in range(1, 1000):
            code = f"{EXT_PREFIX}{n:03d}"
            if code not in used:
                return code
        raise TdxError("397001~397999 已用完，无法再添加新品种。")

    def validate_bars(self, bars: list[Bar]) -> None:
        if len(bars) < 30:
            raise TdxError(f"只拿到 {len(bars)} 根日线，数据太少，已停止。")
        lows = [b.low for b in bars]
        highs = [b.high for b in bars]
        if min(lows) < 0.005:
            raise TdxError(
                "放大后价格仍低于 0.005，通达信日线按 0.01 精度存储，"
                "K 线会被压成一条直线。请增大放大倍数（低价币放大）。"
            )
        if max(highs) >= 21_000_000:
            raise TdxError("该币价格超过 2100 万，超出通达信日线整数范围，暂不支持。")

    def build_record(self, code: str, name: str, txt_path: str, precision: int = 2) -> bytes:
        code = code.strip()
        name = name.strip()
        if not re.fullmatch(r"\d{6}", code):
            raise TdxError(f"品种代码必须是 6 位数字：{code}")
        if not name or len(name) > NAME_MAX or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise TdxError(f"品种简称必须是 1~{NAME_MAX} 个英文/数字/点/下划线字符：{name}")
        if precision not in (0, 1, 2, 3):
            raise TdxError(f"精度不合法：{precision}")

        rec = bytearray(self._template())
        rec[0:6] = b"\x00" * 6
        rec[0:6] = code.encode("ascii")
        rec[6] = 0
        rec[NAME_OFFSET : NAME_OFFSET + NAME_MAX] = b"\x00" * NAME_MAX
        nb = name.encode("ascii")
        rec[NAME_OFFSET : NAME_OFFSET + len(nb)] = nb
        struct.pack_into("<H", rec, DATE_FORMAT_OFFSET, DATE_FORMAT_YYYYMMDD)
        struct.pack_into("<H", rec, PRECISION_OFFSET, precision)
        struct.pack_into("<H", rec, VOL_RATIO_OFFSET, 0)
        for i in range(7):
            struct.pack_into("<H", rec, FIELD_MAP_OFFSET + i * 2, i + 1)
        for i in range(7, 10):
            struct.pack_into("<H", rec, FIELD_MAP_OFFSET + i * 2, 0)
        rec[0x3D] = 3  # Tab 分隔符（与已验证的通达信记录一致）
        rec[PATH_OFFSET:0x100] = b"\x00" * PATH_MAX
        pb = txt_path.encode("gbk", errors="replace")[:PATH_MAX]
        rec[PATH_OFFSET : PATH_OFFSET + len(pb)] = pb
        return bytes(rec)

    def add_instrument(
        self,
        name: str,
        bars: list[Bar],
        base: str,
        quote: str,
        provider: str,
        pair: str,
        scale: float = 1.0,
        market: str = "crypto",
    ) -> Instrument:
        self.validate()
        self.ensure_closed()
        name = name.strip().upper()
        if not name or len(name) > NAME_MAX or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise TdxError(f"品种简称不合法：{name}（最多 {NAME_MAX} 个英文字符）")
        existing = self.read_instruments()
        if any(i.name.upper() == name for i in existing):
            raise TdxError(f"已存在同名品种 {name}，请直接用“更新选中”。")
        scale = float(scale or 1.0)
        if scale <= 0:
            raise TdxError(f"放大倍数不合法：{scale}")
        scaled_bars = scale_bars(bars, scale)
        self.validate_bars(scaled_bars)
        code = self.next_code()
        self.backup(f"add_{code}_{name}")

        txt_path = self.txt_dir / f"{name}.txt"
        self.write_txt(txt_path, scaled_bars)
        day_path = self.day_dir / f"sz{code}.day"
        self.write_day(day_path, scaled_bars)

        raw = self.ext_file.read_bytes() if self.ext_file.exists() else b""
        rec = self.build_record(code, name, str(txt_path), precision=2)
        _atomic_write(self.ext_file, raw + rec)
        self.update_meta(
            code,
            {
                "name": name,
                "base": base,
                "quote": quote,
                "provider": provider,
                "pair": pair,
                "scale": scale,
                "market": market,
                "updated": dt.datetime.now().isoformat(timespec="seconds"),
            },
        )
        return next(i for i in self.read_instruments() if i.code == code)

    def update_instrument(self, code: str, bars: list[Bar]) -> Instrument:
        self.validate()
        self.ensure_closed()
        instruments = {i.code: i for i in self.read_instruments()}
        if code not in instruments:
            raise TdxError(f"没有找到品种 {code}")
        inst = instruments[code]
        meta = self.load_meta()
        info = meta.get(code, {})
        scale = float(info.get("scale") or parse_scale_suffix(inst.name) or 1.0)
        scaled_bars = scale_bars(bars, scale)
        self.validate_bars(scaled_bars)
        self.backup(f"update_{code}_{inst.name}")

        day_path = self.day_dir / f"sz{code}.day"
        self.write_day(day_path, scaled_bars)
        txt_path = self.txt_dir / f"{inst.name}.txt"
        self.write_txt(txt_path, scaled_bars)
        self.rewrite_record_path(code, str(txt_path))
        info["name"] = inst.name
        info["scale"] = scale
        info["updated"] = dt.datetime.now().isoformat(timespec="seconds")
        meta[code] = info
        self.save_meta(meta)
        return next(i for i in self.read_instruments() if i.code == code)

    def rescale_instrument(self, code: str, new_scale: float, new_name: str = "") -> Instrument:
        """按 old_scale -> new_scale 重写日线，不重新拉行情。"""
        self.validate()
        self.ensure_closed()
        instruments = {i.code: i for i in self.read_instruments()}
        if code not in instruments:
            raise TdxError(f"没有找到品种 {code}")
        inst = instruments[code]
        meta = self.load_meta()
        info = meta.get(code, {})
        old_scale = float(info.get("scale") or parse_scale_suffix(inst.name) or 1.0)
        new_scale = float(new_scale or 1.0)
        if new_scale <= 0:
            raise TdxError(f"放大倍数不合法：{new_scale}")
        if abs(new_scale - old_scale) < 1e-12:
            return inst

        new_name = (new_name or make_scaled_name(strip_scale_suffix(inst.name), new_scale)).strip().upper()
        if not new_name or len(new_name) > NAME_MAX or not re.fullmatch(r"[A-Za-z0-9._-]+", new_name):
            raise TdxError(f"品种简称不合法：{new_name}（最多 {NAME_MAX} 个英文字符）")

        if not inst.day_path.exists():
            raise TdxError(f"日线文件不存在：{inst.day_path}")
        raw = inst.day_path.read_bytes()
        if len(raw) % DAY_SIZE != 0:
            raise TdxError(f"日线文件大小异常：{len(raw)} 字节")
        ratio = new_scale / old_scale
        chunks: list[bytes] = []
        min_price = 10**18
        for off in range(0, len(raw), DAY_SIZE):
            date, o, h, l, c, amt, vol, res = struct.unpack("<IiiiifII", raw[off : off + DAY_SIZE])
            vals = [int(round(v * ratio)) for v in (o, h, l, c)]
            if any(v < -2**31 or v > 2**31 - 1 for v in vals):
                raise TdxError("放大后价格超出通达信日线整数范围，请减小倍数。")
            min_price = min(min_price, min(vals) / 100)
            chunks.append(struct.pack("<IiiiifII", date, vals[0], vals[1], vals[2], vals[3], float(amt * ratio), vol, res))
        if min_price < 0.005:
            raise TdxError("放大倍数太小，最低价仍低于 0.005，K 线会被压平。请选更大的倍数。")
        self.backup(f"rescale_{code}_{inst.name}")
        _atomic_write(inst.day_path, b"".join(chunks))
        lc5 = self.lc5_path(code)
        if lc5.exists() and lc5.stat().st_size % LC5_SIZE == 0:
            raw5 = lc5.read_bytes()
            chunks5 = []
            for off in range(0, len(raw5), LC5_SIZE):
                dcode, minute, o5, h5, l5, c5, amt5, vol5, res5 = struct.unpack(
                    "<HHfffffII", raw5[off : off + LC5_SIZE]
                )
                chunks5.append(
                    struct.pack(
                        "<HHfffffII", dcode, minute,
                        o5 * ratio, h5 * ratio, l5 * ratio, c5 * ratio,
                        amt5 * ratio, vol5, res5,
                    )
                )
            _atomic_write(lc5, b"".join(chunks5))
        self.rewrite_record_name(code, new_name)
        new_txt = self.txt_dir / f"{new_name}.txt"
        self.write_txt_from_day(new_txt, inst.day_path)
        self.rewrite_record_path(code, str(new_txt))
        info.update({
            "name": new_name,
            "scale": new_scale,
            "updated": dt.datetime.now().isoformat(timespec="seconds"),
        })
        meta[code] = info
        self.save_meta(meta)
        return next(i for i in self.read_instruments() if i.code == code)

    def rewrite_record_name(self, code: str, new_name: str) -> None:
        new_name = new_name.strip().upper()
        if not new_name or len(new_name) > NAME_MAX or not re.fullmatch(r"[A-Za-z0-9._-]+", new_name):
            raise TdxError(f"品种简称不合法：{new_name}（最多 {NAME_MAX} 个英文字符）")
        if not self.ext_file.exists():
            return
        raw = self.ext_file.read_bytes()
        chunks = [bytearray(raw[i : i + RECORD_SIZE]) for i in range(0, len(raw), RECORD_SIZE)]
        changed = False
        for rec in chunks:
            if rec[0:6].decode("ascii", errors="ignore").strip(chr(0)).strip() == code:
                rec[NAME_OFFSET : NAME_OFFSET + NAME_MAX] = bytes(NAME_MAX)
                nb = new_name.encode("ascii")
                rec[NAME_OFFSET : NAME_OFFSET + len(nb)] = nb
                changed = True
                break
        if changed:
            _atomic_write(self.ext_file, b"".join(bytes(r) for r in chunks))

    def write_txt_from_day(self, path: Path, day_path: Path) -> None:
        raw = day_path.read_bytes()
        if len(raw) % DAY_SIZE != 0:
            raise TdxError(f"日线文件大小异常：{len(raw)} 字节")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tab = chr(9)
        nl = chr(10)
        with open(tmp, "w", encoding="ascii", newline=nl) as f:
            for off in range(0, len(raw), DAY_SIZE):
                date, o, h, l, c, amt, vol, res = struct.unpack(
                    "<IiiiifII", raw[off : off + DAY_SIZE]
                )
                f.write(
                    str(date) + tab + f"{o/100:.8f}" + tab + f"{h/100:.8f}" + tab
                    + f"{l/100:.8f}" + tab + f"{c/100:.8f}" + tab
                    + f"{vol:.8f}" + tab + f"{amt:.2f}" + nl
                )
        os.replace(tmp, path)

    def delete_instrument(self, code: str) -> None:
        self.validate()
        self.ensure_closed()
        instruments = {i.code: i for i in self.read_instruments()}
        if code not in instruments:
            raise TdxError(f"没有找到品种 {code}")
        inst = instruments[code]
        self.backup(f"delete_{code}_{inst.name}")

        raw = self.ext_file.read_bytes() if self.ext_file.exists() else b""
        chunks = [raw[i : i + RECORD_SIZE] for i in range(0, len(raw), RECORD_SIZE)]
        kept = [
            rec
            for rec in chunks
            if rec[0:6].decode("ascii", errors="ignore").strip("\x00 ") != code
        ]
        _atomic_write(self.ext_file, b"".join(kept))
        if inst.day_path.exists():
            inst.day_path.unlink()
        lc5 = self.lc5_path(code)
        if lc5.exists():
            lc5.unlink()
        meta = self.load_meta()
        meta.pop(code, None)
        self.save_meta(meta)

    def rewrite_record_path(self, code: str, new_path: str) -> None:
        if not self.ext_file.exists():
            return
        raw = self.ext_file.read_bytes()
        chunks = [bytearray(raw[i : i + RECORD_SIZE]) for i in range(0, len(raw), RECORD_SIZE)]
        changed = False
        for rec in chunks:
            if rec[0:6].decode("ascii", errors="ignore").strip("\x00 ") == code:
                rec[PATH_OFFSET:0x100] = b"\x00" * PATH_MAX
                pb = new_path.encode("gbk", errors="replace")[:PATH_MAX]
                rec[PATH_OFFSET : PATH_OFFSET + len(pb)] = pb
                changed = True
                break
        if changed:
            _atomic_write(self.ext_file, b"".join(bytes(r) for r in chunks))

    def write_day(self, path: Path, bars: list[Bar]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as f:
            for bar in sorted(bars, key=lambda b: b.date):
                date = int(bar.date.strftime("%Y%m%d"))
                vals = [
                    int(round(bar.open * 100)),
                    int(round(bar.high * 100)),
                    int(round(bar.low * 100)),
                    int(round(bar.close * 100)),
                ]
                if any(v < -2**31 or v > 2**31 - 1 for v in vals):
                    raise TdxError("价格超出通达信日线整数范围。")
                volume = int(max(0, min(round(bar.volume), 0xFFFFFFFF)))
                amount = float(bar.amount if bar.amount > 0 else bar.volume * bar.close)
                f.write(struct.pack("<IiiiifII", date, vals[0], vals[1], vals[2], vals[3], amount, volume, 0))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    # ---------- 5 分钟线 ----------

    def lc5_path(self, code: str) -> Path:
        return self.fz_dir / f"sz{code}.lc5"

    @staticmethod
    def _lc5_stamp(rec: bytes) -> str:
        d, t = struct.unpack_from("<HH", rec)
        year = d // 2048 + 2004
        month = (d % 2048) // 100
        day = (d % 2048) % 100
        return f"{year:04d}-{month:02d}-{day:02d} {t // 60:02d}:{t % 60:02d}"

    def lc5_info(self, code: str) -> dict:
        path = self.lc5_path(code)
        if not path.exists():
            return {"bars": 0, "first": "", "last": "", "size": 0}
        size = path.stat().st_size
        if size < LC5_SIZE or size % LC5_SIZE:
            return {"bars": size // LC5_SIZE, "first": "", "last": "", "size": size}
        with open(path, "rb") as f:
            first = self._lc5_stamp(f.read(LC5_SIZE))
            f.seek(-LC5_SIZE, os.SEEK_END)
            last = self._lc5_stamp(f.read(LC5_SIZE))
        return {"bars": size // LC5_SIZE, "first": first, "last": last, "size": size}

    def write_lc5(self, path: Path, bars: list[Bar]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as f:
            for bar in sorted(
                bars, key=lambda b: b.ts or dt.datetime.combine(b.date, dt.time())
            ):
                ts = bar.ts or dt.datetime.combine(bar.date, dt.time())
                if ts.year < 2004:
                    raise TdxError("5分钟线日期早于 2004 年，通达信不支持。")
                date_code = (ts.year - 2004) * 2048 + ts.month * 100 + ts.day
                minute = ts.hour * 60 + ts.minute
                volume = int(max(0, min(round(bar.volume), 0xFFFFFFFF)))
                amount = float(bar.amount if bar.amount > 0 else bar.volume * bar.close)
                f.write(
                    struct.pack(
                        "<HHfffffII", date_code, minute,
                        float(bar.open), float(bar.high), float(bar.low), float(bar.close),
                        amount, volume, 0,
                    )
                )
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def write_5m(
        self, code: str, bars: list[Bar], provider: str = "", pair: str = "", days: int = 0
    ) -> dict:
        self.validate()
        self.ensure_closed()
        instruments = {i.code: i for i in self.read_instruments()}
        if code not in instruments:
            raise TdxError(f"没有找到品种 {code}")
        inst = instruments[code]
        if not bars:
            raise TdxError("5分钟数据为空。")
        meta = self.load_meta()
        info = meta.get(code, {})
        scale = float(info.get("scale") or parse_scale_suffix(inst.name) or 1.0)
        self.backup(f"m5_{code}_{inst.name}")
        self.write_lc5(self.lc5_path(code), scale_bars(bars, scale))
        info.update({
            "m5_updated": dt.datetime.now().isoformat(timespec="seconds"),
            "m5_provider": provider,
            "m5_pair": pair,
            "m5_days": days,
            "m5_bars": len(bars),
        })
        meta[code] = info
        self.save_meta(meta)
        return self.lc5_info(code)

    def write_txt(self, path: Path, bars: list[Bar]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="ascii", newline="\n") as f:
            for bar in sorted(bars, key=lambda b: b.date):
                f.write(
                    f"{bar.date:%Y%m%d}\t{bar.open:.8f}\t{bar.high:.8f}\t"
                    f"{bar.low:.8f}\t{bar.close:.8f}\t{bar.volume:.8f}\t{bar.amount:.2f}\n"
                )
        os.replace(tmp, path)

    # ---------- 备份 / 还原 ----------

    def backup(self, action: str) -> Path:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", action)[:60]
        dest = self.backup_root / f"{stamp}_{safe}"
        dest.mkdir(parents=True, exist_ok=True)
        if self.ext_file.exists():
            shutil.copy2(self.ext_file, dest / "lcext.lei")
        if self.idx_file.exists():
            shutil.copy2(self.idx_file, dest / "lcidx.lii")
        codes = []
        for p in sorted(self.day_dir.glob("sz397*.day")):
            shutil.copy2(p, dest / p.name)
            codes.append(p.stem.replace("sz", ""))
        fz_dir = getattr(self, "fz_dir", None)
        m5_codes = []
        if fz_dir and fz_dir.exists():
            for p in sorted(fz_dir.glob("sz397*.lc5")):
                shutil.copy2(p, dest / p.name)
                m5_codes.append(p.stem.replace("sz", ""))
        meta = {
            "time": dt.datetime.now().isoformat(timespec="seconds"),
            "action": action,
            "tdx_root": str(self.tdx_root),
            "codes": codes,
            "m5_codes": m5_codes,
        }
        (dest / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.prune_backups()
        return dest

    def prune_backups(self) -> None:
        dirs = sorted(
            [p for p in self.backup_root.iterdir() if p.is_dir()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in dirs[self.keep_backups :]:
            shutil.rmtree(old, ignore_errors=True)

    def list_backups(self) -> list[dict]:
        result = []
        if not self.backup_root.exists():
            return result
        for p in self.backup_root.iterdir():
            if not p.is_dir():
                continue
            meta = {}
            mf = p / "meta.json"
            if mf.exists():
                try:
                    meta = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            when = meta.get("time") or dt.datetime.fromtimestamp(
                p.stat().st_mtime
            ).isoformat(timespec="seconds")
            files = sorted(x.name for x in p.glob("sz397*.*"))
            result.append(
                {
                    "path": p,
                    "time": when,
                    "action": meta.get("action", ""),
                    "codes": meta.get("codes", []),
                    "files": files,
                }
            )
        result.sort(key=lambda x: x["time"], reverse=True)
        return result

    def restore_backup(self, backup_dir: str | Path) -> int:
        self.validate()
        self.ensure_closed()
        backup_dir = Path(backup_dir)
        if not backup_dir.is_dir():
            raise TdxError(f"备份目录不存在：{backup_dir}")
        self.backup("before_restore")
        for p in self.day_dir.glob("sz397*.day"):
            p.unlink()
        count = 0
        for p in backup_dir.glob("sz397*.day"):
            shutil.copy2(p, self.day_dir / p.name)
            count += 1
        fz_dir = getattr(self, "fz_dir", None)
        if fz_dir:
            fz_dir.mkdir(parents=True, exist_ok=True)
            for p in fz_dir.glob("sz397*.lc5"):
                p.unlink()
            for p in backup_dir.glob("sz397*.lc5"):
                shutil.copy2(p, fz_dir / p.name)
        src_ext = backup_dir / "lcext.lei"
        if src_ext.exists():
            _atomic_write(self.ext_file, src_ext.read_bytes())
        else:
            _atomic_write(self.ext_file, b"")
        src_idx = backup_dir / "lcidx.lii"
        if src_idx.exists():
            _atomic_write(self.idx_file, src_idx.read_bytes())
        return count

    # ---------- 元数据 ----------

    def load_meta(self) -> dict:
        if not self.meta_file.exists():
            return {}
        try:
            return json.loads(self.meta_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_meta(self, meta: dict) -> None:
        _atomic_write(
            self.meta_file,
            json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    def update_meta(self, code: str, info: dict) -> None:
        meta = self.load_meta()
        meta[code] = info
        self.save_meta(meta)

    # ---------- 日志 ----------

    def log(self, message: str) -> None:
        line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {message}\n"
        with open(self.log_dir / "app.log", "a", encoding="utf-8") as f:
            f.write(line)
