"""
Primary / Replica database router.

Sends all writes to ``default`` and reads to ``replica`` (if configured).
When no ``replica`` database is defined in ``DATABASES``, all operations
transparently fall through to ``default``.

Inside a transaction on ``default``, reads go to ``default`` too: a transaction
decides from what it reads, and a lagging replica would hide rows committed just
before it took its locks (a recovery, a session) or written earlier in it.

The records that say whether a session is still valid are always read from
``default``: each request checks them before any transaction, and a lagging replica
would keep accepting a session that was just ended. So is the wrapped vault key: a
sign-in just after it was replaced would open the old copy, which the unchanged master
password still unwraps, and go on sealing items under the replaced key.

Enable in settings.py::

    DATABASE_ROUTERS = ['shared.db_router.PrimaryReplicaRouter']
"""

from django.conf import settings
from django.db import connections


# What auth_module.login_verifier.revoke_sessions writes or deletes.
_SESSION_VALIDITY = {
    'auth_module.loginverifierstate',
    'authtoken.token',
    'sessions.session',
    'token_blacklist.blacklistedtoken',
    'token_blacklist.outstandingtoken',
}

_PRIMARY_ONLY = _SESSION_VALIDITY | {'auth_module.vaultwrappeddek'}


def _replica_configured() -> bool:
    return 'replica' in getattr(settings, 'DATABASES', {})


class PrimaryReplicaRouter:
    """Route reads outside a transaction to the replica, the rest to the primary."""

    def db_for_read(self, model, **hints):
        if (_replica_configured() and model._meta.label_lower not in _PRIMARY_ONLY
                and not connections['default'].in_atomic_block):
            return 'replica'
        return 'default'

    def db_for_write(self, model, **hints):
        return 'default'

    def allow_relation(self, obj1, obj2, **hints):
        db_set = {'default', 'replica'}
        if obj1._state.db in db_set and obj2._state.db in db_set:
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        return db == 'default'
