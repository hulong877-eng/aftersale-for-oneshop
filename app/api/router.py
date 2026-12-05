"""API 路由聚合：按角色/模块分组（docs/03 §7.1 接口清单的落点）"""
from fastapi import APIRouter

from app.api import admin, auth, buyer, callback, cs, finance, meta, mock, risk

api_router = APIRouter()
api_router.include_router(meta.router, tags=["meta"])
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(buyer.router, tags=["buyer"])
api_router.include_router(cs.router, tags=["cs"])
api_router.include_router(risk.router, tags=["risk"])
api_router.include_router(finance.router, tags=["finance"])
api_router.include_router(admin.router, tags=["admin"])
api_router.include_router(callback.router, tags=["callback"])
api_router.include_router(mock.router, tags=["mock"])
