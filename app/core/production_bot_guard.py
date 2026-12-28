"""A production polling capability, independent of local bot configuration."""
from app.db.production_safety import production_candidate, assert_runtime_url, ProductionSafetyError

# The only production runner supplies this after its preflight and lock.
_POLLING_PERMIT = object()


def guard_polling(url, permit=None):
    if production_candidate(url):
        assert_runtime_url(url)
        if permit is not _POLLING_PERMIT:
            raise ProductionSafetyError(
                "Прямой production polling запрещён; используйте защищённый запуск"
            )
