# Qt 检测工具构建

Qt 源码当前 `2.4.0` 尚未发布。历史 Windows 产物可在 [GitHub Releases](https://github.com/tianbot/tb-verify/releases) 查阅。

从仓库根目录运行以下命令：

```bash
python -m pip install -r python/requirements.txt pytest pyinstaller
python python/build.py
```

构建脚本运行 Python 回归测试、生成 `python/dist/tb-verify-ui.exe`（Windows）并执行产物自检。打包前确认是否有需保留的同名产物。准备 Windows 产物校验清单时，从干净的工作区执行 `python python/tools/prepare_release.py --source-sha <构建提交SHA>`。该工具校验 PE 类型并写入 SHA-256 和来源清单。

`python/tools/create_release.py`、`python/tools/update_release.py`、`python/tools/publish_release.py` 是已停用的历史入口。Go 发行流程见 [RELEASE.md](../RELEASE.md)。
