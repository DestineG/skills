@echo off
setlocal
node "D:\Projects\tools\Sagnex\packages\cli\dist\index.js" %*
exit /b %ERRORLEVEL%
