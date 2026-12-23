"""Create or prepare the Stellar relay account used for mobile-money gifts."""

from django.core.management.base import BaseCommand, CommandError
from stellar_sdk import Keypair

from gifts.services.anchor import AnchorError, get_relay_keypair, setup_relay
from gifts.services.stellar import get_network


class Command(BaseCommand):
    """Fund the relay on testnet and add its USDC trustline."""

    help = (
        "Prepare the relay account for mobile-money gifts. Use --generate to "
        "create a new keypair, then put the secret in STELLAR_RELAY_SECRET."
    )

    def add_arguments(self, parser):
        """Add command arguments."""
        parser.add_argument(
            "--generate",
            action="store_true",
            help="Generate a new relay keypair instead of using STELLAR_RELAY_SECRET.",
        )

    def handle(self, *args, **options):
        """Run the setup."""
        if options["generate"]:
            keypair = Keypair.random()
            self.stdout.write(
                self.style.WARNING(
                    "New relay keypair. Store the secret in your environment as "
                    "STELLAR_RELAY_SECRET; it is not saved anywhere else.\n"
                    f"  Public: {keypair.public_key}\n"
                    f"  Secret: {keypair.secret}"
                )
            )
        else:
            keypair = get_relay_keypair()
            if keypair is None:
                raise CommandError(
                    "STELLAR_RELAY_SECRET is not set or invalid. Run with --generate first."
                )

        self.stdout.write(f"Network: {get_network()}  Relay: {keypair.public_key}")
        try:
            for line in setup_relay(keypair):
                self.stdout.write(f"  - {line}")
        except AnchorError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS("Relay account is ready."))
