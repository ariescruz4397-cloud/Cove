"""Owner attestations bound to the exact single saved credential.

A binding is not proof from the provider. It prevents a native config key
replacement from silently reusing a previous free-plan confirmation.
"""
import hashlib
import hmac
import secrets

# Ordinary API keys cannot prove the required account restrictions today.
# Never accept a plan assertion, key prefix or public catalog as account proof.
UNVERIFIED_PLANS = {
    "clod": "CLōD can charge for overflow. Cove cannot verify a $0 sandbox budget from an ordinary key.",
    "cohere": "Cohere confirms key validity but does not report whether it is a trial or paid production key.",
    "modelscope": "Cove cannot verify first-party ModelScope access without linked paid API-Provider routes.",
    "nvidia_nim": "Free NIM endpoints are for development and evaluation. Cove cannot verify developer-only account access.",
}


def bind_free_credential(key: str) -> dict[str, str]:
    salt = secrets.token_hex(24)
    return {"salt": salt, "digest": hashlib.sha256((salt + ":" + key).encode()).hexdigest()}

def credential_binding_matches(keys, binding) -> bool:
    if not isinstance(binding, dict) or not isinstance(keys, (tuple, list)) or len(keys) != 1:
        return False
    salt, digest = binding.get("salt"), binding.get("digest")
    if not isinstance(salt, str) or len(salt) != 48 or not isinstance(digest, str) or len(digest) != 64:
        return False
    try:
        key = keys[0].get_secret_value()
        return bool(key) and hmac.compare_digest(hashlib.sha256((salt + ":" + key).encode()).hexdigest(), digest)
    except (TypeError, AttributeError, UnicodeError):
        return False
