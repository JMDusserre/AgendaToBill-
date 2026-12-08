"""Read environment settings for the app serving the current workspace."""

import os

from flask import current_app, has_app_context


def profile_env(name):
    prefix = current_app.config.get("PROFILE_ENV_PREFIX", "") if has_app_context() else ""
    return os.environ.get(prefix + name)
