import os
import time

from providers import get_provider

POLL_INTERVAL = int(
    os.getenv("POLL_INTERVAL", "15")
)

CORE_PROVIDER = os.getenv("CORE_PROVIDER", "free5gc")
CORE_ID = os.getenv("CORE_ID", "free5gc")


def main():
    # Unknown CORE_PROVIDER raises here, uncaught: an explicit startup
    # failure rather than silently falling back to a default core.
    provider = get_provider(CORE_PROVIDER)

    print(f"NWDAF adapter started (provider={CORE_PROVIDER} core_id={CORE_ID})", flush=True)

    while True:
        provider.poll()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
