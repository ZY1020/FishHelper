@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
set "FISHHELPER_EMBEDDING_URL=http://127.0.0.1:8766/v1/embeddings"
set "FISHHELPER_EMBEDDING_MODEL=BAAI/bge-m3"
set "FISHHELPER_EMBEDDING_DIMENSIONS=1024"
set "FISHHELPER_INDEX_BATCH=1"
if not exist "%CD%\start-fishhelper.cmd" exit /b 1
if /i "%~1"=="--check" (
  echo FishHelper launcher: %CD%\start-fishhelper.cmd
  echo Model: %FISHHELPER_EMBEDDING_MODEL%
  echo Dimensions: %FISHHELPER_EMBEDDING_DIMENSIONS%
  echo Endpoint: %FISHHELPER_EMBEDDING_URL%
  exit /b 0
)
echo Checking the local BGE-M3 endpoint...
python -c "import os,json,urllib.request as u; name=os.environ['FISHHELPER_EMBEDDING_MODEL']; req=u.Request(os.environ['FISHHELPER_EMBEDDING_URL'],data=json.dumps(dict(model=name,input=['FishHelper'])).encode(),headers={'Content-Type':'application/json'}); result=json.load(u.build_opener(u.ProxyHandler({})).open(req,timeout=90)); sys_ok=result['model']==name and len(result['data'][0]['embedding'])==1024; raise SystemExit(0 if sys_ok else 1)"
if errorlevel 1 (
  echo BGE-M3 is not ready. Start data\start-bge-m3.cmd and wait for port 8766.
  pause
  exit /b 1
)
python -c "import socket; s=socket.socket(); s.settimeout(1); raise SystemExit(1 if s.connect_ex(('127.0.0.1',8765))==0 else 0)"
if errorlevel 1 (
  echo Port 8765 is already in use. Close the old FishHelper service when idle, then try again.
  pause
  exit /b 1
)
echo Verified BGE-M3. Starting FishHelper using the local embedding service.
call "%CD%\start-fishhelper.cmd"
