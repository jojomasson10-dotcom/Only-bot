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
import random
import re
import base64
from collections import deque
from zoneinfo import ZoneInfo

import aiohttp
import requests

try:
    import psutil  # stats CPU / RAM de /statut
except ImportError:
    psutil = None

# ══════════════════════════════════════════
#              CONFIGURATION
# ══════════════════════════════════════════
TOKEN = os.environ.get("DISCORD_TOKEN")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

# help_command=None : on remplace l'aide par défaut de discord.py par la nôtre
# strip_after_prefix : « ! help » marche aussi bien que « !help »
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None,
                   case_insensitive=True, strip_after_prefix=True)
tree = bot.tree

# Dossier de données. Sur Railway, il suffit d'attacher un Volume au service du bot :
# Railway fournit alors RAILWAY_VOLUME_MOUNT_PATH tout seul et le bot écrit dedans.
# Sans Volume, TOUT est effacé à chaque redéploiement (même si DATA_DIR est défini).
def _choose_data_dir() -> str:
    wanted = (os.environ.get("DATA_DIR") or "").strip()
    volume = (os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    if volume:
        root = os.path.abspath(volume)
        if wanted and (os.path.abspath(wanted) + os.sep).startswith(root.rstrip(os.sep) + os.sep):
            return wanted
        return volume
    return wanted or "."


DATA_DIR = _choose_data_dir()
os.makedirs(DATA_DIR, exist_ok=True)


def storage_status():
    """(ok, message) : est-ce que les données survivent à un redéploiement ?"""
    on_railway = any(k.startswith("RAILWAY_") for k in os.environ)
    if os.environ.get("RAILWAY_VOLUME_MOUNT_PATH"):
        return True, f"Volume Railway actif (`{DATA_DIR}`)"
    if on_railway:
        return False, "Aucun Volume Railway attaché : tout sera PERDU au prochain redéploiement"
    return True, f"Dossier local (`{os.path.abspath(DATA_DIR)}`)"


CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
STATS_FILE = os.path.join(DATA_DIR, "stats.json")
GIVEAWAYS_FILE = os.path.join(DATA_DIR, "giveaways.json")
RANKUPS_FILE = os.path.join(DATA_DIR, "rankups.json")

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

def parse_couleur(couleur: str, defaut: discord.Color) -> discord.Color:
    """Couleur hex (avec ou sans #). Si elle est vide ou invalide : couleur par défaut."""
    texte = (couleur or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", texte):
        return discord.Color(int(texte, 16))
    return defaut


def url_valide(url: str) -> bool:
    return bool(re.match(r"https?://\S+$", (url or "").strip()))


URL_INVALIDE = "❌ Le lien de l'image est invalide, il doit commencer par `https://`."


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
    bot.add_view(GiveawayView())
    await tree.sync()
    print(f"✅ Bot connecté en tant que {bot.user}")
    print(f"📡 Serveurs : {len(bot.guilds)}")
    if not getattr(bot, "pont_myzo_lance", False):  # on_ready peut se répéter : un seul thread
        bot.pont_myzo_lance = True
        threading.Thread(target=_myzo_web_bridge_loop, daemon=True).start()
    if not event_ping_loop.is_running():
        event_ping_loop.start()
    if not stats_save_loop.is_running():
        stats_save_loop.start()
    if not voice_tick_loop.is_running():
        voice_tick_loop.start()
    if not giveaway_loop.is_running():
        giveaway_loop.start()
    for guild in bot.guilds:  # rattrape les changements faits pendant que le bot était éteint
        effectif_a_jour.discard(guild.id)
    if not effectif_loop.is_running():
        effectif_loop.start()
    if not mesure_loop.is_running():
        mesure_loop.start()
    _seed_voice_sessions()
    ok, message = storage_status()
    print(f"{'💾' if ok else '⚠️'} {message}")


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
    auto = cfg.get("automod", {})
    liens_txt = {"off": "off", "invitations": "invitations", "tous": "tous les liens"}.get(auto.get("liens", "off"), "off")
    embed.add_field(
        name="🛡️ AutoMod",
        value=f"Liens : **{liens_txt}** · Spam : **{'on' if auto.get('spam') else 'off'}**",
        inline=True
    )
    ok, message = storage_status()
    embed.add_field(name="💾 Sauvegarde", value=f"{'✅' if ok else '⚠️'} {message}", inline=False)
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

    try:
        await _envoyer_dm_depart(member)
    except Exception as e:  # un souci de MP ne doit jamais casser le reste
        print(f"[DM départ] {e!r}")


# ══════════════════════════════════════════
#         LOGS — MESSAGES
# ══════════════════════════════════════════
@bot.event
async def on_message_delete(message):
    if message.author.bot or message.id in messages_non_logues:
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
    """Commande !close : génère le transcript et ferme le ticket."""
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
        description=f"Le ticket **{channel.name}** a été fermé par {ctx.author.mention} via `!close`.",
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
    """Commande !rename <nom> : renomme le salon actuel."""
    if not nouveau_nom:
        await ctx.send("❌ Indique un nom : `!rename <nouveau nom>`", delete_after=5)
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
    """Commande !vouches : ouvre le formulaire de vouch."""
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
    add_sanction(interaction.guild.id, membre.id, "kick", interaction.user.id, raison)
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
    add_sanction(interaction.guild.id, membre.id, "ban", interaction.user.id, raison)
    await interaction.response.send_message(f"✅ **{membre.name}** a été banni. Raison : {raison}", ephemeral=True)

    log_embed = discord.Embed(
        title="🔨 Membre banni",
        description=f"**{membre.name}** banni par {interaction.user.mention}.\n**Raison :** {raison}",
        color=discord.Color.dark_red(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(interaction.guild, log_embed)


async def _bannis_autocomplete(interaction: discord.Interaction, current: str):
    """Propose les utilisateurs bannis pendant que tu tapes (nom ou ID)."""
    try:
        resultats = []
        async for entry in interaction.guild.bans(limit=1000):
            u = entry.user
            if current.lower() in u.name.lower() or current in str(u.id):
                resultats.append(app_commands.Choice(name=f"{u.name} ({u.id})"[:100], value=str(u.id)))
            if len(resultats) >= 25:
                break
        return resultats
    except (discord.Forbidden, discord.HTTPException):
        return []


@tree.command(name="unban", description="Débannit un utilisateur")
@app_commands.describe(utilisateur="L'utilisateur banni (choisis dans la liste ou colle son ID)", raison="La raison du débannissement")
@app_commands.autocomplete(utilisateur=_bannis_autocomplete)
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, utilisateur: str, raison: str = "Aucune raison fournie"):
    if not utilisateur.strip().isdigit():
        await interaction.response.send_message("❌ Choisis un utilisateur dans la liste ou donne son **ID**.", ephemeral=True)
        return
    try:
        user = await bot.fetch_user(int(utilisateur.strip()))
        await interaction.guild.unban(user, reason=f"{raison} (par {interaction.user})")
    except discord.NotFound:
        await interaction.response.send_message("❌ Cet utilisateur n'est pas banni (ou l'ID est introuvable).", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.response.send_message("❌ Il me manque la permission « Bannir des membres ».", ephemeral=True)
        return

    add_sanction(interaction.guild.id, user.id, "unban", interaction.user.id, raison)
    await interaction.response.send_message(f"✅ **{user.name}** a été débanni. Raison : {raison}", ephemeral=True)

    log_embed = discord.Embed(
        title="✅ Membre débanni",
        description=f"**{user.name}** débanni par {interaction.user.mention}.\n**Raison :** {raison}",
        color=discord.Color.green(),
        timestamp=datetime.datetime.utcnow()
    )
    log_embed.set_footer(text=f"ID : {user.id}")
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
    add_sanction(interaction.guild.id, membre.id, "mute", interaction.user.id, f"{raison} ({duree} min)")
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
#   MODÉRATION AVANCÉE : warns, historique, ban par ID, AutoMod
# ══════════════════════════════════════════
SANCTIONS_FILE = os.path.join(DATA_DIR, "sanctions.json")
# {guild_id: [ {id, user, type, par, raison, ts, actif(warn seulement)} ]}
sanctions = _read_json(SANCTIONS_FILE, {})
SANCTIONS_MAX = 3000  # historique conservé par serveur

# Sanctions automatiques selon le nombre de warns ACTIFS : (nombre de warns, action, minutes)
WARN_PALIERS = [
    (3, "mute", 60),   # 3 warns → mute 1 h
    (5, "kick", 0),    # 5 warns → expulsion
    (7, "ban", 0),     # 7 warns → ban
]

TYPES_SANCTION = {
    "warn":  ("⚠️", "Avertissement"),
    "mute":  ("🔇", "Mute"),
    "kick":  ("👢", "Expulsion"),
    "ban":   ("🔨", "Ban"),
    "unban": ("✅", "Débannissement"),
}


def add_sanction(guild_id, user_id, type_: str, par_id, raison: str = None) -> dict:
    liste = sanctions.setdefault(str(guild_id), [])
    entry = {
        "id": (liste[-1]["id"] + 1) if liste else 1,
        "user": int(user_id), "type": type_, "par": int(par_id),
        "raison": raison or "Aucune raison fournie", "ts": time.time(),
    }
    if type_ == "warn":
        entry["actif"] = True
    liste.append(entry)
    del liste[:-SANCTIONS_MAX]
    _write_json(SANCTIONS_FILE, sanctions)
    return entry


def warns_actifs(guild_id, user_id) -> list:
    return [s for s in sanctions.get(str(guild_id), [])
            if s["user"] == int(user_id) and s["type"] == "warn" and s.get("actif")]


async def _sanction_auto(guild: discord.Guild, membre: discord.Member, type_: str, minutes: int, raison: str):
    """Applique la sanction d'un palier. Renvoie un texte décrivant ce qui s'est passé."""
    try:
        if type_ == "mute":
            await membre.timeout(discord.utils.utcnow() + datetime.timedelta(minutes=minutes), reason=raison)
            texte = f"mute de {minutes} min"
        elif type_ == "kick":
            await membre.kick(reason=raison)
            texte = "expulsion"
        else:
            await membre.ban(reason=raison)
            texte = "ban"
    except (discord.Forbidden, discord.HTTPException):
        return f"⚠️ Sanction automatique ({type_}) impossible : permissions ou rôle insuffisant."
    add_sanction(guild.id, membre.id, type_, guild.me.id, raison)
    return f"{TYPES_SANCTION[type_][0]} Sanction automatique : {texte}"


async def appliquer_warn(guild: discord.Guild, membre: discord.Member, par_id: int, raison: str):
    """Ajoute un warn, prévient le membre en MP, applique le palier éventuel et logue."""
    entry = add_sanction(guild.id, membre.id, "warn", par_id, raison)
    nb = len(warns_actifs(guild.id, membre.id))

    try:  # MP avant une éventuelle expulsion/ban
        await membre.send(embed=discord.Embed(
            title=f"⚠️ Avertissement sur {guild.name}",
            description=f"**Raison :** {raison}\nTu as **{nb}** avertissement{'s' if nb > 1 else ''} actif{'s' if nb > 1 else ''}.",
            color=discord.Color.orange()
        ))
    except (discord.Forbidden, discord.HTTPException):
        pass  # MP fermés

    action = None
    for seuil, type_, minutes in WARN_PALIERS:
        if nb == seuil:
            action = await _sanction_auto(guild, membre, type_, minutes, f"{nb} avertissements atteints")

    log_embed = discord.Embed(
        title=f"⚠️ Avertissement #{entry['id']}",
        description=f"{membre.mention} (`{membre.name}`) averti par <@{par_id}>.\n**Raison :** {raison}",
        color=discord.Color.orange(), timestamp=discord.utils.utcnow()
    )
    log_embed.add_field(name="Total actif", value=str(nb), inline=True)
    if action:
        log_embed.add_field(name="Action", value=action, inline=False)
    log_embed.set_footer(text=f"ID : {membre.id}")
    await send_log(guild, log_embed)
    return entry, nb, action


# ───────────────────────── /warn, /warns, /unwarn, /clear-warns ─────────────────────────
def _peut_sanctionner(interaction: discord.Interaction, membre: discord.Member):
    """Renvoie un message d'erreur ou None."""
    if membre.bot:
        return "Tu ne peux pas sanctionner un bot."
    if membre.id == interaction.user.id:
        return "Tu ne peux pas te sanctionner toi-même."
    if interaction.user.id != interaction.guild.owner_id and membre.top_role >= interaction.user.top_role:
        return "Tu ne peux pas sanctionner ce membre (rôle supérieur ou égal au tien)."
    return None


@tree.command(name="warn", description="Donne un avertissement à un membre")
@app_commands.describe(membre="Le membre à avertir", raison="La raison de l'avertissement")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, membre: discord.Member, raison: app_commands.Range[str, 1, 500]):
    erreur = _peut_sanctionner(interaction, membre)
    if erreur:
        await interaction.response.send_message(f"❌ {erreur}", ephemeral=True)
        return
    await interaction.response.defer()
    entry, nb, action = await appliquer_warn(interaction.guild, membre, interaction.user.id, raison)
    embed = discord.Embed(
        title=f"⚠️ Avertissement #{entry['id']}",
        description=f"{membre.mention} a reçu un avertissement.\n**Raison :** {raison}",
        color=discord.Color.orange(), timestamp=discord.utils.utcnow()
    )
    embed.add_field(name="Avertissements actifs", value=str(nb), inline=True)
    if action:
        embed.add_field(name="Action", value=action, inline=False)
    embed.set_footer(text=f"Par {interaction.user.display_name}")
    await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="warns", description="Affiche les avertissements actifs d'un membre")
@app_commands.describe(membre="Le membre à consulter")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def warns(interaction: discord.Interaction, membre: discord.Member):
    liste = warns_actifs(interaction.guild.id, membre.id)
    embed = discord.Embed(title=f"⚠️ Avertissements de {membre.display_name}", color=discord.Color.orange())
    embed.set_thumbnail(url=membre.display_avatar.url)
    if not liste:
        embed.description = "Aucun avertissement actif. ✅"
    else:
        lignes = [f"`#{w['id']}` <t:{int(w['ts'])}:d> par <@{w['par']}>\n┗ {w['raison'][:200]}" for w in liste[-15:]]
        embed.description = "\n".join(lignes)
        embed.set_footer(text=f"{len(liste)} avertissement(s) actif(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="unwarn", description="Retire un avertissement précis (par son numéro)")
@app_commands.describe(numero="Le numéro de l'avertissement (visible dans /warns)")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def unwarn(interaction: discord.Interaction, numero: int):
    for s in sanctions.get(str(interaction.guild.id), []):
        if s["id"] == numero and s["type"] == "warn":
            if not s.get("actif"):
                await interaction.response.send_message("❌ Cet avertissement est déjà retiré.", ephemeral=True)
                return
            s["actif"] = False
            _write_json(SANCTIONS_FILE, sanctions)
            await interaction.response.send_message(f"✅ Avertissement **#{numero}** retiré.", ephemeral=True)
            await send_log(interaction.guild, discord.Embed(
                title="✅ Avertissement retiré",
                description=f"#{numero} de <@{s['user']}> retiré par {interaction.user.mention}.",
                color=discord.Color.green(), timestamp=discord.utils.utcnow()))
            return
    await interaction.response.send_message("❌ Avertissement introuvable.", ephemeral=True)


@tree.command(name="clear-warns", description="Retire tous les avertissements actifs d'un membre")
@app_commands.describe(membre="Le membre")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def clear_warns(interaction: discord.Interaction, membre: discord.Member):
    liste = warns_actifs(interaction.guild.id, membre.id)
    for w in liste:
        w["actif"] = False
    if liste:
        _write_json(SANCTIONS_FILE, sanctions)
    await interaction.response.send_message(f"✅ **{len(liste)}** avertissement(s) retiré(s) pour {membre.mention}.",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# ───────────────────────── /historique ─────────────────────────
@tree.command(name="historique", description="Affiche l'historique des sanctions d'un utilisateur")
@app_commands.describe(utilisateur="L'utilisateur (même s'il a quitté le serveur)")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def historique(interaction: discord.Interaction, utilisateur: discord.User):
    rows = [s for s in sanctions.get(str(interaction.guild.id), []) if s["user"] == utilisateur.id]
    embed = discord.Embed(title=f"📜 Historique de {utilisateur.name}", color=discord.Color.blurple(),
                          timestamp=discord.utils.utcnow())
    embed.set_thumbnail(url=utilisateur.display_avatar.url)
    if not rows:
        embed.description = "Aucune sanction enregistrée. ✅"
    else:
        resume = " · ".join(f"{ico} {sum(1 for s in rows if s['type'] == t)}"
                            for t, (ico, _) in TYPES_SANCTION.items() if any(s["type"] == t for s in rows))
        lignes = []
        for s in reversed(rows[-15:]):
            ico, nom = TYPES_SANCTION.get(s["type"], ("•", s["type"]))
            annule = " *(retiré)*" if s["type"] == "warn" and not s.get("actif") else ""
            lignes.append(f"{ico} **{nom}** `#{s['id']}` <t:{int(s['ts'])}:d> par <@{s['par']}>{annule}\n┗ {s['raison'][:150]}")
        embed.description = f"{resume}\n\n" + "\n".join(lignes)
        if len(rows) > 15:
            embed.set_footer(text=f"15 dernières sanctions sur {len(rows)}")
    await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# ───────────────────────── /ban-id ─────────────────────────
@tree.command(name="ban-id", description="Bannit un utilisateur par son ID (même s'il n'est pas/plus sur le serveur)")
@app_commands.describe(identifiant="L'ID Discord de l'utilisateur", raison="La raison du ban",
                       supprimer_messages="Supprimer ses messages des X derniers jours (0 à 7)")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def ban_id(interaction: discord.Interaction, identifiant: str, raison: str = "Aucune raison fournie",
                 supprimer_messages: app_commands.Range[int, 0, 7] = 0):
    guild = interaction.guild
    if not identifiant.strip().isdigit():
        await interaction.response.send_message("❌ L'ID doit être un nombre (clic droit sur l'utilisateur → Copier l'identifiant).", ephemeral=True)
        return
    uid = int(identifiant.strip())
    if uid in (interaction.user.id, bot.user.id, guild.owner_id):
        await interaction.response.send_message("❌ Tu ne peux pas bannir cet utilisateur.", ephemeral=True)
        return
    membre = guild.get_member(uid)
    if membre and interaction.user.id != guild.owner_id and membre.top_role >= interaction.user.top_role:
        await interaction.response.send_message("❌ Tu ne peux pas bannir ce membre (rôle supérieur ou égal).", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    try:
        user = await bot.fetch_user(uid)
    except discord.NotFound:
        await interaction.followup.send("❌ Aucun utilisateur Discord avec cet ID.", ephemeral=True)
        return
    try:
        await guild.fetch_ban(user)
        await interaction.followup.send(f"❌ **{user.name}** est déjà banni.", ephemeral=True)
        return
    except discord.NotFound:
        pass  # pas banni : on continue
    try:
        await guild.ban(user, reason=f"{raison} (par {interaction.user})",
                        delete_message_seconds=supprimer_messages * 86400)
    except discord.Forbidden:
        await interaction.followup.send("❌ Je ne peux pas bannir cet utilisateur (permission ou hiérarchie des rôles).", ephemeral=True)
        return

    add_sanction(guild.id, uid, "ban", interaction.user.id, raison)
    await interaction.followup.send(f"✅ **{user.name}** (`{uid}`) a été banni. Raison : {raison}", ephemeral=True)
    log_embed = discord.Embed(
        title="🔨 Membre banni (par ID)",
        description=f"**{user.name}** banni par {interaction.user.mention}.\n**Raison :** {raison}",
        color=discord.Color.dark_red(), timestamp=discord.utils.utcnow()
    )
    log_embed.set_footer(text=f"ID : {uid}")
    await send_log(guild, log_embed)


# ═══════════════════════════ AUTOMOD : anti-liens + anti-spam ═══════════════════════════
URL_RE = re.compile(r"(?:https?://|www\.)([^\s/<>]+)", re.I)
INVITE_RE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/[\w-]+", re.I)

SPAM_MESSAGES, SPAM_SECONDS = 5, 6     # 5 messages en 6 s
SPAM_DOUBLONS, DOUBLONS_SECONDS = 3, 20  # 3 messages identiques en 20 s
SPAM_MENTIONS = 6                       # 6 mentions dans un seul message
SPAM_TIMEOUT_MIN = 5                    # durée du mute automatique

msg_history = {}       # (guild_id, user_id) -> deque[(timestamp, contenu)]
_automod_cache = {}    # guild_id -> config automod (évite de relire le disque à chaque message)


def get_automod(gid: str) -> dict:
    if gid not in _automod_cache:
        _automod_cache[gid] = dict(get_guild_config(gid).get("automod", {}))
    return _automod_cache[gid]


def _automod_exempt(membre: discord.Member) -> bool:
    perms = membre.guild_permissions
    return perms.administrator or perms.manage_messages


def _lien_interdit(texte: str, auto: dict) -> bool:
    mode = auto.get("liens", "off")
    if mode == "off":
        return False
    if INVITE_RE.search(texte):
        return True
    if mode == "tous":
        autorises = [d.lower() for d in auto.get("domaines", [])]
        for hote in URL_RE.findall(texte):
            hote = hote.lower().split(":")[0]
            if not any(hote == d or hote.endswith("." + d) for d in autorises):
                return True
    return False


def _detecter_spam(message: discord.Message):
    if len(msg_history) > 5000:
        msg_history.clear()
    now = time.time()
    contenu = message.content.strip().lower()
    h = msg_history.setdefault((message.guild.id, message.author.id), deque(maxlen=20))
    h.append((now, contenu))
    if len(message.mentions) + len(message.role_mentions) >= SPAM_MENTIONS:
        return "Mentions en masse"
    if sum(1 for t, _ in h if now - t <= SPAM_SECONDS) >= SPAM_MESSAGES:
        return "Spam de messages"
    if contenu and sum(1 for t, c in h if now - t <= DOUBLONS_SECONDS and c == contenu) >= SPAM_DOUBLONS:
        return "Messages répétés"
    return None


async def _punir_automod(message: discord.Message, raison: str, minutes: int = 0):
    membre, guild = message.author, message.guild
    if minutes:
        try:
            await membre.timeout(discord.utils.utcnow() + datetime.timedelta(minutes=minutes), reason=f"AutoMod : {raison}")
        except (discord.Forbidden, discord.HTTPException):
            pass
    _, nb, _ = await appliquer_warn(guild, membre, bot.user.id, f"[AutoMod] {raison}")
    try:
        await message.channel.send(f"🛡️ {membre.mention} : **{raison}** (avertissement {nb})",
                                   delete_after=8, allowed_mentions=discord.AllowedMentions(users=[membre]))
    except discord.HTTPException:
        pass


@bot.listen("on_message")
async def automod_on_message(message: discord.Message):
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
        return
    auto = get_automod(str(message.guild.id))
    if not auto or _automod_exempt(message.author):
        return

    if _lien_interdit(message.content, auto):
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden):
            pass
        await _punir_automod(message, "Lien non autorisé")
        return

    if auto.get("spam"):
        raison = _detecter_spam(message)
        if raison:
            msg_history.pop((message.guild.id, message.author.id), None)
            try:  # supprime ses derniers messages
                await message.channel.purge(
                    limit=30,
                    check=lambda m: m.author.id == message.author.id
                    and (discord.utils.utcnow() - m.created_at).total_seconds() < 30)
            except (discord.Forbidden, discord.HTTPException):
                pass
            await _punir_automod(message, raison, minutes=SPAM_TIMEOUT_MIN)


@tree.command(name="automod", description="Configure l'anti-liens et l'anti-spam")
@app_commands.describe(
    liens="Que faire des liens",
    spam="Active ou désactive l'anti-spam",
    domaine="Domaine autorisé à ajouter/retirer de la liste (ex: tenor.com) — utile avec « Tous les liens »"
)
@app_commands.choices(liens=[
    app_commands.Choice(name="Désactivé", value="off"),
    app_commands.Choice(name="Bloquer les invitations Discord", value="invitations"),
    app_commands.Choice(name="Bloquer tous les liens", value="tous"),
])
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def automod(interaction: discord.Interaction, liens: str = None, spam: bool = None, domaine: str = None):
    gid = str(interaction.guild.id)
    auto = dict(get_automod(gid))
    note = ""
    if liens:
        auto["liens"] = liens
    if spam is not None:
        auto["spam"] = spam
    if domaine:
        d = re.sub(r"^https?://", "", domaine.strip().lower()).removeprefix("www.").split("/")[0]
        autorises = auto.setdefault("domaines", [])
        if d in autorises:
            autorises.remove(d)
            note = f"\n➖ `{d}` retiré de la liste des domaines autorisés."
        else:
            autorises.append(d)
            note = f"\n➕ `{d}` ajouté à la liste des domaines autorisés."
    set_guild_value(gid, "automod", auto)
    _automod_cache[gid] = auto

    noms = {"off": "❌ Désactivé", "invitations": "🔗 Invitations Discord bloquées", "tous": "🚫 Tous les liens bloqués"}
    embed = discord.Embed(title="🛡️ AutoMod", color=discord.Color.blurple(), description=note.strip() or None)
    embed.add_field(name="Anti-liens", value=noms[auto.get("liens", "off")], inline=False)
    embed.add_field(name="Anti-spam", value="✅ Activé" if auto.get("spam") else "❌ Désactivé", inline=False)
    embed.add_field(name="Domaines autorisés", value=", ".join(f"`{d}`" for d in auto.get("domaines", [])) or "Aucun", inline=False)
    embed.set_footer(text=f"Exemptés : admins et membres avec « Gérer les messages » · Palier de warns : "
                          + ", ".join(f"{n}→{t}" for n, t, _ in WARN_PALIERS))
    await interaction.response.send_message(embed=embed, ephemeral=True)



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
    with open(os.path.join(DATA_DIR, filename), "w", encoding="utf-8") as f:
        json.dump(backup, f, ensure_ascii=False, indent=4)
    await interaction.followup.send(
        f"✅ Backup créée !\n📁 `{filename}`\n📊 **{len(backup['roles'])}** rôles | **{len(backup['categories'])}** catégories",
        ephemeral=True
    )


@tree.command(name="backup-list", description="Liste les backups disponibles")
@app_commands.checks.has_permissions(administrator=True)
async def backup_list(interaction: discord.Interaction):
    files = [f for f in os.listdir(DATA_DIR) if f.startswith(f"backup_{interaction.guild.id}")]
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


# Barème du classement général (modifiable)
POINTS_MESSAGE = 1
POINTS_COMMANDE = 1
POINTS_MINUTE_VOCAL = 1
POINTS_EVENT = 30


def _stat_value(gid: str, uid: str, key: str) -> float:
    if key == "general":
        return int(
            _stat_value(gid, uid, "messages") * POINTS_MESSAGE
            + _stat_value(gid, uid, "commands") * POINTS_COMMANDE
            + _stat_value(gid, uid, "voice") // 60 * POINTS_MINUTE_VOCAL
            + _stat_value(gid, uid, "events") * POINTS_EVENT
        )
    base = stats.get(gid, {}).get(uid, {}).get(key, 0)
    if key == "voice" and (gid, uid) in voice_since:
        base += max(0, time.time() - voice_since[(gid, uid)])
    return base


def _leaderboard(gid: str, key: str):
    uids = set(stats.get(gid, {}).keys())
    if key in ("voice", "general"):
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


def barre(valeur: float, maximum: float, taille: int = 10) -> str:
    plein = round(taille * valeur / maximum) if maximum > 0 else 0
    if valeur > 0:
        plein = max(1, plein)
    plein = min(taille, plein)
    return "▰" * plein + "▱" * (taille - plein)


def medaille(rang: int) -> str:
    return {1: "🥇 1er", 2: "🥈 2e", 3: "🥉 3e"}.get(rang, f"#{rang}")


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

    def bloc(key, texte):
        """Valeur + rang + barre de progression par rapport au 1er du serveur."""
        rows = _leaderboard(gid, key)
        rang = next((i for i, (u, _) in enumerate(rows, start=1) if u == uid), None)
        if rang is None:
            return f"**{texte}**\n{barre(0, 1)}\nNon classé"
        valeur = next(v for u, v in rows if u == uid)
        return f"**{texte}**\n{barre(valeur, rows[0][1])}\n{medaille(rang)} sur {len(rows)}"

    couleur = membre.color if membre.color.value else discord.Color.blurple()
    embed = discord.Embed(color=couleur, timestamp=discord.utils.utcnow())
    embed.set_author(name=f"Profil de {membre.display_name}", icon_url=membre.display_avatar.url)
    embed.set_thumbnail(url=membre.display_avatar.url)

    points = _stat_value(gid, uid, "general")
    rang_general = _rank_of(gid, uid, "general")
    lignes = [f"### 👑 {fmt_num(points)} points" + (f" · {medaille(rang_general)}" if rang_general else "")]
    if membre.top_role != interaction.guild.default_role:
        lignes.append(f"🎖️ Rôle principal : {membre.top_role.mention}")
    if membre.joined_at:
        lignes.append(f"📆 Arrivé {discord.utils.format_dt(membre.joined_at, 'R')}")
    embed.description = "\n".join(lignes)

    embed.add_field(name="💬 Messages", value=bloc("messages", fmt_num(st["messages"])), inline=True)
    embed.add_field(name="🎙️ Vocal", value=bloc("voice", fmt_duration(_stat_value(gid, uid, "voice"))), inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=True)  # force 2 colonnes
    embed.add_field(name="⚡ Commandes", value=bloc("commands", fmt_num(st["commands"])), inline=True)
    embed.add_field(name="🏆 Events", value=bloc("events", fmt_num(st["events"])), inline=True)
    embed.add_field(name="\u200b", value="\u200b", inline=True)
    if st["events_by"]:
        detail = " · ".join(f"{name} **×{n}**" for name, n in sorted(st["events_by"].items(), key=lambda x: -x[1]))
        embed.add_field(name="📅 Détail des events", value=detail[:1024], inline=False)
    embed.set_footer(text=interaction.guild.name, icon_url=interaction.guild.icon.url if interaction.guild.icon else None)
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


CLASSEMENT_CATEGORIES = {
    "general":  ("👑 Général", "general", lambda v: f"{fmt_num(v)} pts"),
    "messages": ("💬 Messages", "messages", lambda v: f"{fmt_num(v)} msg"),
    "vocal":    ("🎙️ Temps en vocal", "voice", lambda v: fmt_duration(v)),
    "commandes": ("⚡ Commandes", "commands", lambda v: f"{fmt_num(v)} cmd"),
    "events":   ("🏆 Events", "events", lambda v: f"{fmt_num(v)} event{'s' if v > 1 else ''}"),
}


@tree.command(name="classement", description="Affiche le classement du serveur (le meilleur en haut)")
@app_commands.describe(categorie="Ce que tu veux classer")
@app_commands.choices(categorie=[
    app_commands.Choice(name="👑 Général (toutes les stats)", value="general"),
    app_commands.Choice(name="💬 Messages", value="messages"),
    app_commands.Choice(name="🎙️ Temps en vocal", value="vocal"),
    app_commands.Choice(name="⚡ Commandes", value="commandes"),
    app_commands.Choice(name="🏆 Events", value="events"),
])
async def classement(interaction: discord.Interaction, categorie: str = "messages"):
    titre, key, fmt = CLASSEMENT_CATEGORIES[categorie]
    gid = str(interaction.guild.id)
    rows = _leaderboard(gid, key)

    guild = interaction.guild
    embed = discord.Embed(title=f"Classement · {titre}", color=discord.Color.gold(), timestamp=discord.utils.utcnow())
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    if not rows:
        embed.description = "Personne n'a encore de stats ici, lance la machine ! 🚀"
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (uid, value) in enumerate(rows[:10], start=1):
            prefix = medals[i - 1] if i <= 3 else f"`{i}.`"
            lines.append(f"{prefix} <@{uid}> · **{fmt(value)}**")
            if key == "general":
                lines.append(
                    f"┗ 💬 {fmt_num(_stat_value(gid, uid, 'messages'))}"
                    f" · 🎙️ {fmt_duration(_stat_value(gid, uid, 'voice'))}"
                    f" · ⚡ {fmt_num(_stat_value(gid, uid, 'commands'))}"
                    f" · 🏆 {fmt_num(_stat_value(gid, uid, 'events'))}"
                )
            else:
                lines.append(f"┗ {barre(value, rows[0][1])}")
        embed.description = "\n".join(lines)
        if key == "general":
            embed.add_field(
                name="Barème",
                value=(f"💬 message = {POINTS_MESSAGE} · 🎙️ minute de vocal = {POINTS_MINUTE_VOCAL}"
                       f" · ⚡ commande = {POINTS_COMMANDE} · 🏆 event = {POINTS_EVENT}"),
                inline=False
            )
        me = str(interaction.user.id)
        my_rank = next((i for i, (u, _) in enumerate(rows, start=1) if u == me), None)
        if my_rank:
            embed.set_footer(text=f"Ta position : #{my_rank} sur {len(rows)} ({fmt(rows[my_rank - 1][1])})")
        else:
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


async def _finish_event_ping(guild: discord.Guild, guild_id: str, p: dict, anticipe: bool = False) -> bool:
    """Édite le message (au lieu de le supprimer) : plus de ping, plus de bouton.
    anticipe=True : l'event est arrêté à la main avant l'heure prévue (/end-event).
    Renvoie True si l'event a bien été retiré de la liste, False en cas d'erreur temporaire."""
    channel = guild.get_channel(p["channel_id"])
    if channel is None:
        _remove_pending(guild_id, p["message_id"])
        return True
    fresh = _get_pending(guild_id, p["message_id"]) or p
    n = len(fresh.get("participants", []))
    text = f"✅ **{p['name']}** terminé" + (" plus tôt" if anticipe else "") + f" ({p['label']})"
    if n:
        text += f" · 👥 {n} participant{'s' if n > 1 else ''}"
    try:
        msg = await channel.fetch_message(p["message_id"])
        await msg.edit(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.Forbidden):
        pass  # message supprimé ou inaccessible : on abandonne
    except discord.HTTPException:
        return False  # erreur temporaire : on réessaiera au prochain tour
    _remove_pending(guild_id, p["message_id"])
    return True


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


async def _events_en_cours_autocomplete(interaction: discord.Interaction, current: str):
    """Propose les events annoncés qui ne sont pas encore terminés."""
    pending = get_guild_config(str(interaction.guild_id)).get("event_pending", [])
    return [
        app_commands.Choice(name=f"{p['name']} ({p['label']})"[:100], value=str(p["message_id"]))
        for p in pending if current.lower() in p["name"].lower()
    ][:25]


@tree.command(name="end-event", description="Termine un event tout de suite (retire le ping et le bouton)")
@app_commands.describe(event="L'event à terminer (facultatif s'il n'y en a qu'un seul en cours)")
@app_commands.autocomplete(event=_events_en_cours_autocomplete)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def end_event(interaction: discord.Interaction, event: str = None):
    guild, gid = interaction.guild, str(interaction.guild.id)
    pending = get_guild_config(gid).get("event_pending", [])
    if not pending:
        await interaction.response.send_message("❌ Aucun event en cours.", ephemeral=True)
        return

    if event:
        p = next((p for p in pending if str(p["message_id"]) == event.strip()), None)
        if p is None:
            await interaction.response.send_message("❌ Event introuvable (déjà terminé ?).", ephemeral=True)
            return
    elif len(pending) == 1:
        p = pending[0]
    else:
        liste = "\n".join(f"• **{p['name']}** ({p['label']})" for p in pending)
        await interaction.response.send_message(
            f"❌ Plusieurs events sont en cours, précise lequel :\n{liste}", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    if not await _finish_event_ping(guild, gid, p, anticipe=True):
        await interaction.followup.send("⚠️ Discord a eu un souci, réessaie dans un instant.", ephemeral=True)
        return
    await interaction.followup.send(f"✅ **{p['name']}** ({p['label']}) terminé.", ephemeral=True)
    await send_log(guild, discord.Embed(
        title="🏁 Event terminé à la main",
        description=f"**{p['name']}** ({p['label']}) arrêté par {interaction.user.mention}.",
        color=discord.Color.orange(), timestamp=discord.utils.utcnow()))


# ══════════════════════════════════════════
#         GIVEAWAYS
# ══════════════════════════════════════════
# giveaways = {message_id: {guild_id, channel_id, lot, gagnants, end_ts, host_id, couleur, image,
#                           participants: [uid], termine: bool, annonce: bool, tires: [uid]}}
giveaways = _read_json(GIVEAWAYS_FILE, {})
giveaway_lock = asyncio.Lock()

GIVEAWAY_MAX_JOURS = 60
GIVEAWAY_CONSERVATION_JOURS = 30  # durée pendant laquelle on peut encore reroll


def save_giveaways():
    _write_json(GIVEAWAYS_FILE, giveaways)


def parse_duree(texte: str):
    """'1j 2h 30m' → secondes. None si le format est invalide."""
    texte = (texte or "").lower().replace(" ", "")
    if not re.fullmatch(r"(\d+(?:j|d|h|min|m))+", texte):
        return None
    unites = {"j": 86400, "d": 86400, "h": 3600, "min": 60, "m": 60}
    return sum(int(n) * unites[u] for n, u in re.findall(r"(\d+)(j|d|h|min|m)", texte))


def _giveaway_embed(g: dict) -> discord.Embed:
    fin = int(g["end_ts"])
    embed = discord.Embed(title=f"🎉 {g['lot']}", color=discord.Color(g["couleur"]))
    if g["termine"]:
        gagnants = ", ".join(f"<@{u}>" for u in g["tires"]) or "Personne 😢"
        embed.description = (
            f"**Giveaway terminé** <t:{fin}:R>\n\n"
            f"🏆 Gagnant{'s' if len(g['tires']) > 1 else ''} : {gagnants}\n"
            f"👥 Participants : **{len(g['participants'])}**\n"
            f"👤 Organisé par <@{g['host_id']}>"
        )
    else:
        embed.description = (
            f"Clique sur le bouton pour participer !\n\n"
            f"⏰ Fin : <t:{fin}:R> (<t:{fin}:f>)\n"
            f"🏆 Nombre de gagnants : **{g['gagnants']}**\n"
            f"👤 Organisé par <@{g['host_id']}>"
        )
    if g.get("image"):
        embed.set_image(url=g["image"])
    return embed


class GiveawayView(discord.ui.View):
    def __init__(self, count: int = 0):
        super().__init__(timeout=None)
        self.participer.label = f"Participer ({count})"

    @discord.ui.button(label="Participer (0)", emoji="🎉", style=discord.ButtonStyle.primary, custom_id="giveaway_join")
    async def participer(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = giveaways.get(str(interaction.message.id))
        if g is None or g["termine"] or time.time() >= g["end_ts"]:
            await interaction.response.send_message("⏱️ Ce giveaway est terminé.", ephemeral=True)
            return
        uid = str(interaction.user.id)
        if uid in g["participants"]:  # 2e clic = on annule
            g["participants"].remove(uid)
            msg = "❌ Tu ne participes plus à ce giveaway."
        else:
            g["participants"].append(uid)
            msg = f"✅ Participation enregistrée pour **{g['lot']}**, bonne chance !"
        save_giveaways()
        await interaction.response.edit_message(view=GiveawayView(len(g["participants"])))
        await interaction.followup.send(msg, ephemeral=True)


async def _tirer_gagnants(guild: discord.Guild, participants: list, nombre: int) -> list:
    """Tirage au sort, en ignorant ceux qui ont quitté le serveur."""
    melange = random.sample(participants, len(participants))
    tires = []
    for uid in melange:
        if len(tires) >= nombre:
            break
        if guild.get_member(int(uid)) is None:
            try:
                await guild.fetch_member(int(uid))
            except discord.NotFound:
                continue
        tires.append(uid)
    return tires


async def _finir_giveaway(mid: str):
    """Tire les gagnants puis les annonce. Si Discord plante entre les deux, l'annonce est retentée
    au tour suivant avec les MÊMES gagnants (ils sont déjà enregistrés)."""
    async with giveaway_lock:
        g = giveaways.get(mid)
        if g is None or g["annonce"]:
            return
        guild = bot.get_guild(int(g["guild_id"]))
        if guild is None:
            return
        channel = guild.get_channel_or_thread(g["channel_id"])
        if channel is None:  # salon supprimé
            g["termine"] = g["annonce"] = True
            save_giveaways()
            return

        try:
            message = await channel.fetch_message(int(mid))
        except discord.NotFound:  # message supprimé = giveaway annulé
            g["termine"] = g["annonce"] = True
            save_giveaways()
            return

        if not g["termine"]:
            g["tires"] = await _tirer_gagnants(guild, g["participants"], g["gagnants"])
            g["end_ts"] = min(g["end_ts"], time.time())
            g["termine"] = True
            save_giveaways()

        await message.edit(embed=_giveaway_embed(g), view=None)
        if g["tires"]:
            noms = ", ".join(f"<@{u}>" for u in g["tires"])
            texte = f"🎉 Félicitations {noms} ! Vous gagnez **{g['lot']}** !" if len(g["tires"]) > 1 \
                else f"🎉 Félicitations {noms} ! Tu gagnes **{g['lot']}** !"
        else:
            texte = f"😢 Personne n'a participé au giveaway **{g['lot']}**, pas de gagnant."
        await message.reply(texte, allowed_mentions=discord.AllowedMentions(users=True, replied_user=False))
        g["annonce"] = True
        save_giveaways()


@tasks.loop(seconds=15)
async def giveaway_loop():
    now = time.time()
    for mid, g in list(giveaways.items()):
        if g["annonce"]:
            if now - g["end_ts"] > GIVEAWAY_CONSERVATION_JOURS * 86400:
                giveaways.pop(mid, None)
                save_giveaways()
            continue
        if g["termine"] or now >= g["end_ts"]:
            try:
                await _finir_giveaway(mid)
            except Exception as e:  # un giveaway en erreur ne doit pas arrêter la boucle
                print(f"[Giveaway] Fin impossible pour {mid}, nouvel essai bientôt : {e}")


@giveaway_loop.before_loop
async def _before_giveaway_loop():
    await bot.wait_until_ready()


def _choix_giveaways(termine: bool):
    async def autocomplete(interaction: discord.Interaction, current: str):
        gid = str(interaction.guild_id)
        trouves = [
            (mid, g) for mid, g in giveaways.items()
            if g["guild_id"] == gid and g["termine"] == termine and current.lower() in g["lot"].lower()
        ]
        trouves.sort(key=lambda x: x[1]["end_ts"], reverse=termine)
        return [
            app_commands.Choice(name=f"{g['lot'][:70]} ({len(g['participants'])} participants)", value=mid)
            for mid, g in trouves[:25]
        ]
    return autocomplete


@tree.command(name="giveaway", description="Lance un giveaway dans ce salon")
@app_commands.describe(
    lot="Ce qu'il y a à gagner",
    duree="Durée, ex : 30m, 2h, 1j, 1j 12h",
    gagnants="Nombre de gagnants (1 par défaut)",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway_start(interaction: discord.Interaction, lot: app_commands.Range[str, 1, 200], duree: str,
                         gagnants: app_commands.Range[int, 1, 20] = 1, couleur: str = None, image: str = None):
    secondes = parse_duree(duree)
    if secondes is None or not 60 <= secondes <= GIVEAWAY_MAX_JOURS * 86400:
        await interaction.response.send_message(
            f"❌ Durée invalide. Exemples : `30m`, `2h`, `1j 12h` (entre 1 minute et {GIVEAWAY_MAX_JOURS} jours).",
            ephemeral=True
        )
        return
    if image and not url_valide(image):
        await interaction.response.send_message(URL_INVALIDE, ephemeral=True)
        return
    g = {
        "guild_id": str(interaction.guild.id), "channel_id": interaction.channel.id,
        "lot": lot, "gagnants": gagnants, "end_ts": time.time() + secondes,
        "host_id": interaction.user.id,
        "couleur": parse_couleur(couleur, discord.Color.fuchsia()).value,
        "image": image.strip() if image else None,
        "participants": [], "termine": False, "annonce": False, "tires": [],
    }
    await interaction.response.defer(ephemeral=True)
    message = await interaction.channel.send(embed=_giveaway_embed(g), view=GiveawayView())
    giveaways[str(message.id)] = g
    save_giveaways()
    await interaction.followup.send("✅ Giveaway lancé !", ephemeral=True)


@tree.command(name="giveaway-fin", description="Termine un giveaway tout de suite et tire les gagnants")
@app_commands.describe(giveaway="Le giveaway à terminer")
@app_commands.autocomplete(giveaway=_choix_giveaways(termine=False))
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway_end(interaction: discord.Interaction, giveaway: str):
    g = giveaways.get(giveaway)
    if g is None or g["guild_id"] != str(interaction.guild.id) or g["termine"]:
        await interaction.response.send_message("❌ Giveaway introuvable ou déjà terminé.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    await _finir_giveaway(giveaway)
    await interaction.followup.send("✅ Giveaway terminé.", ephemeral=True)


@tree.command(name="giveaway-reroll", description="Retire au sort un nouveau gagnant")
@app_commands.describe(giveaway="Le giveaway terminé", nombre="Nombre de nouveaux gagnants (1 par défaut)")
@app_commands.autocomplete(giveaway=_choix_giveaways(termine=True))
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway_reroll(interaction: discord.Interaction, giveaway: str, nombre: app_commands.Range[int, 1, 20] = 1):
    g = giveaways.get(giveaway)
    if g is None or g["guild_id"] != str(interaction.guild.id) or not g["termine"]:
        await interaction.response.send_message("❌ Giveaway introuvable ou pas encore terminé.", ephemeral=True)
        return
    await interaction.response.defer()
    async with giveaway_lock:
        # Ceux qui ont déjà été tirés ne peuvent pas regagner
        restants = [u for u in g["participants"] if u not in g["tires"]]
        nouveaux = await _tirer_gagnants(interaction.guild, restants, nombre)
        g["tires"].extend(nouveaux)
        save_giveaways()
    if not nouveaux:
        await interaction.followup.send("❌ Plus aucun participant disponible pour un reroll.")
        return
    noms = ", ".join(f"<@{u}>" for u in nouveaux)
    await interaction.followup.send(
        f"🔁 Nouveau tirage pour **{g['lot']}** : félicitations {noms} ! 🎉",
        allowed_mentions=discord.AllowedMentions(users=True)
    )


# ══════════════════════════════════════════
#         EFFECTIF ET RANKUP
# ══════════════════════════════════════════
# Les grades sont des rôles choisis avec /grade-ajouter (config "grades").
# Leur ordre est celui des rôles dans les paramètres du serveur Discord.
rankups = _read_json(RANKUPS_FILE, {})  # {guild_id: [{type, user, avant, apres, par, raison, ts}]}

GRADES_MAX = 20
RANKUPS_MAX = 500  # historique conservé par serveur


def _grades(guild: discord.Guild) -> list:
    """Grades du plus bas au plus haut."""
    roles = [guild.get_role(rid) for rid in get_guild_config(str(guild.id)).get("grades", [])]
    return sorted(r for r in roles if r)


def _grade_actuel(membre: discord.Member, grades: list):
    portes = [g for g in grades if g in membre.roles]
    return portes[-1] if portes else None


@tree.command(name="grade-ajouter", description="Ajoute un rôle à la liste des grades de l'effectif")
@app_commands.describe(role="Le rôle à compter comme un grade")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def grade_ajouter(interaction: discord.Interaction, role: discord.Role):
    guild = interaction.guild
    ids = [g.id for g in _grades(guild)]
    if role.is_default() or role.managed:
        await interaction.response.send_message("❌ Ce rôle ne peut pas servir de grade.", ephemeral=True)
        return
    if role.id in ids:
        await interaction.response.send_message(f"❌ {role.mention} est déjà un grade.", ephemeral=True)
        return
    if len(ids) >= GRADES_MAX:
        await interaction.response.send_message(f"❌ Maximum {GRADES_MAX} grades.", ephemeral=True)
        return
    set_guild_value(str(guild.id), "grades", ids + [role.id])
    effectif_a_jour.discard(guild.id)
    ordre = " → ".join(g.mention for g in _grades(guild))
    texte = f"✅ Grade ajouté. Ordre actuel, du plus bas au plus haut :\n{ordre}"
    if role >= guild.me.top_role:
        texte += f"\n⚠️ Mets le rôle du bot **au-dessus** de {role.mention}, sinon `/rankup` ne pourra pas le donner."
    await interaction.response.send_message(texte, ephemeral=True)


@tree.command(name="grade-retirer", description="Retire un rôle de la liste des grades (ne supprime pas le rôle)")
@app_commands.describe(role="Le grade à retirer de la liste")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def grade_retirer(interaction: discord.Interaction, role: discord.Role):
    ids = [g.id for g in _grades(interaction.guild)]
    if role.id not in ids:
        await interaction.response.send_message("❌ Ce rôle n'est pas dans la liste des grades.", ephemeral=True)
        return
    ids.remove(role.id)
    set_guild_value(str(interaction.guild.id), "grades", ids)
    effectif_a_jour.discard(interaction.guild.id)
    await interaction.response.send_message(f"✅ {role.mention} n'est plus compté comme un grade.", ephemeral=True)


def _liste_mentions(membres: list, limite: int) -> str:
    """Liste de mentions qui ne dépasse jamais la limite de caractères de Discord."""
    texte = ""
    for i, m in enumerate(membres):
        suite = f"{' ' if texte else ''}{m.mention}"
        if len(texte) + len(suite) > limite - 20:
            return f"{texte} … +{len(membres) - i}"
        texte += suite
    return texte or "*Personne*"


def _effectif_embed(guild: discord.Guild, titre: str, couleur: int, image: str) -> discord.Embed:
    grades = _grades(guild)
    # Chaque membre est compté une seule fois, dans son grade le plus haut
    par_grade = {g.id: [] for g in grades}
    for m in guild.members:
        actuel = None if m.bot else _grade_actuel(m, grades)
        if actuel:
            par_grade[actuel.id].append(m)
    total = sum(len(v) for v in par_grade.values())

    embed = discord.Embed(
        title=titre, description=f"👥 **{total}** membre{'s' if total > 1 else ''} dans l'effectif",
        color=discord.Color(couleur), timestamp=discord.utils.utcnow()
    )
    embed.set_footer(text="Mis à jour automatiquement")
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    limite = min(1024, 3000 // max(1, len(grades)))  # un embed est limité à 6000 caractères au total
    for g in reversed(grades):
        membres = sorted(par_grade[g.id], key=lambda m: m.display_name.lower())
        embed.add_field(name=f"{g.name} ({len(membres)})", value=_liste_mentions(membres, limite), inline=False)

    derniers = rankups.get(str(guild.id), [])[-5:]
    if derniers:
        lignes = []
        for r in reversed(derniers):
            icone = "🔻" if r.get("type") == "derank" else "🔺"
            avant = f"<@&{r['avant']}>" if r["avant"] else "aucun"
            apres = f"<@&{r['apres']}>" if r["apres"] else "aucun"
            lignes.append(f"{icone} <t:{int(r['ts'])}:d> <@{r['user']}> : {avant} → {apres}")
        embed.add_field(name="📈 Derniers rankups / deranks", value="\n".join(lignes), inline=False)
    if image:
        embed.set_image(url=image)
    return embed


# Chaque message /effectif est mémorisé (config "effectif_panels") et modifié quand un grade change.
EFFECTIF_PANELS_MAX = 5  # par serveur, les plus anciens ne sont plus mis à jour
effectif_a_jour = set()  # serveurs dont les messages sont déjà à jour


def _retirer_panel(gid: str, message_id: int):
    panels = get_guild_config(gid).get("effectif_panels", [])
    set_guild_value(gid, "effectif_panels", [p for p in panels if p["message_id"] != message_id])


async def _maj_effectif(guild: discord.Guild):
    gid = str(guild.id)
    for p in get_guild_config(gid).get("effectif_panels", []):
        channel = guild.get_channel_or_thread(p["channel_id"])
        if channel is None:
            _retirer_panel(gid, p["message_id"])
            continue
        try:
            await channel.get_partial_message(p["message_id"]).edit(
                embed=_effectif_embed(guild, p["titre"], p["couleur"], p["image"]),
                allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.NotFound:  # message supprimé : on arrête de le suivre
            _retirer_panel(gid, p["message_id"])
        except discord.Forbidden:
            print(f"[Effectif] Pas accès au salon {p['channel_id']} dans {guild.name}")


@tasks.loop(seconds=15)
async def effectif_loop():
    """Regroupe les changements : au plus une modification toutes les 15 s, même si 20 rôles bougent."""
    for guild in bot.guilds:
        if guild.id in effectif_a_jour or guild.unavailable or not guild.chunked:
            continue
        effectif_a_jour.add(guild.id)  # avant la mise à jour, pour ne rater aucun changement pendant
        try:
            await _maj_effectif(guild)
        except Exception as e:
            effectif_a_jour.discard(guild.id)
            print(f"[Effectif] Mise à jour impossible pour {guild.name}, nouvel essai bientôt : {e}")


@effectif_loop.before_loop
async def _before_effectif_loop():
    await bot.wait_until_ready()


@bot.listen("on_member_update")
async def effectif_on_member_update(before: discord.Member, after: discord.Member):
    if before.roles != after.roles:
        effectif_a_jour.discard(after.guild.id)


@bot.listen("on_member_join")
@bot.listen("on_member_remove")
async def effectif_on_member(member: discord.Member):
    effectif_a_jour.discard(member.guild.id)


@bot.listen("on_guild_role_delete")
async def effectif_on_role_delete(role: discord.Role):
    effectif_a_jour.discard(role.guild.id)


@bot.listen("on_guild_role_update")
async def effectif_on_role_update(before: discord.Role, after: discord.Role):
    if before.name != after.name or before.position != after.position:
        effectif_a_jour.discard(after.guild.id)


@tree.command(name="effectif", description="Affiche l'effectif par grade dans ce salon, mis à jour automatiquement")
@app_commands.describe(
    titre="Titre de l'embed (optionnel)",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def effectif(interaction: discord.Interaction, titre: app_commands.Range[str, 1, 200] = "📋 Effectif",
                   couleur: str = None, image: str = None):
    guild = interaction.guild
    if not _grades(guild):
        await interaction.response.send_message(
            "❌ Aucun grade configuré. Un admin doit d'abord utiliser `/grade-ajouter` pour chaque rôle.", ephemeral=True)
        return
    if image and not url_valide(image):
        await interaction.response.send_message(URL_INVALIDE, ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    panel = {
        "titre": titre, "couleur": parse_couleur(couleur, discord.Color.blurple()).value,
        "image": image.strip() if image else None
    }
    message = await interaction.channel.send(
        embed=_effectif_embed(guild, **panel), allowed_mentions=discord.AllowedMentions.none())
    panel.update(channel_id=interaction.channel.id, message_id=message.id)
    panels = get_guild_config(str(guild.id)).get("effectif_panels", [])
    set_guild_value(str(guild.id), "effectif_panels", (panels + [panel])[-EFFECTIF_PANELS_MAX:])
    await interaction.followup.send("✅ Effectif envoyé, il se mettra à jour tout seul.", ephemeral=True)


async def _changer_grade(interaction: discord.Interaction, membre: discord.Member, grades: list, actuel, nouveau,
                         derank: bool, raison: str, couleur: str, image: str):
    """Partie commune à /rankup et /derank : change le rôle, enregistre, annonce et log."""
    guild = interaction.guild
    nom = "Derank" if derank else "Rankup"
    icone = "📉" if derank else "📈"
    await interaction.response.defer()
    # Le nouveau grade remplace les anciens, les autres rôles ne bougent pas
    roles = [r for r in membre.roles if not r.is_default() and r not in grades] + ([nouveau] if nouveau else [])
    try:
        await membre.edit(roles=roles, reason=f"{nom} par {interaction.user}")
    except discord.Forbidden:
        await interaction.followup.send("❌ Discord refuse la modification : vérifie que mon rôle est au-dessus des grades.")
        return

    historique = rankups.setdefault(str(guild.id), [])
    historique.append({
        "type": nom.lower(), "user": membre.id, "avant": actuel.id if actuel else None,
        "apres": nouveau.id if nouveau else None, "par": interaction.user.id, "raison": raison, "ts": time.time()
    })
    del historique[:-RANKUPS_MAX]
    _write_json(RANKUPS_FILE, rankups)
    effectif_a_jour.discard(guild.id)

    if derank:
        defaut = discord.Color.red()
        description = f"{membre.mention} descend en grade."
    else:
        defaut = nouveau.color if nouveau.color.value else discord.Color.green()
        description = f"Félicitations {membre.mention} ! 🎉"
    embed = discord.Embed(
        title=f"{icone} {nom}{'' if derank else ' !'}", description=description,
        color=parse_couleur(couleur, defaut), timestamp=discord.utils.utcnow()
    )
    embed.set_thumbnail(url=membre.display_avatar.url)
    embed.add_field(name="Ancien grade", value=actuel.mention if actuel else "Aucun", inline=True)
    embed.add_field(name="Nouveau grade", value=nouveau.mention if nouveau else "Aucun", inline=True)
    if raison:
        embed.add_field(name="Raison", value=raison, inline=False)
    embed.set_footer(text=f"Par {interaction.user.display_name}")
    if image:
        embed.set_image(url=image.strip())
    await interaction.followup.send(content=membre.mention, embed=embed, allowed_mentions=discord.AllowedMentions(users=[membre]))

    log_embed = discord.Embed(
        title=f"{icone} {nom}",
        description=(f"{membre.mention} : {actuel.mention if actuel else 'aucun grade'} → "
                     f"{nouveau.mention if nouveau else 'aucun grade'}\nPar {interaction.user.mention}"),
        color=discord.Color.red() if derank else discord.Color.green(), timestamp=discord.utils.utcnow()
    )
    if raison:
        log_embed.add_field(name="Raison", value=raison, inline=False)
    await send_log(guild, log_embed)


@tree.command(name="rankup", description="Fait monter un membre en grade et l'annonce dans ce salon")
@app_commands.describe(
    membre="Le membre à faire monter",
    grade="Le nouveau grade (par défaut : le grade juste au-dessus)",
    raison="Raison du rankup (optionnel)",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def rankup(interaction: discord.Interaction, membre: discord.Member, grade: discord.Role = None,
                 raison: app_commands.Range[str, 1, 500] = None, couleur: str = None, image: str = None):
    guild = interaction.guild
    grades = _grades(guild)
    actuel = _grade_actuel(membre, grades)

    erreur = None
    if not grades:
        erreur = "Aucun grade configuré. Un admin doit d'abord utiliser `/grade-ajouter`."
    elif membre.bot:
        erreur = "Un bot ne peut pas être rankup."
    elif image and not url_valide(image):
        erreur = URL_INVALIDE[2:]
    elif grade is None:
        position = grades.index(actuel) + 1 if actuel else 0
        if position >= len(grades):
            erreur = f"{membre.mention} est déjà au grade maximum ({actuel.mention})."
        else:
            grade = grades[position]
    elif grade not in grades:
        erreur = f"{grade.mention} n'est pas dans la liste des grades (`/grade-ajouter`)."
    elif actuel and grade <= actuel:
        erreur = f"{membre.mention} est déjà {actuel.mention}, ce ne serait pas un rankup."

    if erreur is None:
        if interaction.user.id != guild.owner_id and grade >= interaction.user.top_role:
            erreur = "Tu ne peux pas donner un grade supérieur ou égal à ton propre rôle."
        elif not guild.me.guild_permissions.manage_roles or grade >= guild.me.top_role:
            erreur = f"Je ne peux pas donner {grade.mention} : il me faut « Gérer les rôles » et mon rôle doit être au-dessus."
    if erreur:
        await interaction.response.send_message(f"❌ {erreur}", ephemeral=True)
        return

    await _changer_grade(interaction, membre, grades, actuel, grade, False, raison, couleur, image)


@tree.command(name="derank", description="Fait descendre un membre en grade et l'annonce dans ce salon")
@app_commands.describe(
    membre="Le membre à faire descendre",
    grade="Le nouveau grade (par défaut : le grade juste en dessous)",
    raison="Raison du derank (optionnel)",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def derank(interaction: discord.Interaction, membre: discord.Member, grade: discord.Role = None,
                 raison: app_commands.Range[str, 1, 500] = None, couleur: str = None, image: str = None):
    guild = interaction.guild
    grades = _grades(guild)
    actuel = _grade_actuel(membre, grades)

    erreur = None
    if not grades:
        erreur = "Aucun grade configuré. Un admin doit d'abord utiliser `/grade-ajouter`."
    elif actuel is None:
        erreur = f"{membre.mention} n'a aucun grade."
    elif image and not url_valide(image):
        erreur = URL_INVALIDE[2:]
    elif grade is not None and grade not in grades:
        erreur = f"{grade.mention} n'est pas dans la liste des grades (`/grade-ajouter`)."
    elif grade is not None and grade >= actuel:
        erreur = f"{membre.mention} est {actuel.mention}, ce ne serait pas un derank."
    elif interaction.user.id != guild.owner_id and membre.top_role >= interaction.user.top_role:
        erreur = "Tu ne peux pas derank ce membre (rôle supérieur ou égal au tien)."
    elif not guild.me.guild_permissions.manage_roles or actuel >= guild.me.top_role:
        erreur = f"Je ne peux pas retirer {actuel.mention} : il me faut « Gérer les rôles » et mon rôle doit être au-dessus."
    if erreur:
        await interaction.response.send_message(f"❌ {erreur}", ephemeral=True)
        return

    if grade is None:
        position = grades.index(actuel)
        grade = grades[position - 1] if position > 0 else None  # déjà au plus bas : sort de l'effectif
    await _changer_grade(interaction, membre, grades, actuel, grade, True, raison, couleur, image)


# ══════════════════════════════════════════
#         PROFIL DU BOT (par serveur)
# ══════════════════════════════════════════
AVATAR_MAX_OCTETS = 8 * 1024 * 1024


def _type_image(data: bytes):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _telecharger_image(url: str) -> str:
    """Télécharge l'image et la renvoie au format attendu par Discord. ValueError si ça ne va pas."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(url) as r:
                if r.status != 200:
                    raise ValueError(f"le site de l'image répond une erreur {r.status}")
                data = bytearray()
                async for morceau in r.content.iter_chunked(65536):
                    data += morceau
                    if len(data) > AVATAR_MAX_OCTETS:
                        raise ValueError("l'image est trop lourde (8 Mo max)")
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ValueError("impossible de télécharger l'image")
    data = bytes(data)
    mime = _type_image(data)
    if mime is None:
        raise ValueError("le lien ne mène pas directement à une image (PNG, JPG, GIF ou WEBP)")
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


@tree.command(name="bot-profil", description="Change le nom, la photo, la bannière et la bio du bot sur CE serveur uniquement")
@app_commands.describe(
    nom="Nouveau nom du bot sur ce serveur",
    image="URL de la nouvelle photo de profil",
    banniere="URL de la nouvelle bannière",
    bio="Nouvelle bio du bot sur ce serveur (190 caractères max)",
    reinitialiser="Remet le nom, la photo, la bannière et la bio d'origine"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def bot_profil(interaction: discord.Interaction, nom: app_commands.Range[str, 1, 32] = None,
                     image: str = None, banniere: str = None, bio: app_commands.Range[str, 1, 190] = None,
                     reinitialiser: bool = False):
    if not (nom or image or banniere or bio or reinitialiser):
        await interaction.response.send_message(
            "❌ Indique au moins un nom, une image, une bannière, une bio ou `reinitialiser`.", ephemeral=True)
        return
    if any(url and not url_valide(url) for url in (image, banniere)):
        await interaction.response.send_message(URL_INVALIDE, ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    payload = {"nick": None, "avatar": None, "banner": None, "bio": ""} if reinitialiser else {}
    if nom:
        payload["nick"] = nom
    if bio:
        payload["bio"] = bio
    for cle, libelle, url in (("avatar", "photo", image), ("banner", "bannière", banniere)):
        if not url:
            continue
        try:
            payload[cle] = await _telecharger_image(url.strip())
        except ValueError as e:
            await interaction.followup.send(f"❌ Rien n'a été modifié, problème avec la {libelle} : {e}.", ephemeral=True)
            return
    try:
        # Appel direct à l'API : marche quelle que soit la version de discord.py installée
        await bot.http.request(
            discord.http.Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=interaction.guild.id),
            json=payload
        )
    except discord.Forbidden:
        await interaction.followup.send("❌ Il me manque la permission « Changer de pseudo » sur ce serveur.", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.followup.send(
            f"❌ Discord a refusé (si tu as changé le profil plusieurs fois, attends un peu) : {e.text}"[:1900], ephemeral=True)
        return
    await interaction.followup.send("✅ Profil du bot mis à jour sur ce serveur !", ephemeral=True)



# ══════════════════════════════════════════
#         MESSAGES PRIVÉS : /send et MP de départ
# ══════════════════════════════════════════
# Un seul essai par MP : si Discord refuse (MP fermés, bloqué...), on le dit et on n'insiste pas.
def _dm_embed(guild: discord.Guild, user, titre: str, message: str, couleur: discord.Color, image: str) -> discord.Embed:
    """Joli embed pour un MP. {user}, {server} et {members} sont remplacés, \n = retour à la ligne."""
    remplacements = {"{user}": user.name, "{server}": guild.name, "{members}": str(guild.member_count or "?")}

    def remplir(texte: str) -> str:
        texte = texte.replace("\\n", "\n")
        for cle, valeur in remplacements.items():
            texte = texte.replace(cle, valeur)
        return texte

    embed = discord.Embed(title=remplir(titre) if titre else None, description=remplir(message),
                          color=couleur, timestamp=discord.utils.utcnow())
    embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)
    if image:
        embed.set_image(url=image)
    return embed


async def _envoyer_dm(user, embed: discord.Embed):
    """Un seul essai. Renvoie None si c'est parti, sinon la raison de l'échec."""
    try:
        await user.send(embed=embed)
    except discord.Forbidden:
        return "ses MP sont fermés ou il a bloqué le bot"
    except discord.HTTPException as e:
        return f"Discord a refusé l'envoi (erreur {e.status})"
    return None


async def _envoyer_dm_depart(member: discord.Member):
    if member.bot:
        return
    d = get_guild_config(str(member.guild.id)).get("dm_left")
    if not d:
        return
    embed = _dm_embed(member.guild, member, d.get("titre"), d["message"],
                      discord.Color(d.get("couleur", discord.Color.blurple().value)), d.get("image"))
    erreur = await _envoyer_dm(member, embed)
    if erreur:
        await send_log(member.guild, discord.Embed(
            title="⚠️ MP de départ non envoyé",
            description=f"Je n'ai pas pu envoyer le MP à **{member.name}** (`{member.id}`) : {erreur}.",
            color=discord.Color.orange(), timestamp=discord.utils.utcnow()))


@tree.command(name="send", description="Envoie un MP à quelqu'un grâce à son ID Discord")
@app_commands.describe(
    utilisateur="L'ID Discord de la personne",
    message="Le message. Tu peux écrire \\n pour un retour à la ligne",
    titre="Titre de l'embed (optionnel)",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def send_dm(interaction: discord.Interaction, utilisateur: str, message: app_commands.Range[str, 1, 4000],
                  titre: app_commands.Range[str, 1, 256] = None, couleur: str = None, image: str = None):
    m = re.fullmatch(r"<@!?(\d+)>|(\d+)", utilisateur.strip())
    if not m:
        await interaction.response.send_message(
            "❌ L'ID doit être un nombre (clic droit sur la personne → Copier l'identifiant).", ephemeral=True)
        return
    if image and not url_valide(image):
        await interaction.response.send_message(URL_INVALIDE, ephemeral=True)
        return
    uid = int(m.group(1) or m.group(2))
    try:
        user = await bot.fetch_user(uid)
    except discord.NotFound:
        await interaction.response.send_message("❌ Aucun utilisateur Discord avec cet ID.", ephemeral=True)
        return
    if user.bot:
        await interaction.response.send_message("❌ Je ne peux pas envoyer de MP à un bot.", ephemeral=True)
        return

    embed = _dm_embed(interaction.guild, user, titre, message,
                      parse_couleur(couleur, discord.Color.blurple()), image.strip() if image else None)
    erreur = await _envoyer_dm(user, embed)

    if erreur:  # message visible dans le salon où la commande a été faite
        await interaction.response.send_message(
            f"❌ Je n'ai **pas réussi** à envoyer le message à **{user.name}** (`{uid}`) : {erreur}.\n"
            f"Je n'ai pas réessayé.",
            allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(f"✅ Message envoyé à **{user.name}** !", ephemeral=True)

    log_embed = discord.Embed(
        title="💌 MP envoyé" if not erreur else "⚠️ MP non envoyé",
        description=f"{interaction.user.mention} → **{user.name}** (`{uid}`)" + (f"\n**Échec :** {erreur}" if erreur else ""),
        color=discord.Color.green() if not erreur else discord.Color.orange(), timestamp=discord.utils.utcnow())
    log_embed.add_field(name="Message", value=message.replace("\\n", "\n")[:1000], inline=False)
    await send_log(interaction.guild, log_embed)


@tree.command(name="set-dmleft", description="Programme le MP envoyé automatiquement à quelqu'un qui quitte le serveur")
@app_commands.describe(
    message="Le MP. {user} = son pseudo, {server} = nom du serveur, \\n = retour à la ligne",
    titre="Titre de l'embed",
    couleur="Couleur hex sans # (ex: ff0000)",
    image="URL d'une image (optionnel)",
    desactiver="Coupe l'envoi automatique du MP de départ"
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def set_dmleft(interaction: discord.Interaction, message: app_commands.Range[str, 1, 4000] = None,
                     titre: app_commands.Range[str, 1, 256] = "👋 À bientôt !", couleur: str = None,
                     image: str = None, desactiver: bool = False):
    gid = str(interaction.guild.id)
    if desactiver:
        set_guild_value(gid, "dm_left", None)
        await interaction.response.send_message("✅ MP de départ désactivé.", ephemeral=True)
        return
    if not message:
        await interaction.response.send_message(
            "❌ Écris le message à envoyer (ou utilise `desactiver` pour couper le MP de départ).", ephemeral=True)
        return
    if image and not url_valide(image):
        await interaction.response.send_message(URL_INVALIDE, ephemeral=True)
        return

    couleur_finale = parse_couleur(couleur, discord.Color.blurple())
    set_guild_value(gid, "dm_left", {
        "titre": titre, "message": message, "couleur": couleur_finale.value,
        "image": image.strip() if image else None,
    })
    apercu = _dm_embed(interaction.guild, interaction.user, titre, message, couleur_finale, image.strip() if image else None)
    await interaction.response.send_message(
        "✅ MP de départ programmé ! Voilà l'aperçu de ce que recevra chaque membre qui quitte :",
        embed=apercu, ephemeral=True)


# ══════════════════════════════════════════
#              /statut (état du bot en direct)
# ══════════════════════════════════════════
DEMARRAGE = time.time()
STATUT_INTERVALLE = 10       # secondes entre deux actualisations
STATUT_DUREE = 5 * 60        # durée du « direct » (Discord limite à 15 min)

_processus = psutil.Process() if psutil else None
mesures = {}
statut_taches = {}  # salon -> tâche d'actualisation (un seul direct par salon)


def _mesurer():
    """CPU mesuré depuis l'appel précédent (le tout premier vaut 0)."""
    if psutil is None:
        return
    mesures["cpu_bot"] = _processus.cpu_percent()
    mesures["cpu_machine"] = psutil.cpu_percent()


@tasks.loop(seconds=5)
async def mesure_loop():
    _mesurer()


def _taille(octets: float) -> str:
    if octets >= 1024 ** 3:
        return f"{octets / 1024 ** 3:.1f} Go"
    return f"{octets / 1024 ** 2:.0f} Mo"


def _statut_embed(en_direct: bool) -> discord.Embed:
    latence = bot.latency * 1000
    if not latence < 10_000:  # nan ou infini : connexion pas encore mesurée
        latence_txt, couleur = "inconnue", discord.Color.orange()
    else:
        latence_txt = f"{latence:.0f} ms"
        couleur = (discord.Color.green() if latence < 200
                   else discord.Color.orange() if latence < 500 else discord.Color.red())

    boucles = {
        "Events": event_ping_loop, "Giveaways": giveaway_loop, "Effectif": effectif_loop,
        "Stats": stats_save_loop, "Vocal": voice_tick_loop,
    }
    etats = " · ".join(f"{'🟢' if b.is_running() and not b.failed() else '🔴'} {nom}" for nom, b in boucles.items())
    if any(not b.is_running() or b.failed() for b in boucles.values()):
        couleur = discord.Color.red()

    embed = discord.Embed(title="📡 Statut du bot", color=couleur, timestamp=discord.utils.utcnow())
    embed.add_field(name="⏱️ En ligne depuis", value=f"{fmt_duration(time.time() - DEMARRAGE)}", inline=True)
    embed.add_field(name="🏓 Latence Discord", value=latence_txt, inline=True)
    embed.add_field(name="👥 Présence",
                    value=f"{len(bot.guilds)} serveur(s) · {fmt_num(sum(g.member_count or 0 for g in bot.guilds))} membres",
                    inline=True)

    if psutil is None:
        embed.add_field(name="🖥️ CPU / RAM", value="Module `psutil` non installé", inline=False)
    else:
        embed.add_field(
            name="🤖 Le bot",
            value=f"CPU : **{mesures.get('cpu_bot', 0):.1f} %**\nRAM : **{_taille(_processus.memory_info().rss)}**",
            inline=True)
        # Sur Railway, psutil voit tout le serveur hôte : ces chiffres n'auraient aucun sens
        if not any(k.startswith("RAILWAY_") for k in os.environ):
            ram = psutil.virtual_memory()
            disque = psutil.disk_usage(os.path.abspath(DATA_DIR))
            lignes = [
                f"CPU : **{mesures.get('cpu_machine', 0):.0f} %**",
                f"RAM : **{_taille(ram.total - ram.available)} / {_taille(ram.total)}** ({ram.percent:.0f} %)",
                f"Disque : **{_taille(disque.used)} / {_taille(disque.total)}** ({disque.percent:.0f} %)",
            ]
            sondes = getattr(psutil, "sensors_temperatures", lambda: {})()
            temperatures = [t.current for liste in sondes.values() for t in liste if t.current]
            if temperatures:
                lignes.append(f"Température : **{max(temperatures):.0f} °C**")
            lignes.append(f"Allumée depuis : {fmt_duration(time.time() - psutil.boot_time())}")
            embed.add_field(name="🖥️ La machine", value="\n".join(lignes), inline=True)

    embed.add_field(name="⚙️ Tâches de fond", value=etats, inline=False)
    ok, message = storage_status()
    embed.add_field(name="💾 Sauvegarde", value=f"{'✅' if ok else '⚠️'} {message}", inline=False)
    embed.set_footer(text=f"🔴 En direct, actualisé toutes les {STATUT_INTERVALLE} s" if en_direct
                     else "Direct terminé, relance /statut")
    return embed


async def _actualiser_statut(message):
    fin = time.time() + STATUT_DUREE
    try:
        while time.time() < fin:
            await asyncio.sleep(STATUT_INTERVALLE)
            await message.edit(embed=_statut_embed(time.time() < fin))
    except discord.HTTPException:
        pass  # message supprimé ou inaccessible : on arrête


@tree.command(name="statut", description="Affiche en direct l'état du bot (CPU, RAM, latence...)")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def statut(interaction: discord.Interaction):
    envoye = await interaction.response.send_message(embed=_statut_embed(True))
    if isinstance(interaction, discord.Interaction):  # /statut
        envoye = await interaction.original_response()
    ancienne = statut_taches.get(interaction.channel.id)
    if ancienne:
        ancienne.cancel()
    statut_taches[interaction.channel.id] = asyncio.create_task(_actualiser_statut(envoye))


# ══════════════════════════════════════════
#              /help
# ══════════════════════════════════════════
# Les descriptions sont lues directement sur les commandes. Une commande slash absente
# de cette liste apparaît quand même, dans « Autres ».
HELP_CATEGORIES = [
    ("📊 Stats", ["help", "infos-member", "classement"]),
    ("🎉 Giveaways", ["giveaway", "giveaway-fin", "giveaway-reroll"]),
    ("📈 Effectif et grades", ["effectif", "rankup", "derank", "grade-ajouter", "grade-retirer"]),
    ("🔨 Modération", ["clear", "kick", "ban", "ban-id", "unban", "mute", "unmute"]),
    ("⚠️ Avertissements", ["warn", "warns", "unwarn", "clear-warns", "historique", "automod"]),
    ("🎫 Tickets et vouches", ["ticket-panel", "set-ticket-category", "set-transcript-webhook",
                               "set-vouch-channel", "set-vouch-webhook"]),
    ("🔔 Events", ["set-event-ping", "event-ping-off", "end-event"]),
    ("💌 Messages privés", ["send", "set-dmleft"]),
    ("⚙️ Configuration", ["statut", "config", "set-welcome", "set-goodbye", "set-logs", "embed", "bot-profil",
                          "backup-create", "backup-list"]),
]
# Commandes avec « ! », ajoutées à la fin de leur catégorie
HELP_PREFIXE = {
    "🎫 Tickets et vouches": [
        ("!close", "Ferme le ticket et envoie le transcript"),
        ("!rename", "Renomme le salon actuel"),
        ("!vouches", "Laisse un avis depuis ton ticket"),
    ],
}


def _help_embed(guild: discord.Guild) -> discord.Embed:
    commandes = {c.name: c for c in tree.get_commands(type=discord.AppCommandType.chat_input)}
    for c in tree.get_commands(guild=guild, type=discord.AppCommandType.chat_input):
        commandes.setdefault(c.name, c)  # copies faites par !sync
    prefixe = [c for lignes in HELP_PREFIXE.values() for c in lignes]

    embed = discord.Embed(
        title=f"🤖 {guild.me.display_name}",
        description=(f"Voici la liste de mes **{len(commandes) + len(prefixe)}** commandes.\n"
                     "Toutes les commandes `/` marchent aussi avec `!` (ex : `!classement`)."),
        color=discord.Color.blurple()
    )
    embed.set_thumbnail(url=guild.me.display_avatar.url)

    classees = {nom for _, noms in HELP_CATEGORIES for nom in noms}
    autres = sorted(nom for nom in commandes if nom not in classees)
    for titre, noms in HELP_CATEGORIES + [("📦 Autres", autres)]:
        lignes = [f"`/{nom}` {commandes[nom].description}" for nom in noms if nom in commandes]
        lignes += [f"`{nom}` {desc}" for nom, desc in HELP_PREFIXE.get(titre, [])]
        # Un champ est limité à 1024 caractères et un embed à 6000
        texte = ""
        for i, ligne in enumerate(lignes):
            if len(texte) + len(ligne) > 980 or len(embed) + len(titre) + len(texte) + len(ligne) > 5900:
                texte += f"… +{len(lignes) - i}"
                break
            texte += ligne + "\n"
        if texte:
            embed.add_field(name=titre, value=texte, inline=False)
    embed.set_footer(text="Bot made by crpmzo", icon_url=guild.me.display_avatar.url)
    return embed


@tree.command(name="help", description="Affiche toutes les commandes du bot")
@app_commands.guild_only()
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=_help_embed(interaction.guild))


# ══════════════════════════════════════════
#   VERSION « ! » DE TOUTES LES COMMANDES SLASH
# ══════════════════════════════════════════
# Chaque commande / est aussi créée en version !, avec les mêmes permissions et le même code.
#   !ban @membre raison libre          → les options se donnent dans l'ordre
#   !embed "Mon titre" Ma description  → guillemets si un texte de plusieurs mots est suivi d'autre chose
#   !rankup @membre raison:bravo       → ou par leur nom, dans n'importe quel ordre
PREFIXE_REPONSE_SECONDES = 30  # une réponse « visible par toi seul » n'existe pas avec ! : on l'efface
# Options de texte qui prennent toute la fin du message
PREFIXE_TEXTE_LIBRE = {"raison", "description", "bio", "titre", "nom", "duree", "message"}
# Commandes dont le message d'origine est supprimé (lien secret, ou pour ne pas fausser /clear)
PREFIXE_SUPPRIMER = {"clear", "set-transcript-webhook", "set-vouch-webhook"}
messages_non_logues = deque(maxlen=200)

OptionType = discord.AppCommandOptionType


class ErreurSaisie(commands.CommandError):
    """Option manquante ou invalide : on affiche le message et l'utilisation de la commande."""


class InteractionPrefixe:
    """Imite une interaction slash pour réutiliser le code des commandes tel quel."""

    def __init__(self, ctx: commands.Context):
        self.guild, self.channel, self.user = ctx.guild, ctx.channel, ctx.author
        self.guild_id = ctx.guild.id
        self.client = ctx.bot
        self.permissions = ctx.channel.permissions_for(ctx.author)
        self.app_permissions = ctx.channel.permissions_for(ctx.guild.me)
        self.response = self.followup = self
        self._repondu = False

    def is_done(self) -> bool:
        return self._repondu

    async def defer(self, **_):
        self._repondu = True

    async def send_message(self, content=None, *, ephemeral=False, **kwargs):
        self._repondu = True
        kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
        if ephemeral:
            kwargs.setdefault("delete_after", PREFIXE_REPONSE_SECONDES)
        return await self.channel.send(content, **kwargs)

    send = send_message


def _utilisation(cmd: app_commands.Command) -> str:
    options = [f"<{p.name}>" if p.required else f"[{p.name}]" for p in cmd.parameters]
    return " ".join([f"!{cmd.name}"] + options)


def _prendre_mot(texte: str):
    """Renvoie (premier mot ou texte entre guillemets, reste)."""
    m = re.match(r'"([^"]*)"\s*|(\S+)\s*', texte)
    return (m.group(1) if m.group(1) is not None else m.group(2)), texte[m.end():]


async def _convertir_option(ctx, inter, cmd, p, brut: str):
    """Convertit le texte tapé en valeur. ErreurSaisie si c'est impossible."""
    brut = brut.strip()
    if p.choices:
        for c in p.choices:
            if brut.lower() in (str(c.value).lower(), c.name.lower()):
                return c.value
        raise ErreurSaisie(f"`{p.name}` doit être : " + ", ".join(f"`{c.value}`" for c in p.choices))

    if p.type is OptionType.string:
        if p.autocomplete and not brut.isdigit():  # nom au lieu d'un ID : on cherche comme la liste du /
            trouves = await cmd._params[p.name].autocomplete(inter, brut)
            if len(trouves) != 1:
                raise ErreurSaisie(f"{'Plusieurs résultats' if trouves else 'Aucun résultat'} pour `{p.name}`, donne plutôt l'ID.")
            return trouves[0].value
        if (p.min_value and len(brut) < p.min_value) or (p.max_value and len(brut) > p.max_value):
            raise ErreurSaisie(f"`{p.name}` doit faire entre {p.min_value or 0} et {p.max_value} caractères.")
        return brut

    if p.type is OptionType.integer:
        if not re.fullmatch(r"-?\d{1,15}", brut):
            raise ErreurSaisie(f"`{p.name}` doit être un nombre.")
        n = int(brut)
        if (p.min_value is not None and n < p.min_value) or (p.max_value is not None and n > p.max_value):
            raise ErreurSaisie(f"`{p.name}` doit être entre {p.min_value} et {p.max_value}.")
        return n

    if p.type is OptionType.boolean:
        if brut.lower() in ("oui", "on", "true", "vrai", "1"):
            return True
        if brut.lower() in ("non", "off", "false", "faux", "0"):
            return False
        raise ErreurSaisie(f"`{p.name}` doit être `oui` ou `non`.")

    try:
        if p.type is OptionType.user:
            membre_requis = cmd.callback.__annotations__.get(p.name) is discord.Member
            return await (commands.MemberConverter() if membre_requis else commands.UserConverter()).convert(ctx, brut)
        if p.type is OptionType.role:
            return await commands.RoleConverter().convert(ctx, brut)
        salon = await commands.GuildChannelConverter().convert(ctx, brut)
    except commands.BadArgument:
        raise ErreurSaisie(f"`{p.name}` introuvable : `{brut[:80]}`. Mentionne-le ou donne son ID.")
    if p.channel_types and salon.type not in p.channel_types:
        raise ErreurSaisie(f"`{p.name}` n'est pas le bon type de salon.")
    return salon


async def _lire_options(ctx, inter, cmd, texte: str) -> dict:
    texte = texte.replace("“", '"').replace("”", '"').strip()  # guillemets des téléphones
    params, bruts = {p.name: p for p in cmd.parameters}, {}

    # 1. Options données par leur nom (couleur:ff0000), hors guillemets
    if params:
        motif = re.compile(r"(?:^|(?<=\s))(" + "|".join(map(re.escape, params)) + r"):\s*", re.I)
        marques = [m for m in motif.finditer(texte) if texte[:m.start()].count('"') % 2 == 0]
        reste = texte[:marques[0].start()] if marques else texte
        for m, suivante in zip(marques, marques[1:] + [None]):
            valeur = texte[m.end():suivante.start() if suivante else len(texte)].strip()
            if valeur.startswith('"') and valeur.count('"') > 1:
                valeur, surplus = _prendre_mot(valeur)
                reste += " " + surplus
            if valeur:
                bruts[m.group(1).lower()] = valeur
        texte = reste.strip()

    valeurs = {nom: await _convertir_option(ctx, inter, cmd, params[nom], brut) for nom, brut in bruts.items()}

    # 2. Les autres, dans l'ordre
    restants = [p for p in cmd.parameters if p.name not in valeurs]
    for i, p in enumerate(restants):
        if not texte:
            break
        suivants = restants[i + 1:]
        tout = not suivants or (p.type is OptionType.string and p.name in PREFIXE_TEXTE_LIBRE and not any(q.required for q in suivants))
        if tout and not texte.startswith('"'):
            brut, suite = texte, ""
        else:
            brut, suite = _prendre_mot(texte)
        try:
            valeurs[p.name] = await _convertir_option(ctx, inter, cmd, p, brut)
        except ErreurSaisie:
            # Ex : « !mute @membre spam » → pas de durée, « spam » est la raison
            passable = p.choices or p.type is OptionType.boolean or (
                p.type is OptionType.integer and not re.match(r"-?\d", brut))
            if p.required or not suivants or not passable:
                raise
            continue
        texte = suite.strip()

    if texte:
        raise ErreurSaisie(f"Je n'ai pas compris : `{texte[:80]}`")
    manquants = [p.name for p in cmd.parameters if p.required and p.name not in valeurs]
    if manquants:
        raise ErreurSaisie("Il manque : " + ", ".join(f"`{n}`" for n in manquants))
    return valeurs


async def _erreur_prefixe(ctx: commands.Context, error: commands.CommandError):
    error = getattr(error, "original", error)
    if isinstance(error, app_commands.MissingPermissions):
        texte = "❌ Tu n'as pas la permission d'utiliser cette commande."
    elif isinstance(error, commands.NoPrivateMessage):
        texte = "❌ Cette commande ne marche que sur un serveur."
    elif isinstance(error, ErreurSaisie):
        texte = f"❌ {error}\nUtilisation : `{ctx.command.usage}`"
    else:
        texte = f"❌ Erreur : {error}"[:1900]
        print(f"[Commande !] {error!r}")
    try:
        await ctx.send(texte, delete_after=PREFIXE_REPONSE_SECONDES, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        pass


def _creer_version_prefixe(cmd: app_commands.Command):
    async def version_prefixe(ctx: commands.Context, *, options: str = ""):
        if cmd.name in PREFIXE_SUPPRIMER:
            messages_non_logues.append(ctx.message.id)
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass
        inter = InteractionPrefixe(ctx)
        for check in cmd.checks:  # mêmes permissions que la version /
            if not await discord.utils.maybe_coroutine(check, inter):
                raise app_commands.CheckFailure("tu ne peux pas utiliser cette commande.")
        valeurs = await _lire_options(ctx, inter, cmd, options)
        await cmd.callback(inter, **valeurs)

    commande = commands.Command(version_prefixe, name=cmd.name, help=cmd.description,
                                usage=_utilisation(cmd), checks=[commands.guild_only().predicate])
    commande.error(_erreur_prefixe)
    bot.add_command(commande)


# À garder APRÈS toutes les commandes slash
for _cmd in tree.get_commands(type=discord.AppCommandType.chat_input):
    if bot.get_command(_cmd.name) is None:
        _creer_version_prefixe(_cmd)


# ══════════════════════════════════════════
#         GESTION DES ERREURS
# ══════════════════════════════════════════
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        texte = "❌ Tu n'as pas la permission d'utiliser cette commande."
    else:
        texte = f"❌ Erreur : {error}"[:1900]
        print(f"[Commande] {error!r}")
    # Si la commande a déjà répondu (defer), il faut passer par followup
    if interaction.response.is_done():
        await interaction.followup.send(texte, ephemeral=True)
    else:
        await interaction.response.send_message(texte, ephemeral=True)


# ══════════════════════════════════════════
#              LANCEMENT
# ══════════════════════════════════════════
def _save_all():
    now = time.time()
    for key in list(voice_since):
        _flush_voice(key, now)
    save_stats()


def _save_on_exit(*_):
    _save_all()
    sys.exit(0)


signal.signal(signal.SIGTERM, _save_on_exit)

bot.run(TOKEN)
_save_all()  # arrêt demandé depuis l'app MyZo : on sauvegarde aussi
