"""已配置产品必须可加载，其检测模块必须可导入。"""

from importlib import import_module

from core import profile


def test_each_product_is_complete_and_loadable():
    root = profile.products_root()
    product_dirs = [p for p in root.iterdir()
                    if p.is_dir() and not p.name.startswith(("_", "."))]
    assert product_dirs, "没有可验证的产品配置"
    for directory in product_dirs:
        assert (directory / "profile.yaml").is_file(), directory
        assert (directory / "baseline.yaml").is_file(), directory
        assert profile.load(directory.name).checks, directory


def test_configured_checks_are_importable():
    for product_id in profile.list_profiles():
        modules = {spec.module for spec in profile.load(product_id).checks}
        for module in modules:
            import_module(f"checks.{module}")
