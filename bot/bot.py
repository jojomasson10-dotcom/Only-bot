import discord
from discord.ext import commands, tasks
from discord import app_commands
import json
import os
import datetime
import asyncio
import threading
import time
import signal
import sys
import shutil
from zoneinfo import ZoneInfo

import requests

# ══════════════════════════════════════════
#              CONFIGURATION
# ══════════════════════════════════════════
TOKEN = os.environ.get("DISCORD_TOKEN")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

# Dossier de données : sur Railway, mets DATA_DIR=/data et monte un Volume sur /data
# (sinon config.json et stats.json sont effacés à chaque redéploiement).
DATA_DIR = os.environ.get("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
STATS_FILE = os.path.join(DATA_DIR, "stats.json")

# Migration : si une ancienne config existe à côté du script, on la reprend
if DATA_DIR != "." and not os.path.exists(CONFIG_FILE) and os.path.exists("config.json"):
    shutil.copy("config.json", CONFIG_FILE)


def _read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[Data] Fichier illisible {path} : {e} (copie gardée en .corrupt)")
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)  # écriture atomique : jamais de fichier à moitié écrit


def load_config():
    return _read_json(CONFIG_FILE, {})


def save_config(data):
    _write_json(CONFIG_FILE, data)


def get_guild_config(guild_id: str) -> dict:
    return load_config().get(guild_id, {})

def set_guild_value(guild_id: str, key: str, value):
    config = load_config()
    if guild_id not in config:
        config[guild_id] = {}
    config[guild_id][key] = value
    save_config(config)

async def send_log(guild: discord.Guild, embed: discord.Embed):
    cfg = get_guild_config(str(guild.id))
    channel = guild.get_channel(cfg.get("log_channel"))
    if channel:
        await channel.send(embed=embed)


# ══════════════════════════════════════════
#   Pont API web (Railway) — statut + actions depuis l’app MyZo
# ══════════════════════════════════════════
def _myzo_web_bridge_loop():
    base = (os.environ.get("WEB_API_BASE") or "").rstrip("/")
    secret = (os.environ.get("MYZO_INTERNAL_BOT_SECRET") or "").strip()
    bot_key = (os.environ.get("MYZO_BOT_KEY") or "main").strip()
    if not base or not secret:
        print("[MyZo] Pont API désactivé — définis WEB_API_BASE et MYZO_INTERNAL_BOT_SECRET sur Railway (service bot).")
        return

    headers_hb = {"X-MyZo-Internal-Secret": secret, "Content-Type": "application/json"}
    headers_pl = {"X-MyZo-Internal-Secret": secret}

    while True:
        try:
            display = str(bot.user) if bot.user else "Discord"
            r = requests.post(
                f"{base}/internal/bot/heartbeat",
                json={
                    "bot_key": bot_key,
                    "display_name": display,
                    "owner_label": "Railway",
                },
                headers=headers_hb,
                timeout=25,
            )
            if r.status_code != 200:
                print(f"[MyZo] heartbeat HTTP {r.status_code} : {r.text[:200]}")

            pr = requests.get(
                f"{base}/internal/bot/poll",
                params={"bot_key": bot_key},
                headers=headers_pl,
                timeout=25,
            )
            if pr.status_code == 200:
                act = (pr.json() or {}).get("action")
                if act in ("stop", "restart"):
                    print(f"[MyZo] Action reçue depuis l’app : {act} — fermeture du client Discord.")
                    fut = asyncio.run_coroutine_threadsafe(bot.close(), bot.loop)
                    try:
                        fut.result(timeout=60)
                    except Exception as e:
                        print(f"[MyZo] Erreur à la fermeture : {e}")
                    return
        except Exception as e:
            print(f"[MyZo] Pont API : {e}")

        time.sleep(30)


# ══════════════════════════════════════════
#              READY
# ══════════════════════════════════════════
@bot.event
async def on_ready():
    bot.add_view(TicketButton())
    bot.add_view(CloseTicketButton())
    bot.add_view(EventParticipateView())
    await tree.sync()
    print(f"✅ Bot connecté en tant que {bot.user}")
    print(f"📡 Serveurs : {len(bot.guilds)}")
    threading.Thread(target=_myzo_web_bridge_loop, daemon=True).start()
    if not event_ping_loop.is_running():
        event_ping_loop.start()
    if not stats_save_loop.is_running():
        stats_save_loop.start()
    if not voice_tick_loop.is_running():
        voice_tick_loop.start()
    _seed_voice_sessions()
    if not os.environ.get("DATA_DIR"):
        print("⚠️ DATA_DIR non défini : config et stats seront PERDUES à chaque redéploiement (voir Volume Railway).")
    else:
        print(f"💾 Données sauvegardées dans {DATA_DIR}")


# ══════════════════════════════════════════
#   SYNC FORCÉ
# ══════════════════════════════════════════
@bot.command(name="sync")
@commands.is_owner()
async def sync_commands(ctx):
    guild = discord.Object(id=ctx.guild.id)
    tree.copy_global_to(guild=guild)
    synced = await tree.sync(guild=guild)
    await ctx.send(f"✅ **{len(synced)}** commandes syncées sur ce serveur !", delete_after=5)

@bot.command(name="clearold")
@commands.is_owner()
async def clear_global_commands(ctx):
    tree.clear_commands(guild=None)
    await tree.sync()
    await ctx.send("✅ Commandes globales supprimées !", delete_after=5)


# ══════════════════════════════════════════
#    COMMANDES DE CONFIGURATION
# ══════════════════════════════════════════
@tree.command(name="set-welcome", description="Définit le salon de bienvenue")
@app_commands.describe(salon="Le salon où envoyer les messages de bienvenue")
@app_commands.checks.has_permissions(administrator=True)
async def set_welcome(interaction: discord.Interaction, salon: discord.TextChannel):
    set_guild_value(str(interaction.guild.id), "welcome_channel", salon.id)
    await interaction.response.send_message(f"✅ Salon de bienvenue → {salon.mention}", ephemeral=True)


@tree.command(name="set-goodbye", description="Définit le salon de départ")
@app_commands.describe(salon="Le salon où envoyer les messages de départ")
@app_commands.checks.has_permissions(administrator=True)
async def set_goodbye(interaction: discord.Interaction, salon: discord.TextChannel):
    set_guild_value(str(interaction.guild.id), "goodbye_channel", salon.id)
    await interaction.response.send_message(f"✅ Salon de départ → {salon.mention}", ephemeral=True)


@tree.command(name="set-logs", description="Définit le salon des logs de modération")
@app_commands.describe(salon="Le salon où envoyer les logs")
@app_commands.checks.has_permissions(administrator=True)
async def set_logs(interaction: discord.Interaction, salon: discord.TextChannel):
    set_guild_value(str(interaction.guild.id), "log_channel", salon.id)
    await interaction.response.send_message(f"✅ Salon de logs → {salon.mention}", ephemeral=True)


@tree.command(name="set-ticket-category", description="Définit la catégorie où créer les tickets")
@app_commands.describe(categorie="La catégorie dans laquelle les tickets seront créés")
@app_commands.checks.has_permissions(administrator=True)
async def set_ticket_category(interaction: discord.Interaction, categorie: discord.CategoryChannel):
    set_guild_value(str(interaction.guild.id), "ticket_category", categorie.id)
    await interaction.response.send_message(f"✅ Catégorie tickets → **{categorie.name}**", ephemeral=True)


@tree.command(name="set-transcript-webhook", description="Définit le webhook où envoyer les transcripts de tickets")
@app_commands.describe(url="L'URL du webhook Discord")
@app_commands.checks.has_permissions(administrator=True)
async def set_transcript_webhook(interaction: discord.Interaction, url: str):
    if not url.startswith("https://discord.com/api/webhooks/") and not url.startswith("https://discordapp.com/api/webhooks/"):
        await interaction.response.send_message("❌ URL de webhook invalide. Elle doit commencer par `https://discord.com/api/webhooks/`.", ephemeral=True)
        return
    set_guild_value(str(interaction.guild.id), "transcript_webhook", url)
    await interaction.response.send_message("✅ Webhook de transcripts configuré !", ephemeral=True)


@tree.command(name="config", description="Affiche la configuration actuelle du bot")
@app_commands.checks.has_permissions(administrator=True)
async def show_config(interaction: discord.Interaction):
    cfg = get_guild_config(str(interaction.guild.id))
    guild = interaction.guild

    def fmt_channel(cid):
        if not cid:
            return "❌ Non défini"
        ch = guild.get_channel(cid)
        return ch.mention if ch else "❌ Introuvable"

    def fmt_category(cid):
        if not cid:
            return "❌ Non défini"
        ch = guild.get_channel(cid)
        return f"**{ch.name}**" if ch else "❌ Introuvable"

    embed = discord.Embed(title="⚙️ Configuration du bot", color=discord.Color.blurple(), timestamp=datetime.datetime.utcnow())
    embed.add_field(name="👋 Bienvenue", value=fmt_channel(cfg.get("welcome_channel")), inline=True)
    embed.add_field(name="👋 Départ", value=fmt_channel(cfg.get("goodbye_channel")), inline=True)
    embed.add_field(name="📋 Logs", value=fmt_channel(cfg.get("log_channel")), inline=True)
    embed.add_field(name="🎫 Catégorie tickets", value=fmt_category(cfg.get("ticket_category")), inline=True)
    webhook_url = cfg.get("transcript_webhook")
    embed.add_field(name="📄 Webhook transcripts", value="✅ Configuré" if webhook_url else "❌ Non défini", inline=True)
    vouch_ch = cfg.get("vouch_channel")
    embed.add_field(name="⭐ Salon vouches", value=fmt_channel(vouch_ch), inline=True)
    vouch_wh = cfg.get("vouch_webhook")
    embed.add_field(name="⭐ Webhook vouches", value="✅ Configuré" if vouch_wh else "❌ Non défini", inline=True)
    ev_role = guild.get_role(cfg.get("event_ping_role") or 0)
    embed.add_field(
        name="🔔 Event ping",
        value=(f"{ev_role.mention} dans {fmt_channel(cfg.get('event_ping_channel'))}" if ev_role and cfg.get("event_ping_channel") else "❌ Non défini"),
        inline=True
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ══════════════════════════════════════════
#         JOIN / DÉPART
# ══════════════════════════════════════════
@bot.event
async def on_member_join(member):
    cfg = get_guild_config(str(member.guild.id))
    channel = member.guild.get_channel(cfg.get("welcome_channel"))
    if channel:
        embed = discord.Embed(
            title="👋 Nouveau membre !",
            description=f"Bienvenue sur **{member.guild.name}**, {member.mention} ! 🎉\nNous sommes maintenant **{member.guild.member_count}** membres !",
            color=discord.Color.green(),
            timestamp=datetime.datetime.utcnow()
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="📅 Compte créé le", value=member.created_at.strftime("%d/%m/%Y"), inline=True)
        embed.add_field(name="👥 Membres total", value=str(member.guild.member_count), inline=True)
        embed.set_footer(text=f"ID : {member.id}")
        await channel.send(embed=embed)

    log_embed = discord.Embed(
        title="📥 Membre rejoint",
        description=f"{member.mention} (`{member.name}`) a rejoint le serveur.",
        color=discord.Color.green(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_thumbnail(url=member.display_avatar.url)
    log_embed.add_field(name="Compte créé le", value=member.created_at.strftime("%d/%m/%Y à %H:%M"), inline=True)
    log_embed.set_footer(text=f"ID : {member.id}")
    await send_log(member.guild, log_embed)


@bot.event
async def on_member_remove(member):
    cfg = get_guild_config(str(member.guild.id))
    channel = member.guild.get_channel(cfg.get("goodbye_channel"))
    if channel:
        embed = discord.Embed(
            title="👋 Un membre est parti",
            description=f"**{member.name}** vient de quitter le serveur. Au revoir ! 😢",
            color=discord.Color.red(),
            timestamp=datetime.datetime.utcnow()
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="👥 Membres restants", value=str(member.guild.member_count), inline=True)
        embed.set_footer(text=f"ID : {member.id}")
        await channel.send(embed=embed)

    log_embed = discord.Embed(
        title="📤 Membre parti",
        description=f"**{member.name}** a quitté le serveur.",
        color=discord.Color.red(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_thumbnail(url=member.display_avatar.url)
    log_embed.set_footer(text=f"ID : {member.id}")
    await send_log(member.guild, log_embed)


# ══════════════════════════════════════════
#         LOGS — MESSAGES
# ══════════════════════════════════════════
@bot.event
async def on_message_delete(message):
    if message.author.bot:
        return
    embed = discord.Embed(
        title="🗑️ Message supprimé",
        color=discord.Color.orange(),
        timestamp=datetime.datetime.utcnow()
    )
    embed.add_field(name="Auteur", value=f"{message.author.mention} (`{message.author.name}`)", inline=True)
    embed.add_field(name="Salon", value=message.channel.mention, inline=True)
    embed.add_field(name="Contenu", value=message.content or "*[aucun contenu textuel]*", inline=False)
    embed.set_footer(text=f"ID message : {message.id}")
    await send_log(message.guild, embed)


@bot.event
async def on_message_edit(before, after):
    if before.author.bot or before.content == after.content:
        return
    embed = discord.Embed(
        title="✏️ Message modifié",
        color=discord.Color.yellow(),
        timestamp=datetime.datetime.utcnow()
    )
    embed.add_field(name="Auteur", value=f"{before.author.mention} (`{before.author.name}`)", inline=True)
    embed.add_field(name="Salon", value=before.channel.mention, inline=True)
    embed.add_field(name="Avant", value=before.content or "*vide*", inline=False)
    embed.add_field(name="Après", value=after.content or "*vide*", inline=False)
    embed.set_footer(text=f"ID message : {before.id}")
    await send_log(before.guild, embed)


# ══════════════════════════════════════════
#         LOGS — BAN / UNBAN
# ══════════════════════════════════════════
@bot.event
async def on_member_ban(guild, user):
    embed = discord.Embed(
        title="🔨 Membre banni",
        description=f"**{user.name}** a été banni du serveur.",
        color=discord.Color.dark_red(),
        timestamp=datetime.datetime.utcnow()
    )
    embed.set_footer(text=f"ID : {user.id}")
    await send_log(guild, embed)


@bot.event
async def on_member_unban(guild, user):
    embed = discord.Embed(
        title="✅ Membre débanni",
        description=f"**{user.name}** a été débanni.",
        color=discord.Color.green(),
        timestamp=datetime.datetime.utcnow()
    )
    embed.set_footer(text=f"ID : {user.id}")
    await send_log(guild, embed)


# ══════════════════════════════════════════
#              SYSTÈME DE TICKETS
# ══════════════════════════════════════════
class TicketFormModal(discord.ui.Modal, title="🎫 Ouvrir un ticket"):
    sujet = discord.ui.TextInput(
        label="Sujet",
        placeholder="Résume ton problème en quelques mots…",
        min_length=5,
        max_length=100,
        style=discord.TextStyle.short
    )
    description = discord.ui.TextInput(
        label="Description",
        placeholder="Explique en détail ce que tu demandes ou le problème rencontré…",
        min_length=20,
        max_length=1000,
        style=discord.TextStyle.long
    )
    commande = discord.ui.TextInput(
        label="Commande / Produit concerné (optionnel)",
        placeholder="Ex : Commande #1234, Pack VIP, etc.",
        required=False,
        max_length=100,
        style=discord.TextStyle.short
    )

    def __init__(self, category: discord.CategoryChannel):
        super().__init__()
        self.category = category

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild

        existing = discord.utils.get(guild.text_channels, name=f"ticket-{interaction.user.name.lower()}")
        if existing:
            await interaction.response.send_message(f"❌ Tu as déjà un ticket ouvert : {existing.mention}", ephemeral=True)
            return

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            interaction.user: discord.PermissionOverwrite(read_messages=True, send_messages=True),
            guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True)
        }
        channel = await guild.create_text_channel(
            name=f"ticket-{interaction.user.name}",
            category=self.category,
            overwrites=overwrites
        )

        embed = discord.Embed(
            title="🎫 Nouveau ticket",
            color=discord.Color.blurple(),
            timestamp=datetime.datetime.utcnow()
        )
        embed.set_author(name=str(interaction.user), icon_url=interaction.user.display_avatar.url)
        embed.add_field(name="📌 Sujet", value=self.sujet.value, inline=False)
        embed.add_field(name="📝 Description", value=self.description.value, inline=False)
        if self.commande.value:
            embed.add_field(name="🛒 Commande / Produit", value=self.commande.value, inline=False)
        embed.set_footer(text="Clique sur 🔒 pour fermer le ticket")
        await channel.send(content=interaction.user.mention, embed=embed, view=CloseTicketButton())
        await interaction.response.send_message(f"✅ Ton ticket a été créé : {channel.mention}", ephemeral=True)

        cfg = get_guild_config(str(guild.id))
        log_embed = discord.Embed(
            title="🎫 Ticket ouvert",
            description=f"{interaction.user.mention} a ouvert le ticket {channel.mention}",
            color=discord.Color.blurple(),
            timestamp=datetime.datetime.utcnow()
        )
        log_embed.add_field(name="Sujet", value=self.sujet.value, inline=False)
        log_embed.set_footer(text=f"ID : {interaction.user.id}")
        await send_log(guild, log_embed)


class TicketButton(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎫 Ouvrir un ticket", style=discord.ButtonStyle.primary, custom_id="open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        cfg = get_guild_config(str(guild.id))
        category_id = cfg.get("ticket_category")
        category = guild.get_channel(category_id) if category_id else None

        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(
                "❌ Catégorie de tickets non configurée. Un admin doit utiliser `/set-ticket-category`.",
                ephemeral=True
            )
            return

        await interaction.response.send_modal(TicketFormModal(category=category))


class CloseTicketButton(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔒 Fermer le ticket", style=discord.ButtonStyle.danger, custom_id="close_ticket")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        log_embed = discord.Embed(
            title="🔒 Ticket fermé",
            description=f"Le ticket **{interaction.channel.name}** a été fermé par {interaction.user.mention}.",
            color=discord.Color.red(),
            timestamp=datetime.datetime.utcnow()
        )
        log_embed.set_footer(text=f"ID : {interaction.user.id}")
        await send_log(interaction.guild, log_embed)

        await interaction.response.send_message("🔒 Fermeture du ticket dans 5 secondes...")
        await asyncio.sleep(5)
        await interaction.channel.delete()


@tree.command(name="ticket-panel", description="Envoie le panel pour créer un ticket")
@app_commands.checks.has_permissions(administrator=True)
async def ticket_panel(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎫 Support",
        description="Tu as besoin d'aide ? Clique sur le bouton ci-dessous pour ouvrir un ticket.\nUn membre du staff te répondra dès que possible.",
        color=discord.Color.blurple()
    )
    await interaction.channel.send(embed=embed, view=TicketButton())
    await interaction.response.send_message("✅ Panel envoyé !", ephemeral=True)


# ══════════════════════════════════════════
#         TRANSCRIPTS DE TICKETS
# ══════════════════════════════════════════
async def generate_transcript(channel: discord.TextChannel) -> str:
    """Génère un transcript HTML complet d'un salon ticket."""
    messages = []
    async for msg in channel.history(limit=None, oldest_first=True):
        messages.append(msg)

    guild = channel.guild
    now = datetime.datetime.utcnow().strftime("%d/%m/%Y à %H:%M UTC")

    rows = ""
    for msg in messages:
        ts = msg.created_at.strftime("%d/%m/%Y %H:%M")
        content = discord.utils.escape_mentions(msg.content) if msg.content else ""
        content = content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
        attachments = ""
        for att in msg.attachments:
            if att.content_type and att.content_type.startswith("image/"):
                attachments += f'<br><img src="{att.url}" style="max-width:300px;border-radius:4px;margin-top:4px;">'
            else:
                attachments += f'<br><a href="{att.url}" style="color:#00b0f4;">{att.filename}</a>'
        embeds_html = ""
        for emb in msg.embeds:
            emb_title = (emb.title or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            emb_desc = (emb.description or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
            color_hex = f"#{emb.color.value:06x}" if emb.color else "#5865f2"
            embeds_html += f'<div style="border-left:4px solid {color_hex};padding:6px 10px;margin-top:6px;background:#2f3136;border-radius:0 4px 4px 0;"><strong style="color:{color_hex};">{emb_title}</strong><br><span style="color:#dcddde;">{emb_desc}</span></div>'
        avatar_url = msg.author.display_avatar.url
        bot_badge = ' <span style="background:#5865f2;color:#fff;font-size:10px;padding:1px 5px;border-radius:3px;vertical-align:middle;">BOT</span>' if msg.author.bot else ""
        rows += f"""
        <div style="display:flex;gap:12px;padding:8px 16px;margin:2px 0;" onmouseover="this.style.background='#32353b'" onmouseout="this.style.background='transparent'">
            <img src="{avatar_url}" width="40" height="40" style="border-radius:50%;flex-shrink:0;margin-top:2px;">
            <div>
                <span style="font-weight:bold;color:#fff;">{msg.author.display_name}</span>{bot_badge}
                <span style="color:#72767d;font-size:12px;margin-left:8px;">{ts}</span>
                <div style="color:#dcddde;margin-top:2px;">{content}{attachments}{embeds_html}</div>
            </div>
        </div>"""

    html = f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>Transcript — #{channel.name}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: #36393f; color: #dcddde; font-family: 'Segoe UI', sans-serif; font-size: 14px; }}
  .header {{ background: #202225; padding: 16px 24px; border-bottom: 1px solid #2f3136; display: flex; align-items: center; gap: 12px; }}
  .header .channel {{ font-size: 20px; font-weight: bold; color: #fff; }}
  .header .meta {{ color: #72767d; font-size: 13px; margin-top: 2px; }}
  .messages {{ padding: 16px 0; }}
  a {{ color: #00b0f4; }}
</style>
</head>
<body>
<div class="header">
  <div>
    <div class="channel">🎫 #{channel.name}</div>
    <div class="meta">Serveur : {guild.name} &nbsp;|&nbsp; Généré le {now} &nbsp;|&nbsp; {len(messages)} messages</div>
  </div>
</div>
<div class="messages">{rows}
</div>
</body>
</html>"""
    return html


async def send_transcript_to_webhook(webhook_url: str, channel: discord.TextChannel, closed_by: discord.Member):
    """Génère et envoie le transcript au webhook sous forme de fichier HTML."""
    html_content = await generate_transcript(channel)
    filename = f"transcript-{channel.name}-{datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.html"

    file_bytes = html_content.encode("utf-8")
    import io
    file_obj = io.BytesIO(file_bytes)

    webhook = discord.Webhook.from_url(webhook_url, session=None)
    # On utilise requests pour envoyer le fichier au webhook directement
    payload = {
        "username": "Transcripts",
        "content": f"📄 **Transcript** du ticket `#{channel.name}`\nFermé par **{closed_by}** le {datetime.datetime.utcnow().strftime('%d/%m/%Y à %H:%M UTC')}"
    }
    files = {"file": (filename, file_bytes, "text/html")}
    requests.post(webhook_url, data=payload, files=files, timeout=30)


@bot.command(name="close")
async def close_ticket_command(ctx):
    """Commande +close : génère le transcript et ferme le ticket."""
    channel = ctx.channel
    guild = ctx.guild
    cfg = get_guild_config(str(guild.id))

    # Vérification : le salon doit être un ticket (commence par "ticket-")
    if not channel.name.startswith("ticket-"):
        await ctx.send("❌ Cette commande ne peut être utilisée que dans un salon ticket.", delete_after=5)
        return

    # Permissions : staff ou proprio du ticket
    is_staff = ctx.author.guild_permissions.manage_channels
    is_ticket_owner = channel.name == f"ticket-{ctx.author.name.lower()}"
    if not is_staff and not is_ticket_owner:
        await ctx.send("❌ Tu n'as pas la permission de fermer ce ticket.", delete_after=5)
        return

    await ctx.send("📄 Génération du transcript en cours...")

    # Envoi du transcript au webhook si configuré
    webhook_url = cfg.get("transcript_webhook")
    if webhook_url:
        try:
            await send_transcript_to_webhook(webhook_url, channel, ctx.author)
            await ctx.send("✅ Transcript envoyé au webhook !")
        except Exception as e:
            await ctx.send(f"⚠️ Erreur lors de l'envoi du transcript : `{e}`")
    else:
        await ctx.send("⚠️ Aucun webhook de transcript configuré (`/set-transcript-webhook`).")

    # Log de fermeture
    log_embed = discord.Embed(
        title="🔒 Ticket fermé",
        description=f"Le ticket **{channel.name}** a été fermé par {ctx.author.mention} via `+close`.",
        color=discord.Color.red(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {ctx.author.id}")
    await send_log(guild, log_embed)

    await ctx.send("🔒 Fermeture du ticket dans 5 secondes...")
    await asyncio.sleep(5)
    await channel.delete()


@bot.command(name="rename")
@commands.has_permissions(manage_channels=True)
async def rename_channel(ctx, *, nouveau_nom: str = None):
    """Commande +rename <nom> : renomme le salon actuel."""
    if not nouveau_nom:
        await ctx.send("❌ Indique un nom : `+rename <nouveau nom>`", delete_after=5)
        return

    # Nettoyage du nom (Discord : minuscules, tirets, pas d'espaces)
    nouveau_nom_clean = nouveau_nom.lower().strip().replace(" ", "-")
    ancien_nom = ctx.channel.name

    await ctx.channel.edit(name=nouveau_nom_clean)
    await ctx.send(f"✅ Salon renommé : **{ancien_nom}** → **{nouveau_nom_clean}**", delete_after=10)

    log_embed = discord.Embed(
        title="✏️ Salon renommé",
        description=f"{ctx.author.mention} a renommé le salon.",
        color=discord.Color.blurple(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.add_field(name="Avant", value=f"`{ancien_nom}`", inline=True)
    log_embed.add_field(name="Après", value=f"`{nouveau_nom_clean}`", inline=True)
    log_embed.set_footer(text=f"ID salon : {ctx.channel.id}")
    await send_log(ctx.guild, log_embed)


@rename_channel.error
async def rename_channel_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ Tu n'as pas la permission de renommer des salons.", delete_after=5)



class VouchModal(discord.ui.Modal, title="⭐ Laisser un avis"):
    note = discord.ui.TextInput(
        label="Note (1 à 5 étoiles)",
        placeholder="Tape un chiffre entre 1 et 5…",
        min_length=1,
        max_length=1,
        style=discord.TextStyle.short
    )
    commentaire = discord.ui.TextInput(
        label="Commentaire",
        placeholder="Décris ton expérience avec ce produit / service…",
        min_length=10,
        max_length=500,
        style=discord.TextStyle.long
    )

    def __init__(self, produit: str, channel_name: str):
        super().__init__()
        self.produit = produit
        self.channel_name = channel_name

    async def on_submit(self, interaction: discord.Interaction):
        # Validation de la note
        if not self.note.value.isdigit() or not (1 <= int(self.note.value) <= 5):
            await interaction.response.send_message("❌ La note doit être un chiffre entre **1** et **5**.", ephemeral=True)
            return

        note_int = int(self.note.value)
        etoiles = "⭐" * note_int + "✩" * (5 - note_int)
        couleur = [discord.Color.red(), discord.Color.orange(), discord.Color.yellow(),
                   discord.Color.green(), discord.Color.gold()][note_int - 1]

        guild = interaction.guild
        cfg = get_guild_config(str(guild.id))
        now = datetime.datetime.utcnow()

        # Embed du vouch
        embed = discord.Embed(
            title="⭐ Nouveau vouch !",
            color=couleur,
            timestamp=now
        )
        embed.set_author(name=str(interaction.user), icon_url=interaction.user.display_avatar.url)
        embed.add_field(name="🛒 Produit", value=self.produit, inline=True)
        embed.add_field(name="⭐ Note", value=f"{etoiles} ({note_int}/5)", inline=True)
        embed.add_field(name="💬 Commentaire", value=self.commentaire.value, inline=False)
        embed.set_footer(text=f"ID : {interaction.user.id} • Ticket : #{self.channel_name}")

        # Envoi dans le salon vouch du serveur (si configuré)
        vouch_channel_id = cfg.get("vouch_channel")
        vouch_channel = guild.get_channel(vouch_channel_id) if vouch_channel_id else None
        if vouch_channel:
            await vouch_channel.send(embed=embed)

        # Envoi au webhook vouch (si configuré)
        vouch_webhook = cfg.get("vouch_webhook")
        if vouch_webhook:
            try:
                payload = {
                    "username": "Vouches",
                    "avatar_url": str(interaction.user.display_avatar.url),
                    "embeds": [{
                        "title": "⭐ Nouveau vouch !",
                        "color": couleur.value,
                        "author": {
                            "name": str(interaction.user),
                            "icon_url": str(interaction.user.display_avatar.url)
                        },
                        "fields": [
                            {"name": "🛒 Produit", "value": self.produit, "inline": True},
                            {"name": "⭐ Note", "value": f"{etoiles} ({note_int}/5)", "inline": True},
                            {"name": "💬 Commentaire", "value": self.commentaire.value, "inline": False},
                        ],
                        "footer": {"text": f"ID : {interaction.user.id} • Ticket : #{self.channel_name}"},
                        "timestamp": now.isoformat()
                    }]
                }
                requests.post(vouch_webhook, json=payload, timeout=15)
            except Exception as e:
                print(f"[Vouch] Erreur webhook : {e}")

        await interaction.response.send_message(
            f"✅ Ton vouch **{etoiles}** a bien été enregistré, merci !",
            ephemeral=True
        )


@bot.command(name="vouches")
async def vouch_command(ctx):
    """Commande +vouches : ouvre le formulaire de vouch."""
    channel = ctx.channel
    guild = ctx.guild
    cfg = get_guild_config(str(guild.id))

    # Doit être dans un ticket
    if not channel.name.startswith("ticket-"):
        await ctx.send("❌ Tu ne peux laisser un vouch que depuis ton ticket.", delete_after=5)
        return

    # Doit être le propriétaire du ticket
    if channel.name.lower() != f"ticket-{ctx.author.name.lower()}":
        await ctx.send("❌ Tu ne peux pas laisser un vouch dans le ticket d'un autre.", delete_after=5)
        return

    # Récupère le sujet du ticket depuis le premier embed du salon
    produit = channel.name.replace("ticket-", "").replace("-", " ").title()
    async for msg in channel.history(limit=10, oldest_first=True):
        if msg.author == guild.me and msg.embeds:
            for field in msg.embeds[0].fields:
                if "sujet" in field.name.lower() or "produit" in field.name.lower():
                    produit = field.value
                    break
            break

    await ctx.message.delete()
    await ctx.author.send_modal if False else None  # dummy
    # On envoie le modal via une interaction factice — on doit passer par un bouton intermédiaire
    view = discord.ui.View(timeout=60)
    btn = discord.ui.Button(label="⭐ Laisser mon avis", style=discord.ButtonStyle.success)

    async def btn_callback(interaction: discord.Interaction):
        if interaction.user != ctx.author:
            await interaction.response.send_message("❌ Ce bouton n'est pas pour toi.", ephemeral=True)
            return
        await interaction.response.send_modal(VouchModal(produit=produit, channel_name=channel.name))

    btn.callback = btn_callback
    view.add_item(btn)
    msg = await ctx.send(
        f"{ctx.author.mention} Clique ci-dessous pour ouvrir le formulaire de vouch :",
        view=view,
        delete_after=120
    )


@tree.command(name="set-vouch-channel", description="Définit le salon où afficher les vouches")
@app_commands.describe(salon="Le salon texte pour les vouches")
@app_commands.checks.has_permissions(administrator=True)
async def set_vouch_channel(interaction: discord.Interaction, salon: discord.TextChannel):
    set_guild_value(str(interaction.guild.id), "vouch_channel", salon.id)
    await interaction.response.send_message(f"✅ Salon de vouches → {salon.mention}", ephemeral=True)


@tree.command(name="set-vouch-webhook", description="Définit le webhook où envoyer les vouches")
@app_commands.describe(url="L'URL du webhook Discord")
@app_commands.checks.has_permissions(administrator=True)
async def set_vouch_webhook(interaction: discord.Interaction, url: str):
    if not url.startswith("https://discord.com/api/webhooks/") and not url.startswith("https://discordapp.com/api/webhooks/"):
        await interaction.response.send_message("❌ URL de webhook invalide.", ephemeral=True)
        return
    set_guild_value(str(interaction.guild.id), "vouch_webhook", url)
    await interaction.response.send_message("✅ Webhook de vouches configuré !", ephemeral=True)


# ══════════════════════════════════════════
#              MODÉRATION
# ══════════════════════════════════════════
@tree.command(name="clear", description="Supprime des messages dans le salon")
@app_commands.describe(nombre="Nombre de messages à supprimer (max 100)")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, nombre: int):
    if nombre < 1 or nombre > 100:
        await interaction.response.send_message("❌ Entre un nombre entre 1 et 100.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=nombre)
    await interaction.followup.send(f"✅ **{len(deleted)}** messages supprimés.", ephemeral=True)

    log_embed = discord.Embed(
        title="🧹 Messages supprimés",
        description=f"**{len(deleted)}** messages supprimés dans {interaction.channel.mention} par {interaction.user.mention}.",
        color=discord.Color.orange(),
        timestamp=datetime.datetime.utcnow()
    )
    await send_log(interaction.guild, log_embed)


@tree.command(name="kick", description="Expulse un membre du serveur")
@app_commands.describe(membre="Le membre à expulser", raison="La raison de l'expulsion")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, membre: discord.Member, raison: str = "Aucune raison fournie"):
    if membre.top_role >= interaction.user.top_role:
        await interaction.response.send_message("❌ Tu ne peux pas expulser ce membre (rôle supérieur ou égal).", ephemeral=True)
        return
    await membre.kick(reason=raison)
    await interaction.response.send_message(f"✅ **{membre.name}** a été expulsé. Raison : {raison}", ephemeral=True)

    log_embed = discord.Embed(
        title="👢 Membre expulsé",
        description=f"**{membre.name}** expulsé par {interaction.user.mention}.\n**Raison :** {raison}",
        color=discord.Color.orange(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(interaction.guild, log_embed)


@tree.command(name="ban", description="Bannit un membre du serveur")
@app_commands.describe(membre="Le membre à bannir", raison="La raison du ban")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, membre: discord.Member, raison: str = "Aucune raison fournie"):
    if membre.top_role >= interaction.user.top_role:
        await interaction.response.send_message("❌ Tu ne peux pas bannir ce membre (rôle supérieur ou égal).", ephemeral=True)
        return
    await membre.ban(reason=raison)
    await interaction.response.send_message(f"✅ **{membre.name}** a été banni. Raison : {raison}", ephemeral=True)

    log_embed = discord.Embed(
        title="🔨 Membre banni",
        description=f"**{membre.name}** banni par {interaction.user.mention}.\n**Raison :** {raison}",
        color=discord.Color.dark_red(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(interaction.guild, log_embed)


@tree.command(name="mute", description="Rend muet un membre (timeout)")
@app_commands.describe(membre="Le membre à mute", duree="Durée en minutes", raison="Raison")
@app_commands.checks.has_permissions(moderate_members=True)
async def mute(interaction: discord.Interaction, membre: discord.Member, duree: int = 10, raison: str = "Aucune raison fournie"):
    if membre.top_role >= interaction.user.top_role:
        await interaction.response.send_message("❌ Tu ne peux pas mute ce membre.", ephemeral=True)
        return
    until = discord.utils.utcnow() + datetime.timedelta(minutes=duree)
    await membre.timeout(until, reason=raison)
    await interaction.response.send_message(f"✅ **{membre.name}** mute pour **{duree} min**. Raison : {raison}", ephemeral=True)

    log_embed = discord.Embed(
        title="🔇 Membre mute",
        description=f"**{membre.name}** mute par {interaction.user.mention} pour **{duree} min**.\n**Raison :** {raison}",
        color=discord.Color.gold(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(interaction.guild, log_embed)


@tree.command(name="unmute", description="Retire le mute d'un membre")
@app_commands.describe(membre="Le membre à unmute")
@app_commands.checks.has_permissions(moderate_members=True)
async def unmute(interaction: discord.Interaction, membre: discord.Member):
    await membre.timeout(None)
    await interaction.response.send_message(f"✅ **{membre.name}** n'est plus mute.", ephemeral=True)

    log_embed = discord.Embed(
        title="🔊 Membre unmute",
        description=f"**{membre.name}** unmute par {interaction.user.mention}.",
        color=discord.Color.green(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(interaction.guild, log_embed)


# ══════════════════════════════════════════
#         EMBED PERSONNALISÉ
# ══════════════════════════════════════════
@tree.command(name="embed", description="Crée un embed personnalisé")
@app_commands.describe(
    titre="Titre de l'embed",
    description="Description de l'embed",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.checks.has_permissions(administrator=True)
async def create_embed(interaction: discord.Interaction, titre: str, description: str, couleur: str = "5865F2", image: str = None):
    try:
        color = discord.Color(int(couleur.replace("#", ""), 16))
    except:
        color = discord.Color.blurple()
    embed = discord.Embed(title=titre, description=description, color=color, timestamp=datetime.datetime.utcnow())
    embed.set_footer(text=f"Par {interaction.user.name}")
    if image:
        embed.set_image(url=image)
    await interaction.channel.send(embed=embed)
    await interaction.response.send_message("✅ Embed envoyé !", ephemeral=True)


# ══════════════════════════════════════════
#              BACKUP
# ══════════════════════════════════════════
@tree.command(name="backup-create", description="Crée une backup complète du serveur")
@app_commands.checks.has_permissions(administrator=True)
async def backup_create(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    backup = {
        "name": guild.name,
        "date": str(datetime.datetime.utcnow()),
        "roles": [], "categories": [], "channels": []
    }
    for role in guild.roles:
        if role.name != "@everyone":
            backup["roles"].append({
                "name": role.name, "color": role.color.value,
                "hoist": role.hoist, "mentionable": role.mentionable,
                "permissions": role.permissions.value
            })
    for category in guild.categories:
        cat_data = {"name": category.name, "position": category.position, "channels": []}
        for channel in category.channels:
            cat_data["channels"].append({
                "name": channel.name, "type": str(channel.type),
                "position": channel.position, "topic": getattr(channel, "topic", None)
            })
        backup["categories"].append(cat_data)
    for channel in guild.channels:
        if channel.category is None:
            backup["channels"].append({
                "name": channel.name, "type": str(channel.type), "position": channel.position
            })
    filename = f"backup_{guild.id}_{datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=4)
    await interaction.followup.send(
        f"✅ Backup créée !\n📁 `{filename}`\n📊 **{len(backup['roles'])}** rôles | **{len(backup['categories'])}** catégories",
        ephemeral=True
    )


@tree.command(name="backup-list", description="Liste les backups disponibles")
@app_commands.checks.has_permissions(administrator=True)
async def backup_list(interaction: discord.Interaction):
    files = [f for f in os.listdir(".") if f.startswith(f"backup_{interaction.guild.id}")]
    if not files:
        await interaction.response.send_message("❌ Aucune backup trouvée.", ephemeral=True)
        return
    liste = "\n".join([f"• `{f}`" for f in files])
    embed = discord.Embed(title="📦 Backups disponibles", description=liste, color=discord.Color.blurple())
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ══════════════════════════════════════════
#         STATS MEMBRES (messages, commandes, vocal, events)
# ══════════════════════════════════════════
# stats = {guild_id: {user_id: {"messages", "commands", "voice" (secondes), "events", "events_by": {nom: n}}}}
stats = _read_json(STATS_FILE, {})
stats_dirty = False
voice_since = {}  # (guild_id, user_id) -> timestamp d'entrée en vocal


def mark_dirty():
    global stats_dirty
    stats_dirty = True


def save_stats():
    _write_json(STATS_FILE, stats)


def _user_stats(gid: str, uid: str) -> dict:
    u = stats.setdefault(gid, {}).setdefault(uid, {})
    u.setdefault("messages", 0)
    u.setdefault("commands", 0)
    u.setdefault("voice", 0)
    u.setdefault("events", 0)
    u.setdefault("events_by", {})
    return u


def _flush_voice(key, now: float):
    """Ajoute le temps écoulé de cette session vocale aux stats et repart de 'now'."""
    since = voice_since.get(key)
    if since is None:
        return
    gid, uid = key
    _user_stats(gid, uid)["voice"] += max(0, now - since)
    voice_since[key] = now
    mark_dirty()


def _seed_voice_sessions():
    """Au démarrage : prend en compte les gens déjà en vocal."""
    now = time.time()
    for guild in bot.guilds:
        for vc in guild.voice_channels:
            if vc == guild.afk_channel:
                continue
            for m in vc.members:
                if not m.bot:
                    voice_since.setdefault((str(guild.id), str(m.id)), now)


def _stat_value(gid: str, uid: str, key: str) -> float:
    base = stats.get(gid, {}).get(uid, {}).get(key, 0)
    if key == "voice" and (gid, uid) in voice_since:
        base += max(0, time.time() - voice_since[(gid, uid)])
    return base


def _leaderboard(gid: str, key: str):
    uids = set(stats.get(gid, {}).keys())
    if key == "voice":
        uids |= {u for (g, u) in voice_since if g == gid}
    rows = [(uid, _stat_value(gid, uid, key)) for uid in uids]
    rows = [r for r in rows if r[1] > 0]
    rows.sort(key=lambda r: r[1], reverse=True)
    return rows


def _rank_of(gid: str, uid: str, key: str):
    for i, (u, _) in enumerate(_leaderboard(gid, key), start=1):
        if u == uid:
            return i
    return None


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    parts = []
    if d:
        parts.append(f"{d}j")
    if h or d:
        parts.append(f"{h}h")
    parts.append(f"{m}min")
    return " ".join(parts)


def fmt_num(n) -> str:
    return f"{int(n):,}".replace(",", " ")


@bot.listen("on_message")
async def stats_on_message(message: discord.Message):
    if message.guild is None or message.author.bot:
        return
    _user_stats(str(message.guild.id), str(message.author.id))["messages"] += 1
    mark_dirty()


@bot.listen("on_app_command_completion")
async def stats_on_slash(interaction: discord.Interaction, command):
    if interaction.guild is None or interaction.user.bot:
        return
    _user_stats(str(interaction.guild.id), str(interaction.user.id))["commands"] += 1
    mark_dirty()


@bot.listen("on_command_completion")
async def stats_on_prefix(ctx: commands.Context):
    if ctx.guild is None or ctx.author.bot:
        return
    _user_stats(str(ctx.guild.id), str(ctx.author.id))["commands"] += 1
    mark_dirty()


@bot.listen("on_voice_state_update")
async def stats_on_voice(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.bot:
        return
    key = (str(member.guild.id), str(member.id))
    now = time.time()
    if key in voice_since:
        _flush_voice(key, now)
        if after.channel is None or after.channel == member.guild.afk_channel:
            voice_since.pop(key, None)
    if after.channel is not None and after.channel != member.guild.afk_channel:
        voice_since.setdefault(key, now)


@tasks.loop(seconds=30)
async def stats_save_loop():
    global stats_dirty
    if stats_dirty:
        stats_dirty = False
        save_stats()


@tasks.loop(seconds=60)
async def voice_tick_loop():
    now = time.time()
    for key in list(voice_since):
        _flush_voice(key, now)


@stats_save_loop.before_loop
@voice_tick_loop.before_loop
async def _before_stats_loops():
    await bot.wait_until_ready()


# ══════════════════════════════════════════
#         BOUTON "JE PARTICIPE" (sous les pings d'events)
# ══════════════════════════════════════════
class EventParticipateView(discord.ui.View):
    def __init__(self, count: int = 0):
        super().__init__(timeout=None)
        self.participate.label = f"Je participe ({count})" if count else "Je participe"

    @discord.ui.button(label="Je participe", emoji="✅", style=discord.ButtonStyle.success, custom_id="event_participate")
    async def participate(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid, uid, mid = str(interaction.guild.id), str(interaction.user.id), interaction.message.id
        config = load_config()
        entry = next((p for p in config.get(gid, {}).get("event_pending", []) if p["message_id"] == mid), None)
        if entry is None:
            await interaction.response.send_message("⏱️ Cet event est déjà terminé.", ephemeral=True)
            return

        parts = entry.setdefault("participants", [])
        st = _user_stats(gid, uid)
        by = st["events_by"]
        if uid in parts:  # 2e clic = on annule
            parts.remove(uid)
            st["events"] = max(0, st["events"] - 1)
            by[entry["name"]] = max(0, by.get(entry["name"], 0) - 1)
            if by[entry["name"]] == 0:
                by.pop(entry["name"], None)
            msg = f"❌ Participation retirée pour **{entry['name']}**."
        else:
            parts.append(uid)
            st["events"] += 1
            by[entry["name"]] = by.get(entry["name"], 0) + 1
            msg = f"✅ Participation enregistrée pour **{entry['name']}** !"
        save_config(config)
        mark_dirty()

        await interaction.response.edit_message(view=EventParticipateView(len(parts)))
        await interaction.followup.send(msg, ephemeral=True)


# ══════════════════════════════════════════
#         /infos-member et /classement
# ══════════════════════════════════════════
@tree.command(name="infos-member", description="Affiche les stats d'un membre (messages, commandes, vocal, events)")
@app_commands.describe(membre="Le membre à consulter (toi par défaut)")
async def infos_member(interaction: discord.Interaction, membre: discord.Member = None):
    membre = membre or interaction.user
    gid, uid = str(interaction.guild.id), str(membre.id)
    st = _user_stats(gid, uid)

    def rank(key):
        r = _rank_of(gid, uid, key)
        return f" · #{r}" if r else ""

    embed = discord.Embed(title=f"📊 Stats de {membre.display_name}", color=discord.Color.blurple())
    embed.set_thumbnail(url=membre.display_avatar.url)
    embed.add_field(name="💬 Messages", value=f"**{fmt_num(st['messages'])}**{rank('messages')}", inline=True)
    embed.add_field(name="⚡ Commandes", value=f"**{fmt_num(st['commands'])}**{rank('commands')}", inline=True)
    embed.add_field(name="🎙️ Temps en vocal", value=f"**{fmt_duration(_stat_value(gid, uid, 'voice'))}**{rank('voice')}", inline=True)
    embed.add_field(name="🏆 Events participés", value=f"**{fmt_num(st['events'])}**{rank('events')}", inline=True)
    if st["events_by"]:
        detail = "\n".join(f"• {name} : **{n}**" for name, n in sorted(st["events_by"].items(), key=lambda x: -x[1]))
        embed.add_field(name="📅 Détail des events", value=detail, inline=False)
    embed.set_footer(text=f"Membre depuis le {membre.joined_at.strftime('%d/%m/%Y')}" if membre.joined_at else "")
    await interaction.response.send_message(embed=embed)


CLASSEMENT_CATEGORIES = {
    "messages": ("💬 Messages", "messages", lambda v: f"{fmt_num(v)} msg"),
    "vocal":    ("🎙️ Temps en vocal", "voice", lambda v: fmt_duration(v)),
    "commandes": ("⚡ Commandes", "commands", lambda v: f"{fmt_num(v)} cmd"),
    "events":   ("🏆 Events", "events", lambda v: f"{fmt_num(v)} event{'s' if v > 1 else ''}"),
}


@tree.command(name="classement", description="Affiche le classement du serveur (le meilleur en haut)")
@app_commands.describe(categorie="Ce que tu veux classer")
@app_commands.choices(categorie=[
    app_commands.Choice(name="💬 Messages", value="messages"),
    app_commands.Choice(name="🎙️ Temps en vocal", value="vocal"),
    app_commands.Choice(name="⚡ Commandes", value="commandes"),
    app_commands.Choice(name="🏆 Events", value="events"),
])
async def classement(interaction: discord.Interaction, categorie: str = "messages"):
    titre, key, fmt = CLASSEMENT_CATEGORIES[categorie]
    gid = str(interaction.guild.id)
    rows = _leaderboard(gid, key)

    embed = discord.Embed(title=f"🏆 Classement — {titre}", color=discord.Color.gold())
    if not rows:
        embed.description = "Personne n'a encore de stats ici, lance la machine ! 🚀"
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (uid, value) in enumerate(rows[:10], start=1):
            prefix = medals[i - 1] if i <= 3 else f"`{i}.`"
            lines.append(f"{prefix} <@{uid}> — **{fmt(value)}**")
        embed.description = "\n".join(lines)
        me = str(interaction.user.id)
        my_rank = next((i for i, (u, _) in enumerate(rows, start=1) if u == me), None)
        if my_rank and my_rank > 10:
            embed.set_footer(text=f"Ta position : #{my_rank} — {fmt(rows[my_rank - 1][1])}")
        elif not my_rank:
            embed.set_footer(text="Tu n'es pas encore classé.")
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


# ══════════════════════════════════════════
#         EVENT PING (agenda automatique)
# ══════════════════════════════════════════
EVENT_TZ = ZoneInfo("Europe/Paris")

# days : None = tous les jours, sinon liste (0=lundi ... 6=dimanche)
# start / end : (heure, minute)
EVENTS = [
    {"name": "Boss",      "days": None, "start": (1, 0),   "end": (1, 30)},
    {"name": "Boss",      "days": None, "start": (18, 0),  "end": (18, 30)},
    {"name": "Farm",      "days": None, "start": (20, 30), "end": (20, 45)},
    {"name": "Totem",     "days": [2],  "start": (21, 0),  "end": (22, 0)},    # mercredi
    {"name": "KOTH",      "days": [5],  "start": (21, 30), "end": (22, 0)},    # samedi
]

EVENT_REMINDER_MIN = 5  # rappel envoyé X minutes avant le début

event_sent_keys = set()


def _add_pending(guild_id: str, entry: dict):
    config = load_config()
    config.setdefault(guild_id, {}).setdefault("event_pending", []).append(entry)
    save_config(config)


def _remove_pending(guild_id: str, message_id: int):
    config = load_config()
    g = config.get(guild_id, {})
    g["event_pending"] = [p for p in g.get("event_pending", []) if p["message_id"] != message_id]
    save_config(config)


def _get_pending(guild_id: str, message_id: int):
    for p in load_config().get(guild_id, {}).get("event_pending", []):
        if p["message_id"] == message_id:
            return p
    return None


async def _finish_event_ping(guild: discord.Guild, guild_id: str, p: dict):
    """Édite le message (au lieu de le supprimer) : plus de ping, plus de bouton."""
    channel = guild.get_channel(p["channel_id"])
    if channel is None:
        _remove_pending(guild_id, p["message_id"])
        return
    fresh = _get_pending(guild_id, p["message_id"]) or p
    n = len(fresh.get("participants", []))
    text = f"✅ **{p['name']}** terminé ({p['label']})"
    if n:
        text += f" · 👥 {n} participant{'s' if n > 1 else ''}"
    try:
        msg = await channel.fetch_message(p["message_id"])
        await msg.edit(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.Forbidden):
        pass  # message supprimé ou inaccessible : on abandonne
    except discord.HTTPException:
        return  # erreur temporaire : on réessaiera au prochain tour
    _remove_pending(guild_id, p["message_id"])


@tasks.loop(seconds=20)
async def event_ping_loop():
    now = datetime.datetime.now(EVENT_TZ)
    if len(event_sent_keys) > 200:
        event_sent_keys.clear()

    for gid, cfg in list(load_config().items()):
        guild = bot.get_guild(int(gid))
        if not guild:
            continue

        # 1. Events terminés → on enlève le ping du message
        for p in list(cfg.get("event_pending", [])):
            if now.timestamp() >= p["end_ts"]:
                await _finish_event_ping(guild, gid, p)

        # 2. Events qui démarrent → on ping le rôle
        role = guild.get_role(cfg.get("event_ping_role") or 0)
        channel = guild.get_channel(cfg.get("event_ping_channel") or 0)
        if not role or not channel:
            continue

        pending_keys = {p["key"] for p in cfg.get("event_pending", [])}
        for ev in EVENTS:
            if ev["days"] is not None and now.weekday() not in ev["days"]:
                continue
            sh, sm = ev["start"]
            eh, em = ev["end"]
            start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            remind_at = start - datetime.timedelta(minutes=EVENT_REMINDER_MIN)
            if not (0 <= (now - remind_at).total_seconds() < 60):
                continue

            key = f"{gid}-{now.date().isoformat()}-{ev['name']}-{sh:02d}{sm:02d}"
            if key in event_sent_keys or key in pending_keys:
                continue
            event_sent_keys.add(key)

            end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            label = f"{sh:02d}h{sm:02d} → {eh:02d}h{em:02d}"
            try:
                msg = await channel.send(
                    f"{role.mention} 🔔 **{ev['name']}** commence dans **{EVENT_REMINDER_MIN} min** ! ({label})\n"
                    f"*Clique sur le bouton pour confirmer ta participation.*",
                    view=EventParticipateView(),
                    allowed_mentions=discord.AllowedMentions(roles=[role])
                )
            except discord.HTTPException as e:
                print(f"[EventPing] Envoi impossible dans {guild.name} : {e}")
                continue
            _add_pending(gid, {
                "key": key, "name": ev["name"], "label": label,
                "channel_id": channel.id, "message_id": msg.id,
                "end_ts": end.timestamp(), "participants": [],
            })


@event_ping_loop.before_loop
async def _before_event_ping_loop():
    await bot.wait_until_ready()


@tree.command(name="set-event-ping", description="Définit le rôle et le salon pour les pings d'events (Boss, Totem...)")
@app_commands.describe(role="Le rôle à ping lors des events", salon="Le salon où envoyer les pings")
@app_commands.checks.has_permissions(administrator=True)
async def set_event_ping(interaction: discord.Interaction, role: discord.Role, salon: discord.TextChannel):
    gid = str(interaction.guild.id)
    set_guild_value(gid, "event_ping_role", role.id)
    set_guild_value(gid, "event_ping_channel", salon.id)
    await interaction.response.send_message(
        f"✅ Les events seront annoncés dans {salon.mention} avec le ping {role.mention}.",
        ephemeral=True
    )


@tree.command(name="event-ping-off", description="Désactive les pings d'events")
@app_commands.checks.has_permissions(administrator=True)
async def event_ping_off(interaction: discord.Interaction):
    gid = str(interaction.guild.id)
    set_guild_value(gid, "event_ping_role", None)
    set_guild_value(gid, "event_ping_channel", None)
    await interaction.response.send_message("✅ Pings d'events désactivés.", ephemeral=True)


# ══════════════════════════════════════════
#         GESTION DES ERREURS
# ══════════════════════════════════════════
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("❌ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ Erreur : {str(error)}", ephemeral=True)


# ══════════════════════════════════════════
#              LANCEMENT
# ══════════════════════════════════════════
def _save_on_exit(*_):
    now = time.time()
    for key in list(voice_since):
        _flush_voice(key, now)
    save_stats()
    sys.exit(0)


signal.signal(signal.SIGTERM, _save_on_exit)

bot.run(TOKEN)
