"""业务路由汇总：所有模块共用一套资源路由，外加跨模块API路由。"""
from __future__ import annotations

from app.routers import resource
from app.routers import cross_module
from app.routers import feed_warehouse

# 仓储路由含 /api/feed-warehouse 固定前缀，必须排在 /api/{module} 动态路由之前。
ROUTERS = [feed_warehouse, resource, cross_module]

# Export resource router for backward compatibility
router = resource.router