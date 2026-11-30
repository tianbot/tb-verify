"""版本号。

规则：语义化版本（SemVer）MAJOR.MINOR.PATCH

  MAJOR  不兼容的变更（配置格式、报告结构、判定语义反转）
  MINOR  向后兼容的新功能
  PATCH  向后兼容的缺陷修复

此版本标识 Python 检测核心，通过 report.tool_version 写入报告。
Go 发行归档的版本由构建时的 tag 或提交 SHA 指定。
"""

__version__ = "2.4.0"

# 发布批次代号，便于口头沟通（"那个 2.1 的版本"）
CODENAME = "协议层采集"

__all__ = ["__version__", "CODENAME"]
