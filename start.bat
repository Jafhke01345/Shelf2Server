@echo off
cd /d "%~dp0"
py -3 -m shelf2server --open %*
