"""Discord bot to start/stop/restart the Minecraft servers in C:\\MC Servers.

Runs each server's own start.bat. Only one server runs at a time.
Config lives in config.json next to this file.
"""
import asyncio
import json
import re
import subprocess
from pathlib import Path

import discord
from discord import app_commands

HERE = Path(__file__).parent
ROOT = HERE.parent
CONFIG = json.loads((HERE / "config.json").read_text())
ALLOWED = {int(i) for i in CONFIG.get("allowed_user_ids", [])}
ALLOWED_ROLE = CONFIG.get("allowed_role")  # anyone with this role name may use the bot
PLAYIT = ROOT / "Tools" / "playit.exe"
STOP_TIMEOUT = 90  # seconds to wait for a clean save before force-killing
OUTSIDE_MSG = "Another server is already running. Only one can run at a time: use /stopserver first."
RCON_FAIL_MSG = (
    "Couldn't stop the server: it was started outside the bot and doesn't have RCON on "
    "(it was probably started before RCON was enabled). The host must stop it from its own window."
)

# Any Minecraft-Server-* folder with a start.bat counts as a server.
SERVERS = {
    p.parent.name: p.parent
    for p in sorted(  # number-aware, so Server-2 comes before Server-10
        ROOT.glob("Minecraft-Server-*/start.bat"),
        key=lambda p: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", p.parent.name)],
    )
}

proc: asyncio.subprocess.Process | None = None
current: str | None = None
lock = asyncio.Lock()


def prop(name: str, key: str) -> str | None:
    props = SERVERS[name] / "server.properties"
    for line in props.read_text(encoding="utf-8", errors="ignore").splitlines() if props.exists() else []:
        if line.startswith(key + "="):
            return line[len(key) + 1:]
    return None


def clean_motd(text: str) -> str:
    return re.sub(r"§.", "", text).replace("\\n", " ").replace("\n", " ").strip()


def pack_name(name: str) -> str:
    """Modpack name, taken from the server's motd."""
    return clean_motd(prop(name, "motd") or "") or "Unknown modpack"


def port(name: str) -> int:
    p = prop(name, "server-port") or ""
    return int(p) if p.isdigit() else 25565


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


async def _read_varint(r: asyncio.StreamReader) -> int:
    n = 0
    for shift in range(0, 35, 7):
        b = (await r.readexactly(1))[0]
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n
    raise ValueError("varint too long")


def _flatten(desc) -> str:
    """Server description can be a string or a nested chat component."""
    if isinstance(desc, str):
        return desc
    if isinstance(desc, list):
        return "".join(_flatten(d) for d in desc)
    return desc.get("text", "") + _flatten(desc.get("extra", []))


async def ping(port: int) -> dict | None:
    """Minecraft server list ping on localhost. Returns {motd, online, max} or None if nothing answers."""
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 3)
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        host = b"127.0.0.1"
        hs = _varint(0) + _varint(47) + _varint(len(host)) + host + port.to_bytes(2, "big") + _varint(1)
        w.write(_varint(len(hs)) + hs + b"\x01\x00")  # handshake, then status request
        await w.drain()

        async def read():
            await _read_varint(r)  # packet length
            await _read_varint(r)  # packet id
            return json.loads(await r.readexactly(await _read_varint(r)))

        data = await asyncio.wait_for(read(), 5)
        players = data.get("players", {})
        return {"motd": clean_motd(_flatten(data.get("description", ""))),
                "online": players.get("online", 0), "max": players.get("max", 0)}
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, AttributeError):
        return None  # still starting up, or not a Minecraft server
    finally:
        w.close()


def running() -> bool:
    return proc is not None and proc.returncode is None


def java_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq java.exe"], capture_output=True, text=True).stdout
    return "java.exe" in out


def outside_server_running() -> bool:
    """A java.exe the bot did not start (e.g. launched by hand, or before a bot restart)."""
    return java_running() and not running()


async def find_outside() -> str | None:
    """Which server folder the outside server is, matched by the motd it answers pings with."""
    for p in {port(n) for n in SERVERS}:
        info = await ping(p)
        for n in SERVERS:
            if info and port(n) == p and info["motd"] == pack_name(n):
                return n
    return None


async def rcon(rport: int, password: str, command: str):
    """Send one command over Minecraft RCON on localhost."""
    r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", rport), 3)

    def packet(req_id: int, kind: int, body: str) -> bytes:
        data = req_id.to_bytes(4, "little") + kind.to_bytes(4, "little") + body.encode() + b"\0\0"
        return len(data).to_bytes(4, "little") + data

    async def read_id() -> int:
        size = int.from_bytes(await r.readexactly(4), "little")
        return int.from_bytes((await r.readexactly(size))[:4], "little", signed=True)

    try:
        w.write(packet(1, 3, password))  # 3 = login
        await w.drain()
        if await asyncio.wait_for(read_id(), 5) == -1:
            raise PermissionError("wrong RCON password")
        w.write(packet(2, 2, command))  # 2 = command
        await w.drain()
        try:
            await asyncio.wait_for(read_id(), 5)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
            pass  # "stop" can close the connection before replying
    finally:
        w.close()


async def stop_outside() -> bool:
    """Stop a server the bot didn't start, via RCON. Returns False if it couldn't."""
    targets = {(int(p) if (p := prop(n, "rcon.port") or "").isdigit() else 25575, prop(n, "rcon.password") or "")
               for n in SERVERS if prop(n, "enable-rcon") == "true"}
    for rport, password in targets:
        try:
            await rcon(rport, password, "stop")
            break
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, PermissionError):
            continue
    else:
        return False
    for _ in range(STOP_TIMEOUT // 2):  # wait for java to exit after saving
        if not java_running():
            return True
        await asyncio.sleep(2)
    return False


def ensure_playit():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq playit.exe"], capture_output=True, text=True).stdout
    if "playit.exe" not in out and PLAYIT.exists():
        subprocess.Popen([str(PLAYIT)], creationflags=subprocess.CREATE_NEW_CONSOLE)


async def start_server(name: str):
    global proc, current
    ensure_playit()
    # New console window shows the server log; stdin stays piped so we can send "stop".
    proc = await asyncio.create_subprocess_exec(
        "cmd", "/c", str(SERVERS[name] / "start.bat"),
        cwd=SERVERS[name], stdin=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
    current = name


async def stop_server() -> bool:
    """Send 'stop' so the world saves. Returns False if it had to be force-killed."""
    global proc, current
    if not running():
        return True
    proc.stdin.write(b"stop\r\n")
    await proc.stdin.drain()
    proc.stdin.close()  # also lets the trailing `pause` in start.bat exit
    try:
        await asyncio.wait_for(proc.wait(), STOP_TIMEOUT)
        clean = True
    except asyncio.TimeoutError:
        # Kill the whole tree: cmd -> java.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        await proc.wait()
        clean = False
    proc, current = None, None
    return clean


intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
server_choices = [app_commands.Choice(name=pack_name(n)[:100], value=n) for n in SERVERS][:25]


async def allowed(i: discord.Interaction) -> bool:
    if i.user.id in ALLOWED:
        return True
    # i.user is a Member (with roles) in a server; a plain User in DMs.
    if ALLOWED_ROLE and any(r.name == ALLOWED_ROLE for r in getattr(i.user, "roles", [])):
        return True
    await i.response.send_message("You are not allowed to use this.", ephemeral=True)
    return False


@tree.command(description="Start a Minecraft server")
@app_commands.describe(modpack="Which modpack server to start")
@app_commands.choices(modpack=server_choices)
async def startserver(i: discord.Interaction, modpack: app_commands.Choice[str]):
    if not await allowed(i):
        return
    async with lock:
        if running():
            return await i.response.send_message(
                f"**{pack_name(current)}** is already running. Only one server can run at a time: "
                "use /stopserver first, or /restartserver to switch."
            )
        if outside_server_running():
            return await i.response.send_message(OUTSIDE_MSG)
        await start_server(modpack.value)
    await i.response.send_message(f"Starting **{modpack.name}**... give it a minute or two.")


@tree.command(description="Stop the running server (saves the world)")
async def stopserver(i: discord.Interaction):
    if not await allowed(i):
        return
    if not running() and not java_running():
        return await i.response.send_message("No server is running.")
    await i.response.defer(thinking=True)
    async with lock:
        if running():
            name = pack_name(current)
            clean = await stop_server()
            return await i.followup.send(
                f"Stopped **{name}**." if clean else f"**{name}** did not stop in time and was force-killed."
            )
        outside = await find_outside()
        name = pack_name(outside) if outside else "The server"
        if await stop_outside():
            return await i.followup.send(f"Stopped **{name}**.")
    await i.followup.send(RCON_FAIL_MSG)


@tree.command(description="Restart the running server, or switch to another one")
@app_commands.describe(modpack="Switch to this modpack server (leave empty to restart the current one)")
@app_commands.choices(modpack=server_choices)
async def restartserver(i: discord.Interaction, modpack: app_commands.Choice[str] | None = None):
    if not await allowed(i):
        return
    await i.response.defer(thinking=True)
    async with lock:
        name = modpack.value if modpack else current or (await find_outside() if outside_server_running() else None)
        if not name:
            return await i.followup.send("Couldn't tell which server to restart. Pick one: `/restartserver modpack:...`")
        clean = await stop_server()
        if outside_server_running() and not await stop_outside():
            return await i.followup.send(RCON_FAIL_MSG)
        await start_server(name)
    note = "" if clean else " (old one had to be force-killed)"
    await i.followup.send(f"Restarting **{pack_name(name)}**{note}... give it a minute or two.")


async def servers_text() -> str:
    # Ping each port once. All servers may share 25565, so match the answer to a server by its motd.
    pings = {p: await ping(p) for p in {port(n) for n in SERVERS}}
    lines = []
    for n in SERVERS:
        info = pings[port(n)]
        answering = info is not None and info["motd"] == pack_name(n)
        if answering:
            line = f"🟢 **{pack_name(n)}** in `{n}` — {info['online']}/{info['max']} players"
        elif running() and n == current:
            line = f"🟡 **{pack_name(n)}** in `{n}` — starting up..."
        else:
            line = f"⚫ **{pack_name(n)}** in `{n}`"
        lines.append(line)
    return "**Available servers** (only one can run at a time):\n" + "\n".join(lines)


@tree.command(description="List all servers, their modpacks, which one is on, and how many players")
async def servers(i: discord.Interaction):
    await i.response.defer()  # pinging can take a few seconds; Discord needs an answer within 3
    await i.followup.send(await servers_text())


@tree.command(description="Get the role that lets you start/stop/restart servers")
@app_commands.guild_only()
async def getrole(i: discord.Interaction):
    role = discord.utils.get(i.guild.roles, name=ALLOWED_ROLE) if ALLOWED_ROLE else None
    if role is None:
        return await i.response.send_message(f"The role `{ALLOWED_ROLE}` does not exist on this server.", ephemeral=True)
    if role in i.user.roles:
        return await i.response.send_message(f"You already have **{role.name}**.", ephemeral=True)
    try:
        await i.user.add_roles(role, reason="Self-assigned with /getrole")
    except discord.Forbidden:
        return await i.response.send_message(
            f"I can't give roles. An admin must give me **Manage Roles** and move my role above **{role.name}**.",
            ephemeral=True,
        )
    await i.response.send_message(f"You now have **{role.name}**. Try `/servers`.", ephemeral=True)


HELP = (
    "**Commands**\n"
    "`/getrole` — get the role needed to use the commands below\n"
    "`/servers` — list all servers, which one is on, and how many players\n"
    "`/startserver modpack:<pick>` — start a server\n"
    "`/stopserver` — stop the running server (saves the world)\n"
    "`/restartserver` — restart the running server; add `modpack:<pick>` to switch to another one\n"
    "Only one server can run at a time."
)


@tree.command(name="help", description="Show the bot's commands")
async def help_command(i: discord.Interaction):
    await i.response.send_message(HELP, ephemeral=True)


async def sync_to(guild: discord.Guild):
    # Per-server sync shows commands instantly; global sync can lag.
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)


@client.event
async def on_guild_join(guild: discord.Guild):
    await sync_to(guild)


synced = False


@client.event
async def on_ready():
    global synced
    if synced:  # on_ready fires again after reconnects
        return
    synced = True
    for guild in client.guilds:
        await sync_to(guild)
    # Remove global copies (from older versions) so commands don't show twice; tree keeps its own list.
    await client.http.bulk_upsert_global_commands(client.application_id, [])
    print(f"Synced commands to: {', '.join(g.name for g in client.guilds) or 'NO SERVERS - invite the bot first'}")
    print(f"Logged in as {client.user}. Servers: {', '.join(SERVERS)}")


if __name__ == "__main__":
    client.run(CONFIG["token"])
