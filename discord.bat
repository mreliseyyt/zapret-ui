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

start "zapret: %~n0 config" /min "%BIN%winws2.exe" --wf-tcp-out=80,443,2053,2083,2087,2096,8443,%GameFilterTCP% --wf-udp-out=443,19294-19344,50000-65535,%GameFilterUDP% ^

--lua-init=@"%LUA%blobs.lua" ^
--lua-init=@"%LUA%zapret-lib.lua" ^
--lua-init=@"%LUA%zapret-antidpi.lua" ^

--template=i ^
--ipset-exclude="%LISTS%ipset-exclude-discord.txt" --ipset-exclude="%LISTS%ipset-exclude-user.txt" ^
--new ^

--template=h ^
--hostlist-exclude="%LISTS%exclude-discord.txt" --hostlist-exclude="%LISTS%list-exclude-user.txt" ^
--import=i ^
--new ^

--name="Discord Quic" ^
--filter-udp=443 ^
--hostlist="%LISTS%discord.txt" ^
--import=h ^
--payload=quic_initial ^
--lua-desync=fake:blob=quic_google2:repeats=4 ^
--lua-desync=fake:blob=quic_google3:repeats=1 ^
--lua-desync=send:repeats=1:dir=out ^
--new ^

--name="Discord Voice" ^
--filter-udp=19294-19344,50000-65535 ^
--filter-l7=discord,stun ^
--payload=discord_ip_discovery,stun ^
--lua-desync=fake:blob=ACTIVE_DISCORD:repeats=6 ^
--lua-desync=fake:blob=quic_google2:repeats=3 ^
--new ^

--name="Discord Media" ^
--filter-tcp=2053,2083,2087,2096,8443 ^
--hostlist-domains=discord.media ^
--payload=tls_client_hello ^
--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd,dupsid,sni=www.google.com:tcp_ts=-600000:ip_id=zero:repeats=5 ^
--lua-desync=fakedsplit:pos=1,sld+1,midsld+1:tcp_ts=-600000:nofake4:ip_id=zero:repeats=5 ^
--new ^

--name="Discord TLS" ^
--filter-tcp=80,443 ^
--hostlist="%LISTS%discord.txt" ^
--import=h ^
--payload=tls_client_hello ^
--lua-desync=fake:blob=stun2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fake:blob=tls_google2:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6 ^
--payload=http_req ^
--lua-desync=fake:blob=tls_sferum:tcp_ts=-600000:repeats=6 ^
--lua-desync=fakedsplit:tcp_ts=-600000:repeats=6
