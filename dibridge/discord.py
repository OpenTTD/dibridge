import asyncio
import discord
import logging
import re
import sys
import textwrap

from . import relay

log = logging.getLogger(__name__)

# The maximum length of a message on IRC. This is different per network,
# but 400 seems like a safe value for most modern IRC networks.
IRC_MAX_LINE_LENGTH = 400


class RelayDiscord(discord.Client):
    def __init__(self, channel_id, opt_in_role_id, opt_out_role_id, policy_url):
        # We need many intents:
        # - messages, to receive messages.
        # - guilds, to get the channel.
        # - presences, to see when a user goes offline.
        # - members, as otherwise 'presences' doesn't work.
        # - message_content, as we actually want to know the message content.
        intents = discord.Intents(messages=True, guilds=True, presences=True, members=True, message_content=True)
        # Don't allow IRC users to be cheeky, and don't allow @everyone etc.
        allowed_mentions = discord.AllowedMentions.none()
        allowed_mentions.users = True
        super().__init__(intents=intents, allowed_mentions=allowed_mentions)

        self._status = None
        self._channel_id = channel_id
        self.opt_in_role_id = opt_in_role_id
        self.opt_out_role_id = opt_out_role_id
        self.policy_url = policy_url
        self._commands = discord.app_commands.CommandTree(self)

        # Rebind the commands to the current client.
        self.command_status.binding = self
        self.command_consent.binding = self

        # Add the commands we are listening too.
        self._commands.add_command(self.command_status)
        self._commands.add_command(self.command_consent)

    async def setup_hook(self):
        # Sync the commands, so Discord knows about them too.
        await self._commands.sync()

    async def on_ready(self):
        # Check if we have access to the channel.
        self._channel = self.get_channel(self._channel_id)
        if not self._channel:
            log.error("Discord channel ID %s not found", self._channel_id)
            relay.IRC.stop()
            sys.exit(1)

        # Make sure there is a webhook on the channel to use for relaying.
        for webhook in await self._channel.webhooks():
            if webhook.token is not None:
                self._channel_webhook = webhook
                break
        else:
            self._channel_webhook = await self._channel.create_webhook(
                name="ircbridge", reason="To bridge IRC messages to Discord"
            )

        if self._status:
            await self._update_presence(self._status)

        log.info("Logged on to Discord as '%s'", self.user)

    async def on_message(self, message: discord.Message):
        # Only monitor the indicated channel.
        if message.channel.id != self._channel_id:
            return
        # We don't care what bots have to say.
        if message.author.bot:
            return
        # We don't care if it isn't a message or a reply.
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        # If the author opted out, don't send the message.
        if message.author.get_role(self.opt_out_role_id):
            return
        # If the author did not opt in (or opt out), send them a DM with the consent UI, but don't send the message.
        if not message.author.get_role(self.opt_in_role_id):
            consent_view = ConsentView(message.author, self._channel_id, relay.IRC.get_channel(), relay.IRC.get_host(), self.policy_url, self.process_opt_in, self.process_opt_out)
            await message.author.send(view=consent_view)
            return


        relay.IRC.update_status(message.author.id, message.author.status == discord.Status.offline)

        content = message.content

        if message.type == discord.MessageType.reply:
            author = message.reference.resolved.author
            content = f"{relay.IRC.get_irc_username(author.id, author.name)}: {content}"

        def replace_mention(prefix, postfix, id, name, content):
            identifer = f"{prefix}{id}{postfix}"

            # At the beginning of the line, on IRC it is custom to add a ": " behind the highlight.
            if (
                content.startswith(f"{identifer}")
                and not content.startswith(f"{identifer}:")
                and content != f"{identifer}"
            ):
                return f"{name}: " + content[len(f"{identifer}") :].strip()

            # Otherwise it is just an inline replacement.
            return content.replace(f"{identifer}", name)

        # Replace all mentions in the message with the username (<@12345679>)
        for mention in message.mentions:
            content = replace_mention(
                "<@", ">", mention.id, relay.IRC.get_irc_username(mention.id, mention.name), content
            )
        # Replace all channel mentions in the message with the channel name (<#123456789>).
        for channel in message.channel_mentions:
            content = replace_mention("<#", ">", channel.id, f"Discord channel #{channel.name}", content)
        # Replace all role mentions in the message with the role name (<@&123456789>).
        for role in message.role_mentions:
            content = replace_mention("<@&", ">", role.id, role.name, content)
        content = replace_mention("@", "", "everyone", "all", content)
        content = replace_mention("@", "", "here", "all", content)

        # Replace all emoji mentions in the message with the emoji name (<:emoji:123456789>).
        # (sadly, discord.py library doesn't have support for it)
        def find_emojis(content):
            return [{"id": id, "name": name} for name, id in re.findall(r"<:(\w+):([0-9]{15,20})>", content)]

        for emoji in find_emojis(content):
            content = replace_mention("<:", ">", f"{emoji['name']}:{emoji['id']}", f":{emoji['name']}:", content)

        # First, send any attachment as links.
        for attachment in message.attachments:
            relay.IRC.send_message(message.author.id, message.author.name, attachment.url)

        content = content.replace("\r\n", "\n").replace("\r", "\n").strip()

        # On Discord text between _ and _ is what IRC calls an action.
        # IRC has a limit on message size; if reached, make the action multi-line too.
        if (
            content.startswith("_")
            and content.endswith("_")
            and len(content) > 2
            and "\n" not in content
            and len(content) < IRC_MAX_LINE_LENGTH
        ):
            relay.IRC.send_action(message.author.id, message.author.name, content[1:-1])
        else:
            for full_line in content.split("\n"):
                # On Discord, you make code-blocks by starting and finishing with ```.
                # This is considered noise on IRC however. So we ignore those lines.
                if full_line == "```":
                    continue

                # Split the message in lines of at most IRC_MAX_LINE_LENGTH characters, breaking on words.
                for line in textwrap.wrap(full_line.strip(), IRC_MAX_LINE_LENGTH):
                    relay.IRC.send_message(message.author.id, message.author.name, line)

    async def on_presence_update(self, before, after):
        relay.IRC.update_status(after.id, after.status == discord.Status.offline)

    async def on_error(self, event, *args, **kwargs):
        log.exception("on_error(%s): %r / %r", event, args, kwargs)

    @discord.app_commands.command(name="status", description="Get the status of the bridge")
    async def command_status(self, interaction: discord.Interaction):
        status = f":green_circle: **Discord** listening in <#{self._channel_id}>\n"
        status += relay.IRC.get_status()

        await interaction.response.send_message(status, ephemeral=True)

    @discord.app_commands.command(name="ircbridge", description="Opt in/out to your messages being sent to IRC")
    async def command_consent(self, interaction: discord.Interaction):
        consent_view = ConsentView(interaction.user, self._channel_id, relay.IRC.get_channel(), relay.IRC.get_host(), self.policy_url, self.process_opt_in, self.process_opt_out)
        await interaction.response.send_message(view=consent_view, ephemeral=True)


    async def _send_message(self, irc_username, message):
        await self._channel_webhook.send(
            message,
            username=irc_username,
            suppress_embeds=True,
            avatar_url=f"https://robohash.org/${irc_username}.png?set=set4",
        )

    async def _send_message_self(self, message):
        await self._channel.send(message)

    async def _update_presence(self, status):
        self._status = status
        await self.change_presence(
            activity=discord.Activity(type=discord.ActivityType.watching, name=status),
            status=discord.Status.online,
        )

    async def process_opt_in(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        guild = self._channel.guild
        member = await guild.fetch_member(user_id)
        opt_in_role = guild.get_role(self.opt_in_role_id)
        opt_out_role = guild.get_role(self.opt_out_role_id)

        # Give the opt in role
        await member.add_roles(opt_in_role, reason=f"Opted in to IRC bridging via interaction ID {interaction.id}")

        # Also remove the opt out role, if it exists
        if opt_out_role in member.roles:
            await member.remove_roles(opt_out_role, reason=f"Opted in to IRC bridging via interaction ID {interaction.id}")

    async def process_opt_out(self, user_id):
        guild = self._channel.guild
        member = await guild.fetch_member(user_id)
        opt_in_role = guild.get_role(self.opt_in_role_id)
        opt_out_role = guild.get_role(self.opt_out_role_id)

        # Give the opt out role
        await member.add_roles(opt_out_role)

        # Also remove the opt in role, if it exists
        if opt_in_role in member.roles:
            await member.remove_roles(opt_in_role)

    async def _stop(self):
        sys.exit(1)

    # Thread safe wrapper around functions

    def send_message(self, irc_username, message):
        if self.loop == discord.utils.MISSING:
            log.warning(f"Can't relay message from {irc_username} to Discord: connection is down.")
            return

        asyncio.run_coroutine_threadsafe(self._send_message(irc_username, message), self.loop)

    def send_message_self(self, message):
        if self.loop == discord.utils.MISSING:
            log.warning("Can't relay status message to Discord: connection is down.")
            return

        asyncio.run_coroutine_threadsafe(self._send_message_self(message), self.loop)

    def update_presence(self, status):
        if self.loop == discord.utils.MISSING:
            log.warning(f"Can't update presence to {status}: connection is down.")
            return

        asyncio.run_coroutine_threadsafe(self._update_presence(status), self.loop)


def start(token, channel_id, opt_in_role_id, opt_out_role_id, policy_url):
    relay.DISCORD = RelayDiscord(channel_id, opt_in_role_id, opt_out_role_id, policy_url)
    backoff = discord.backoff.ExponentialBackoff()

    while True:
        try:
            relay.DISCORD.run(token, log_handler=None)
        except Exception:
            retry = backoff.delay()
            log.exception("Discord client stopped unexpectedly; will reconnect in %.2f seconds", retry)

            asyncio.run(asyncio.sleep(retry))


class ConsentView(discord.ui.LayoutView):
    def __init__(self, user, discord_channel_id, irc_channel, irc_host, policy_url, agree_callback, disagree_callback):
        self.user = user
        self.agree_callback = agree_callback
        self.disagree_callback = disagree_callback

        super().__init__(timeout=300)

        text_display = discord.ui.TextDisplay(textwrap.dedent(f"""\
            ## IRC bridge consent

            This bot "bridges" the Discord channel <#{discord_channel_id}> to the IRC channel {irc_channel} on {irc_host}.

            Your messages in the Discord channel will be sent to the IRC channel, if you agree.

            You can change your choice at any time by using this command (/ircbridge) again.

            Please read our privacy policy: {policy_url}

            If you consent to the above, click "I agree" below.
        """))

        action_row = discord.ui.ActionRow()

        agree_button = discord.ui.Button(style=discord.ButtonStyle.primary, label="I agree")
        disagree_button = discord.ui.Button(style=discord.ButtonStyle.primary, label="I disagree")
        agree_button.callback = self.on_agree
        disagree_button.callback = self.on_disagree

        action_row.add_item(agree_button)
        action_row.add_item(disagree_button)

        self.add_item(text_display)
        self.add_item(action_row)

    # Agree button was clicked
    async def on_agree(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.agree_callback(interaction)
        await interaction.followup.send("You have opted in to IRC bridging.", ephemeral=True)
        self.stop()

    # Disagree button was clicked
    async def on_disagree(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.disagree_callback(self.user.id)
        await interaction.followup.send("You have opted out from IRC bridging.", ephemeral=True)
        self.stop()

    async def on_timeout(self):
        await self.disagree_callback(self.user.id)
        await self.user.send(f"As no response was received within {self.timeout} seconds, you have been excluded "
                             "from IRC bridging. To opt in, you can use the /ircbridge command.")
