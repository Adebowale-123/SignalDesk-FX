from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'apps.core'

    def ready(self):
        from . import usage  # noqa: F401  (connects the database usage meter)
