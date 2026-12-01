@echo off
chcp 65001 >nul
cd /d "F:\Claude\fund-thermometer"
if not exist logs mkdir logs
set "LOG=logs\run.log"
set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"

echo ============================================>> "%LOG%"
echo [%date% %time%] 开始>> "%LOG%"

rem 微信推送 token（一行），文件不被 git 跟踪
if exist push_token.txt (
  set /p PUSH_TOKEN=<push_token.txt
)

"%PY%" thermometer.py >> "%LOG%" 2>&1
echo [%date% %time%] 生成完成，退出码 %errorlevel%>> "%LOG%"

rem COS 凭证（key=value 每行一个），文件不被 git 跟踪
if exist cos_env.txt (
  for /f "usebackq tokens=1,* delims==" %%a in ("cos_env.txt") do set "%%a=%%b"
  "%PY%" upload_cos.py >> "%LOG%" 2>&1
  echo [%date% %time%] 上传完成，退出码 %errorlevel%>> "%LOG%"
) else (
  echo [%date% %time%] 未配置 cos_env.txt，跳过上传>> "%LOG%"
)
