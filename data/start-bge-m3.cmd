@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
set "BASE=%CD%\data\bge-local"
set "TEMP=%BASE%\tmp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
set "PIP_CACHE_DIR=%BASE%\pip-cache"
set "TORCH_HOME=%BASE%\torch"
set "HF_HOME=%BASE%\huggingface"
set "HF_HUB_CACHE=%HF_HOME%\hub"
set "SENTENCE_TRANSFORMERS_HOME=%HF_HUB_CACHE%"
set "OPENBLAS_NUM_THREADS=1"
set "MKL_NUM_THREADS=2"
set "OMP_NUM_THREADS=2"
set "TOKENIZERS_PARALLELISM=false"
set "HF_HUB_DISABLE_XET=1"
set "HF_HUB_DOWNLOAD_TIMEOUT=120"
if exist "%BASE%\weights\ready.txt" if exist "%BASE%\weights\pytorch_model.bin" (
  set "FISHHELPER_BGE_WEIGHTS=%BASE%\weights"
  set "FISHHELPER_BGE_MMAP=1"
  set "HF_HUB_OFFLINE=1"
)
set "FISHHELPER_EMBEDDING_MODEL=BAAI/bge-m3"
set "PYTHONPATH=%CD%\backend"
set "PY=%BASE%\venv\Scripts\python.exe"
if not exist "%CD%\backend\fishhelper\embedding_server.py" goto fail
if /i "%~1"=="--check" (
  echo Project: %CD%
  echo Model and dependency cache: %BASE%
  python -c "import sys; print(sys.version); assert sys.version_info >= (3,12)"
  exit /b
)
echo FishHelper - local BGE-M3 - http://127.0.0.1:8766
echo The first run downloads Python packages and model weights into %BASE%.
echo Wait for Uvicorn running on http://127.0.0.1:8766, then leave this window open.
if not exist "%TEMP%" mkdir "%TEMP%"
if not exist "%TEMP%" goto fail
if not exist "%PY%" python -m venv "%BASE%\venv"
if not exist "%PY%" goto fail
if not exist "%BASE%\installed-v1" (
  "%PY%" -m pip install "sentence-transformers>=4,<7" "fastapi>=0.115,<1" "pydantic>=2.10,<3" "uvicorn>=0.30,<1"
  if errorlevel 1 goto fail
  echo installed>"%BASE%\installed-v1"
)
"%PY%" -m fishhelper.embedding_server
if errorlevel 1 goto fail
exit /b 0
:fail
echo BGE-M3 did not start. See the error above.
pause
exit /b 1
