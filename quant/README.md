# HETU 量化研究子项目

个人 A 股研究、排名、回测软件和结果查看。采用独立的 Python 3.11 环境，与仓库根的个股分析环境分开。

## 安装

从仓库根目录执行。已有环境可复用：

```bash
python3.11 -m venv quant/.venv
quant/.venv/bin/python -m pip install -e './data[web,sources]'
quant/.venv/bin/python -m pip install -e './quant[dev]'
```

主环境精确依赖见 [requirements.lock](requirements.lock)。正式回测使用独立 RQAlpha 运行时和[引擎锁](engine/requirements.lock)。`probes/probe_engine.py` 是会写证据的合成引擎探查，日常只读使用无需执行。

## 运行

```bash
quant/.venv/bin/python -m streamlit run quant/src/hetu_quant/ui/app.py
```

默认数据根为 `.hetu/quant`，用 `HETU_QUANT_ROOT` 指向其他根时，worker 的 `--root` 也须相同。网页刷新、查询和导出不取数。独立研究脚本位于 `research/`， [Notebook](notebooks/read_result.ipynb) 可读已发布排名和回测。真实研究资格仍为 `blocked`，预算 0/8。

本工作区已归档的因子库自测收据位于 `.hetu/quant/factor-evidence/factor-selftests/`。从仓库根启动时可显式选用这份归档：

```bash
PYTHONPATH="$PWD/quant/src:$PWD/data/src" \
HETU_FACTOR_EVIDENCE_ROOT="$PWD/.hetu/quant/factor-evidence" \
  "${hetu_quant_python:-quant/.venv/bin/python}" -m streamlit run quant/src/hetu_quant/ui/app.py
```

`HETU_FACTOR_EVIDENCE_ROOT` 指向包含 `factor-selftests/` 的目录。复用其他量化虚拟环境时，可将 `hetu_quant_python` 设为该环境的 Python 路径。工作台在「因子库」按因子、版本和参数读取已保存的执行收据，并显示实际读取的目录。

在「因子库」先用左侧单份目录找因子（每页 8 项，「搜索因子」支持名称、别名、标识和调研章节），再在右侧「试算配置」输入证券代码或名称，确认「名称 · 完整代码」，核对按钮旁的来源、实际日期和截止，最后点「计算因子」。目录零命中时配置与运行入口会收起，点「清除筛选」可回到原页并恢复编辑值。结果卡先给对象、观察日、实际数据日、单位和业务含义，再给取价或分子分母。「查看本次计算依据」按「本期／最近可算」分别打开原行或缺口。合成示例位于「完整档案 · 公式与示例」。也可在「数据 → 因子输入」选择固定发布，查询后把一行「带入试算」，带入的发布、实际行日期和查询范围会随草稿保留。需要读取其他数据根时，启动前设定 `HETU_DATA_ROOT`。因子试算沿用本地输入的读取授权和已登记的明确限制。

简单移动平均、价格动量、上涨日成交额占比等日线因子共用本地档案复算。选择观察日并确认本地版本后，工作台以该版本的发布时间为信息截止，按公式读取所需的行情字段、日历及连续性依据。取消「使用已入库日线复算」可按手选信息截止试算。

因子试算、数据许可和验收边界见[因子试验工作台实现](../specs/2026-11-26-quant-factor-workbench-implementation.md)。

配置、任务预览／执行／恢复及结果使用见[统一使用手册](../docs/quant-research-platform-usage.md)。字段和存储见[数据字典](DATA.md)，验收见[统一实现与验收](../specs/2026-11-07-quant-research-platform-implementation.md)。仅需数据管理时可使用[独立数据模块](../data/README.md)。

## 开发检查

从仓库根目录运行离线检查。回测相关用例需既有隔离引擎环境：

```bash
quant/.venv/bin/python -m pytest -c quant/pyproject.toml quant/tests -q
quant/.venv/bin/python -m ruff check quant
```
