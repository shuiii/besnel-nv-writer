@echo off
cd /d "%~dp0"
if exist "C:\Python311\python.exe" (set PY="C:\Python311\python.exe") else (set PY=python)
%PY% test_protocol.py
%PY% cli.py --simulate --trace --write-sn 12345678901234 --read-sn --write-imei1 868396069553637 --read-imei1 --write-imei2 954091051099226 --read-imei2 --write-bt DE1234567890 --read-bt --write-mac 1234567890AB --read-mac --read-other
pause
