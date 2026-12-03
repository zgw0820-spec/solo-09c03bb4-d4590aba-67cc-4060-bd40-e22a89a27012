"""地形坡度出图应用包。

模块划分：
- ``terrain.terrain``   内置确定性高程栅格；
- ``terrain.slope``     3×3 Sobel 坡度计算、量化、配色与 PNG 编码（纯函数，可逐行/逐行带调用）；
- ``terrain.state``     协调器：行带状态机、派工/转交/排空、事件流、工作器进程托管；
- ``terrain.web.app``   FastAPI 网页与 HTTP API；
- ``terrain.worker``    本地工作器进程（领工、逐行计算、上报、响应调速/排空）；
- ``terrain.reference`` 单台整图计算的参考实现 CLI。
"""

__version__ = "1.0.0"
