# 构建说明

## 1. 源码运行（Win10/11）

需要 Python 3.10+，Tkinter 已包含在官方 Python 安装包里。

```bat
python -m pip install certifi
python app.py
```

`certifi` 是可选的，但建议安装：它能让 HTTPS 根证书不依赖系统证书库。

## 2. 构建 Win7 兼容 exe

Win7 只能用 Python 3.8（最后一个官方支持 Win7 的版本），并且建议用 **32 位**，这样一个 exe 可以同时跑 Win7 32/64 位。

### 2.1 安装 Python 3.8.10 32 位

从 python.org 下载 `python-3.8.10.exe`（32 位安装包），安装时勾选：

- `pip`
- `tcl/tk and IDLE`

不需要加入系统 PATH，避免和 3.11 冲突。

### 2.2 安装依赖

在 Python 3.8 环境里：

```bat
python -m pip install --upgrade pip
python -m pip install pyinstaller==5.13.2 certifi
```

如果 pip 受系统代理影响报 `check_hostname requires server_hostname`，可以临时禁用代理：

```bat
set NO_PROXY=*
python -m pip install --proxy "" pyinstaller==5.13.2 certifi
```

### 2.3 构建

在本目录执行：

```bat
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "通达信加密行情工具" ^
  --icon app.ico ^
  --hidden-import certifi ^
  --collect-data certifi ^
  app.py
```

输出在 `dist\通达信加密行情工具.exe`。

### 2.4 Win7 依赖

- Win7 需要 **SP1**
- 如果提示 `api-ms-win-crt-*.dll` 缺失，安装 **KB2999226** 或 VC++ 2015-2019 运行库
- 如果 HTTPS 拉行情失败，先更新 Win7 根证书/TLS 1.2 补丁；exe 已内置 certifi
- PyInstaller 单文件 exe 可能被杀毒软件误报，添加信任即可
- exe 要放在可写目录，不要放 `C:\Program Files`

### 2.5 验证 PE 兼容性（可选）

用 Python 读取 exe 的 PE 头，确认是 32 位、子系统版本不高于 6.1：

```python
import struct
p = r"dist\通达信加密行情工具.exe"
d = open(p, "rb").read()
e = struct.unpack_from("<I", d, 0x3C)[0]
machine = struct.unpack_from("<H", d, e + 4)[0]
opt = d[e + 24 : e + 24 + struct.unpack_from("<H", d, e + 20)[0]]
magic = struct.unpack_from("<H", opt, 0)[0]
major_sub, minor_sub = struct.unpack_from("<HH", opt, 48)
print(hex(machine), hex(magic), major_sub, minor_sub)
```

`machine == 0x14c` 表示 32 位，`major_sub <= 6 and minor_sub <= 1` 表示 Win7 可加载。
