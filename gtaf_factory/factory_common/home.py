"""Where the factory keeps its own files, whether it runs from a checkout or was ``pip install``-ed.

Three places matter:

* the **source root**: the checkout that holds ``pyproject.toml`` next to this package, or None when
  the package is installed (a wheel in ``site-packages`` has no checkout around it);
* the **factory home**: the folder for the settings file (``.env``), local copies of target
  repositories, per-repository validation configs and logs. In a checkout it is the checkout itself
  (so a developer's layout does not change); otherwise ``$GTAF_FACTORY_HOME`` or a per-user folder;
* the **settings file**: the first ``.env`` found in ``$GTAF_FACTORY_ENV``, the current directory, or
  the factory home (on a shared server this is one file everybody uses);
* an optional **personal settings file** (``$GTAF_FACTORY_USER_ENV``, else ``.env`` in the user's own
  config folder). Its values win over the shared file, so one person can bring their own keys (BYOK)
  without anyone else's settings changing.

``load_environment`` copies the settings file into ``os.environ`` (never over a variable that is
already set), which is how every settings class sees the same values wherever the process starts.
"""

from __future__ import annotations

import os
from pathlib import Path

HOME_ENV = "GTAF_FACTORY_HOME"
ENV_FILE_ENV = "GTAF_FACTORY_ENV"
USER_ENV_FILE_ENV = "GTAF_FACTORY_USER_ENV"
APP_NAME = "gtaf-factory"

PACKAGE_DIR = Path(__file__).resolve().parents[1]


def source_root() -> Path | None:
    """The source checkout this package runs from, or None for an installed package."""
    candidate = PACKAGE_DIR.parent
    return candidate if (candidate / "pyproject.toml").is_file() else None


def factory_home() -> Path:
    """The folder for the factory's own files. Not created here; see ``ensure_home``."""
    configured = os.environ.get(HOME_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    root = source_root()
    if root is not None:
        return root
    from platformdirs import user_data_dir

    return Path(user_data_dir(APP_NAME, appauthor=False))


def ensure_home() -> Path:
    home = factory_home()
    home.mkdir(parents=True, exist_ok=True)
    return home


def env_file_path() -> Path:
    """The settings file to read: ``$GTAF_FACTORY_ENV``, ``./.env``, then ``<home>/.env``.

    When none exists, the path where ``factory init`` would create one (``<home>/.env``).
    """
    configured = os.environ.get(ENV_FILE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    local = Path(".env")
    if local.is_file():
        return local.resolve()
    return factory_home() / ".env"


def user_env_file_path() -> Path:
    """The personal settings file (it may not exist)."""
    configured = os.environ.get(USER_ENV_FILE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    from platformdirs import user_config_dir

    return Path(user_config_dir(APP_NAME, appauthor=False)) / ".env"


def load_environment() -> Path | None:
    """Load the settings files into ``os.environ`` without overriding existing variables.

    The personal file is read first, so its values win over the shared one; a variable that is
    already set in the process wins over both. Returns the shared file that was loaded, or None.
    """
    from dotenv import dotenv_values

    shared = env_file_path()
    personal = user_env_file_path()
    for path in (personal,) if personal == shared else (personal, shared):
        if not path.is_file():
            continue
        for key, value in dotenv_values(path).items():
            if value is not None and key not in os.environ:
                os.environ[key] = value
    return shared if shared.is_file() else None
