@echo off
rem ============================================================
rem  双击运行: 大陆机器 -> 马来 BOSS 三通道连通性自检
rem  自动找 python/py; 建议先装增强依赖 (可选):
rem      pip install oracledb paramiko
rem ============================================================
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "PYCMD="
where python >nul 2>nul && set "PYCMD=python"
if not defined PYCMD where py >nul 2>nul && set "PYCMD=py -3"
if not defined PYCMD (
    echo [X] 未找到 Python, 请先安装 Python 3.8+ 并勾选 Add to PATH
    pause
    exit /b 1
)
%PYCMD% check_cn_conn.py %*
echo.
echo ====== 检测结束, 报告 txt 在本脚本同目录, 请完整发回 ======
pause
