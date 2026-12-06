# (C) 2026 GoodData Corporation
"""Identity propagation: turn the orchestrator's logged-in user into a GoodData credential.

The client never logs anyone in and never creates GoodData users. Your orchestrator has
already authenticated its user; a provider maps that user to a GoodData user and returns
a credential for one request.
"""

from gooddata_a2a_client.identity.base import AuthProvider, Credential, IdentityContext, UserResolver
from gooddata_a2a_client.identity.passthrough import BearerPassthrough
from gooddata_a2a_client.identity.per_user import PerUserJwt
from gooddata_a2a_client.identity.profile import ProfileLookup
from gooddata_a2a_client.identity.static import StaticToken
from gooddata_a2a_client.identity.users import EmailUserResolver, MappingUserResolver

__all__ = [
    "AuthProvider",
    "BearerPassthrough",
    "Credential",
    "EmailUserResolver",
    "IdentityContext",
    "MappingUserResolver",
    "PerUserJwt",
    "ProfileLookup",
    "StaticToken",
    "UserResolver",
]
