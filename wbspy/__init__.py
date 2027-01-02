import os
os.environ.setdefault("REQUESTS_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt")
"""WorkBuddy Switch — Python 重制版（wbspy）

基于 koi128bit/WorkBuddy-Switch 核心协议的独立 Python 实现：
多账号保存与切换、网页直接登录、积分/签到/猫猫旅行/任务自动化、
OpenAI 兼容本机网关（账号池自动轮换容错）。

依据原项目许可声明：独立实现相同功能不因功能相似而受其
Attribution License 约束（原项目 LICENSE「来源标注与许可」一节）。
"""

from ._version import __version__  # noqa: F401 — 单一事实源见 _version.py
