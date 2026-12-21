@echo off
rem Shared settings for the rotor helper scripts. Paths are relative to this folder,
rem so the software works from any folder (Peltrack-main must sit next to rotor-tools).
set "PELTRACK=%~dp0..\Peltrack-main"
set "ROTHOST=localhost:4533"
