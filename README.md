# TDX Crypto Kline / 通达信加密行情工具

把加密货币的**日线 K 线**导入通达信“外部品种”，用通达信自带的 MA、MACD、BOLL、KDJ、缠论等指标分析。

> 只做日线历史数据，不接实时行情；不修改通达信程序，只写它的“外部品种”配置和日线数据文件。使用前请先备份。

## 功能

- 添加任意加密货币：XMR、BTC、ETH、SOL、BNB、XRP、DOGE 等
- 自动查询 Bitfinex / KuCoin / Kraken / MEXC，选**历史 K 线最多**的一家
- 支持更新、删除、还原备份
- Windows GUI，支持 Win7 SP1 / Win10 / Win11
- 品种代码自动分配：`397001` ~ `397999`

## 快速开始

1. **完全退出通达信**（不是最小化）
2. 预编译的 Windows exe 见 [Releases](https://github.com/Dang-xuan/tdx-crypto-kline/releases)；也可以运行源码或自行构建 exe：
   ```bat
   python app.py
   ```
   或按 [BUILD.md](BUILD.md) 构建 `通达信加密行情工具.exe`
3. 顶部确认通达信目录（包含 `TdxW.exe`），不对就点“浏览...”选择
4. 点“添加品种”，输入币种，计价选 `AUTO`，点“获取数据”
5. 确认数据源和 K 线数量，点“添加”，记下分配的代码
6. 启动通达信，在键盘精灵输入代码（如 `397001`）回车

> 新品种需要通达信重新启动后才会被读取。添加/更新/删除后，请重启通达信再查看。

## 原理

通达信“定制品种 → 外部品种”使用两个本地文件：

```
<TDX>/T0002/lc/lcext.lei              品种定义，每个 320 字节
<TDX>/vipdoc/sz/lday/sz397xxx.day     日线数据，每条 32 字节
```

日线记录格式：

| 字段 | 类型 | 说明 |
|---|---|---|
| 日期 | uint32 | `YYYYMMDD` |
| 开盘/最高/最低/收盘 | int32 | 价格 × 100 |
| 成交额 | float32 | 成交量 × 收盘价 |
| 成交量 | uint32 | 超过 42.9 亿会被截断 |
| 保留 | uint32 | 0 |

工具按这个格式直接写入，所以不依赖通达信的导入对话框。字段偏移见 `core.py` 顶部常量。

## 数据源

同时查询以下平台，自动选历史 K 线最多的一家；数量相同取起点更早的：

- **Bitfinex**（USD，历史最长，XMR/BTC/ETH/SOL/XRP/ADA/LTC/DOGE 等）
- **KuCoin**（USDT，约 1500 根，覆盖币种多）
- **Kraken**（USD，约 720 根）
- **MEXC**（USDT，约 1000 根）

计价货币：

- `AUTO`：四家都查，选历史最长
- `USD`：只查 Bitfinex / Kraken
- `USDT`：只查 KuCoin / MEXC

日线按 UTC 日期切分，USDT 与 USD 报价会有轻微差异，看趋势不受影响。

## 支持的系统

- **Win10 / Win11**：源码（Python 3.10+）或 exe 均可
- **Win7 SP1 32/64 位**：使用 Python 3.8.10 32 位构建的 exe
- 开发时测试于通达信金融终端 **V7.73**；其他版本的文件格式可能不同

## 构建 exe

见 [BUILD.md](BUILD.md)。Win7 兼容构建使用：

- Python 3.8.10 32 位
- PyInstaller 5.13.2
- `--onefile --windowed --hidden-import certifi --collect-data certifi`

## 限制

- 只支持**日线**；周线/月线由通达信从日线聚合
- **不是实时行情**，不会连接交易所推送
- 价格低于 0.01 的币不支持（通达信日线按 0.01 精度存储）
- 修改前必须关闭通达信，否则退出时可能覆盖 `lcext.lei`
- 通达信升级后如果文件格式变化，先用“还原备份”恢复
- 仅用于个人研究，不构成投资建议

## 免责声明

本项目与深圳市财富趋势科技股份有限公司（通达信）无关。写入的是本地数据文件，属于非官方用法；请自行备份，风险自负。

## 相关项目

这些项目不是本项目的依赖，只是通达信生态里可能相关的工具：

- [mootdx](https://github.com/mootdx/mootdx)：通达信数据读取封装
- [HQChart](https://github.com/jones2000/HQChart)：支持通达信语法的 K 线图表库
- [MyTT](https://github.com/mpquant/MyTT)：通达信指标公式的 Python 实现

## License

[MIT](LICENSE) © 2026 Dang-xuan

MIT 允许免费使用、修改和分发，只需保留版权声明。
