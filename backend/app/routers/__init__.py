"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

固定路径的调班接口要先于通用资源路由注册。
"""
from __future__ import annotations

from app.routers import resource, shift

ROUTERS = [shift, resource]
