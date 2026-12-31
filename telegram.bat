@echo off
chcp 65001 > nul
:: 65001 - UTF-8

cd /d "%~dp0"
call service.bat status_zapret
call service.bat check_updates
call service.bat load_game_filter
call service.bat load_user_lists
echo:

set "BIN=%~dp0bin\"
set "LISTS=%~dp0lists\"
set "LUA=%~dp0lua\"
cd /d %BIN%

start "zapret: telegram" /min "%BIN%winws2.exe" --wf-tcp-out=80,443 --wf-udp-out=443 ^

--lua-init=@"%LUA%blobs.lua" ^
--lua-init=@"%LUA%zapret-lib.lua" ^
--lua-init=@"%LUA%zapret-antidpi.lua" ^

--template=i ^
--ipset-exclude="%LISTS%ipset-exclude.txt" --ipset-exclude="%LISTS%ipset-exclude-user.txt" ^
--new ^

--template=h ^
--hostlist-exclude="%LISTS%list-exclude-telegram.txt" --hostlist-exclude="%LISTS%list-exclude-user.txt" ^
--import=i ^
--new ^

--name="Telegram Domain Quic" ^
--filter-udp=443 ^
--hostlist="%LISTS%list-telegram.txt" ^
--import=h ^
--payload=quic_initial ^
--lua-desync=fake:blob=quic_google2:repeats=4 ^
--lua-desync=fake:blob=quic_google3:repeats=1 ^
--lua-desync=send:repeats=1:dir=out ^
--new ^

--name="Telegram Domain HTTP/TLS" ^
--filter-tcp=80,443 ^
--hostlist="%LISTS%list-telegram.txt" ^
--import=h ^
--payload=tls_client_hello ^
--lua-desync=fake:blob=stun2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fake:blob=tls_google2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6 ^
--payload=http_req ^
--lua-desync=fake:blob=tls_sferum:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6 ^
--new ^

--name="Telegram IP Quic" ^
--filter-udp=443 ^
--ipset="%LISTS%ipset-telegram.txt" ^
--import=h ^
--payload=quic_initial ^
--lua-desync=fake:blob=quic_google:repeats=6 ^
--new ^

--name="Telegram IP HTTP/TLS" ^
--filter-tcp=80,443 ^
--ipset="%LISTS%ipset-telegram.txt" ^
--import=h ^
--payload=tls_client_hello ^
--lua-desync=fake:blob=stun2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fake:blob=tls_google2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6 ^
--payload=http_req ^
--lua-desync=fake:blob=tls_sferum:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6
