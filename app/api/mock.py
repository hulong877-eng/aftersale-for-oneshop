"""演示辅助路由：Mock 上游故障注入/演示脚本入口 —— M2 实现"""
from fastapi import APIRouter

router = APIRouter(prefix="/mock")
