@echo off
rem One-click launcher for the Live2D desktop pet (same as: start.bat pet)
rem   pet.bat                        start the pet now
rem   pet.bat --install-autostart    start only the pet at login; click it to open the workbench
rem   pet.bat --uninstall-autostart  remove the login autostart
rem   pet.bat --autostart-status     show autostart status
call "%~dp0start.bat" pet %*
