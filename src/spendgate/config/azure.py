"""Whether azure-identity's chain is narrowed to one kind of credential (ADR-0038).

azure-identity does not say which identity of `DefaultAzureCredential` answered, so a replacement
cannot be checked for being the same one. With `AZURE_TOKEN_CREDENTIALS` naming one kind there is
no other for it to move to; without that, `check-config` and `serve` say so at start.
"""

from collections.abc import Mapping
from typing import Final

VARIABLE: Final = "AZURE_TOKEN_CREDENTIALS"
_GROUPS: Final = frozenset({"dev", "prod"})  # several kinds each
# The values that mean one kind, as azure-identity 1.27 reads them (trimmed, any case).
ONE_KIND: Final = frozenset(
    {
        "azureclicredential",
        "azuredeveloperclicredential",
        "azurepowershellcredential",
        "environmentcredential",
        "interactivebrowsercredential",
        "managedidentitycredential",
        "visualstudiocodecredential",
        "workloadidentitycredential",
    }
)


def broad_chain(users: list[str], env: Mapping[str, str]) -> str | None:
    """The warning for the config keys that sign in with Entra ID (`users`), or None.

    The variable's value is not shown: it is not ours, and may be anything.
    """
    value = env.get(VARIABLE, "").strip().lower()
    if not users or value in ONE_KIND:
        return None
    if value and value not in _GROUPS:
        problem = "has a value azure-identity does not know, so signing in fails"
    else:
        state = "names a group (dev or prod)" if value else "is not set"
        # `prod` leaves the developer logins out of the chain, so az is no example there.
        example = "" if value == "prod" else ", such as a developer's az login"
        problem = (
            f"{state}, so a sign-in replaced after a rejection can move to another identity found "
            f"on this host{example}"
        )
    return (
        f"Entra ID sign-in ({', '.join(users)}): {VARIABLE} {problem}; set it to the one "
        "kind this host uses (ManagedIdentityCredential, WorkloadIdentityCredential or "
        "EnvironmentCredential)"
    )
