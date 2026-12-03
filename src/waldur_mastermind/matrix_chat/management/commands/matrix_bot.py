import asyncio
import logging
import signal
import threading
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import ProgrammingError, close_old_connections
from django.utils import timezone

from waldur_mastermind.matrix_chat import bot_state, matrix_client
from waldur_mastermind.matrix_chat.bot import (
    BotError,
    BotSettings,
    ConfigChanged,
    MatrixBot,
)

logger = logging.getLogger(__name__)

# How often a bot that is not configured yet looks again.
CONFIG_POLL_SECONDS = 30


class Command(BaseCommand):
    help = (
        "Run the Matrix bot: Waldur's encrypted member of every Waldur room. It "
        "answers commands and posts everything Waldur sends as the bot. Run "
        "exactly one; a second process refuses to start while the first holds "
        "the bot's lease. Until Matrix is on and the homeserver and appservice "
        "are configured it waits, and when they change it starts over with the "
        "new settings. Switching Matrix off stops it until it is on again."
    )

    # Set when the bot waited for Matrix to be switched on: messages sent
    # before then were sent while it was off, and record no asks.
    asks_since_ms = None

    def handle(self, *args, **options):
        stopped = threading.Event()
        while not stopped.is_set():
            settings = self._wait_for_configuration(stopped)
            if settings is None:
                return
            if not self._run_once(settings, stopped):
                return

    def _watch_signals(self, stopped):
        # The event loop installs its own handlers while the bot runs and
        # removes them when it closes, so these are set again each time.
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stopped.set())

    def _wait_for_configuration(self, stopped):
        """The bot's settings once Matrix is on and Waldur can reach the
        homeserver as the appservice; None if the process is stopped first.

        Waiting instead of exiting lets a deployment start the bot before its
        Matrix settings are written, e.g. by a job that runs after install.
        """
        self._watch_signals(stopped)
        logged = False
        migrations_logged = False
        waited_for_matrix = False
        while not stopped.is_set():
            try:
                if matrix_client.is_enabled():
                    self.asks_since_ms = (
                        int(timezone.now().timestamp() * 1000)
                        if waited_for_matrix
                        else None
                    )
                    return BotSettings.from_config()
                # Configured but switched off. Not a start before the
                # settings are written, where nothing was sent yet.
                waited_for_matrix |= matrix_client.is_homeserver_configured()
            except ProgrammingError as error:
                # A fresh install starts the bot before migrations have run, so
                # the settings table may not exist yet. Only that is waited out:
                # a database the bot cannot reach at all still stops it.
                close_old_connections()
                if not migrations_logged:
                    logger.warning(
                        "The Matrix bot waits for the database to be migrated: %s",
                        error,
                    )
                    migrations_logged = True
                stopped.wait(CONFIG_POLL_SECONDS)
                continue
            if not logged:
                logger.info(
                    "The Matrix bot waits for MATRIX_ENABLED to be on and "
                    "MATRIX_HOMESERVER_URL and MATRIX_APPSERVICE_AS_TOKEN to be "
                    "set."
                )
                logged = True
            stopped.wait(CONFIG_POLL_SECONDS)
        return None

    def _run_once(self, settings, stopped):
        """Run the bot; True if it should start over with new settings."""
        holder = uuid.uuid4().hex
        # Taken before the crypto store opens: two processes writing one store
        # would roll each other's Olm sessions back.
        try:
            bot_state.acquire_lease(settings.user_id, holder)
        except bot_state.LeaseHeld as error:
            raise CommandError(str(error)) from error
        try:
            asyncio.run(self._run(holder, settings, stopped))
        except ConfigChanged as error:
            logger.info("%s The bot starts over.", error)
            return not stopped.is_set()
        except BotError as error:
            raise CommandError(str(error)) from error
        finally:
            # Closing the event loop puts the default handlers back; a SIGTERM
            # now must still let the lease be released below.
            self._watch_signals(stopped)
            bot_state.release_lease(settings.user_id, holder)
        return False

    async def _run(self, holder, settings, stopped):
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def request_stop():
            stopped.set()
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, request_stop)
        await MatrixBot(holder, settings, asks_since_ms=self.asks_since_ms).run(stop)
