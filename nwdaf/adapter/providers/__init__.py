from .free5gc import Free5GCProvider
from .oai import OAIProvider

# M3.6.5: OAIProvider is a complementary usage bridge only (see providers/
# oai.py) -- it does not duplicate the native AMF/SMF SBI integrations.
PROVIDERS = {
    "free5gc": Free5GCProvider,
    "oai": OAIProvider,
}


def get_provider(name):
    try:
        cls = PROVIDERS[name]
    except KeyError:
        raise ValueError(
            f"Unknown CORE_PROVIDER={name!r}; expected one of {sorted(PROVIDERS)}"
        ) from None
    return cls()
