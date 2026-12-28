"""Load and validate the check configuration for one repository.

Configs live in the factory's own ``validation_configs/`` folder, one file per GitLab project path
(``bookreader/bookreader-web`` -> ``validation_configs/bookreader/bookreader-web.yaml``; ``.yml`` is the same format
and is accepted too), never in the target repository: the code under test cannot choose or weaken
its own checks.

Loading is strict and fails loudly. A missing file, a YAML problem or any schema
violation raises ``ValidationConfigError``; there are no defaults to fall back to.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import ValidationError

from gtaf_factory.factory_common.home import factory_home
from gtaf_factory.policy_engine.errors import PolicyLoadError
from gtaf_factory.policy_engine.loader import parse_yaml
from gtaf_factory.validation_engine.config import ValidationConfig, describe_problems
from gtaf_factory.validation_engine.errors import (
    AmbiguousValidationConfigError,
    ValidationConfigError,
)

CONFIG_DIR_NAME = "validation_configs"
CONFIG_SUFFIX = ".yaml"
#: ``.yml`` is an alias of ``.yaml``. ``.yaml`` is listed first: it is the spelling the docs use and
#: the one named in messages.
CONFIG_SUFFIXES = (".yaml", ".yml")
MAX_CONFIG_BYTES = 64 * 1024
# A GitLab project path: path segments that cannot be "." or "..", so a key cannot leave the folder.
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,99}"
REPOSITORY_RE = re.compile(rf"{_SEGMENT}(?:/{_SEGMENT})*")


def default_config_dir() -> Path:
    return factory_home() / CONFIG_DIR_NAME


def config_path(repository: str, config_dir: Path | str | None = None) -> Path:
    """The config file for ``repository`` (a project path such as ``bookreader/bookreader-web``).

    The file that exists, ``.yaml`` or ``.yml`` (both are the same format). When neither exists the
    ``.yaml`` path is returned, so an error can name it. Raises ``ValidationConfigError`` when both
    exist: two files for one repository would make the checks depend on which one is read.
    """
    if not isinstance(repository, str) or not REPOSITORY_RE.fullmatch(repository):
        raise ValidationConfigError(
            f"invalid repository key {str(repository)[:100]!r}: expected a project path "
            "such as 'group/project'"
        )
    base = Path(config_dir) if config_dir is not None else default_config_dir()
    *groups, project = repository.split("/")
    candidates = [base.joinpath(*groups, project + suffix) for suffix in CONFIG_SUFFIXES]
    existing = [path for path in candidates if path.is_file()]
    if len(existing) > 1:
        raise AmbiguousValidationConfigError(
            f"two validation configs for repository {repository!r}: "
            f"{existing[0].name} and {existing[1].name} in {existing[0].parent}; keep one"
        )
    return existing[0] if existing else candidates[0]


def parse_validation_config(text: str, *, source: str = "<config>") -> ValidationConfig:
    """Validate config text. Raises ``ValidationConfigError`` listing every problem."""
    try:
        data = parse_yaml(text, file=source)
    except PolicyLoadError as exc:
        raise ValidationConfigError(f"{source}: {exc.message}", [exc.message]) from None
    try:
        return ValidationConfig.model_validate(data)
    except ValidationError as exc:
        problems = describe_problems(exc.errors())
        shown = "; ".join(problems[:10])
        raise ValidationConfigError(
            f"{source}: invalid validation config: {shown}", problems
        ) from None


def load_validation_config(
    repository: str, *, config_dir: Path | str | None = None
) -> ValidationConfig:
    """Load and validate the config for ``repository``; raises if it is absent or invalid."""
    path = config_path(repository, config_dir)
    try:
        if path.stat().st_size > MAX_CONFIG_BYTES:
            raise ValidationConfigError(
                f"{path}: config file is larger than {MAX_CONFIG_BYTES} bytes"
            )
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise ValidationConfigError(
            f"no validation config for repository {repository!r} "
            f"(expected {path} or {path.with_suffix('.yml').name})"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationConfigError(f"cannot read validation config {path}: {exc}") from None
    return parse_validation_config(text, source=str(path))
