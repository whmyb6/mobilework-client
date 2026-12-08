@echo off
rem ============================================================
rem  MobileWork 客户端启动器（v1.2.0）
rem  双击本文件即可启动客户端（含全部定时任务调度器）
rem ============================================================
cd /d "D:\MobileWork\2026-11-26-17-19-41\mobilework-client"
start "" "C:\Users\Administrator\AppData\Local\Programs\Python\Python311\pythonw.exe" gui.py --autostart
echo 客户端已启动，如未看到窗口请检查 pythonw 是否可用。
