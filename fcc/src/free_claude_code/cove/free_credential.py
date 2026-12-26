"""Owner attestations bound to the exact single saved credential.

A binding is not proof from the provider. It prevents a native config key
replacement from silently reusing a previous free-plan confirmation.
"""
import hashlib
import hmac
import secrets

def bind_free_credential(key: str) -> dict[str, str]:
    salt = secrets.token_hex(24)
    return {"salt": salt, "digest": hashlib.sha256((salt + ":" + key).encode()).hexdigest()}

def credential_binding_matches(keys, binding) -> bool:
    if not isinstance(binding, dict) or len(keys) != 1:
        return False
    salt, digest = binding.get("salt"), binding.get("digest")
    if not isinstance(salt, str) or len(salt) != 48 or not isinstance(digest, str) or len(digest) != 64:
        return False
    try:
        key = keys[0].get_secret_value()
        return bool(key) and hmac.compare_digest(hashlib.sha256((salt + ":" + key).encode()).hexdigest(), digest)
    except (TypeError, AttributeError, UnicodeError):
        return False
